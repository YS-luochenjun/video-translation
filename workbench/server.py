"""Loopback workbench and resident evidence collector; bounded ledger writes only."""
from __future__ import annotations

import argparse
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from store import Store
from collector import Collector
from video_localizer.ledger import Conflict, seconds
from console_data import ConsoleData
from console_events import EventHub
from console_execution import execution_windows, first_closure_cutoff
from console_panel import handoff, notified
from console_requirements import add_ledger_evidence
from source_capacity import project_capacity
from retry_activity_view import cached_summary, counts_for, view as retry_activity

STATIC = Path(__file__).resolve().parent / 'static'
CONSOLE_STATIC = Path(__file__).resolve().parent / 'console-static'


class WorkbenchServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, root, collect=True, lan_interface=None, lan_allow=()):
        self.lan_interface = lan_interface
        self.lan_networks = (lan_interface.network, *lan_allow) if lan_interface else ()
        self.store = Store(root)
        self.cache = None
        self.cache_at = 0
        self.cache_lock = threading.Lock()
        self.efficiency_lock = threading.Lock()
        self.ledger_token = secrets.token_urlsafe(32)
        self.console = ConsoleData(root, self.store)
        self.collector = Collector(root, self.store, capture_usage=self.console.capture_session_usage)
        self.console_events = EventHub(root, self.console.home, self.invalidate_console)
        super().__init__(address, Handler)
        if collect:
            self.collector.start()

    def server_close(self):
        self.collector.close()
        self.console_events.close()
        super().server_close()

    def invalidate_console(self):
        with self.console.lock: self.console.cache.clear()

    def snapshot(self):
        with self.cache_lock:
            if self.cache is None or time.monotonic() - self.cache_at > 2:
                self.cache = self.store.snapshot()
                self.cache_at = time.monotonic()
            return self.cache


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'LocalizationWorkbench/1'

    def log_message(self, fmt, *args):
        # Request paths may contain private task names. Keep normal requests quiet.
        pass

    def send_headers(self, code, length, mime='application/json; charset=utf-8', extra=None):
        self.send_response(code)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(length))
        self.send_header('Cache-Control', 'no-store')
        if self.close_connection:
            self.send_header('Connection','close')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; media-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()

    def json(self, code, value, head=False):
        body = json.dumps(value, ensure_ascii=False).encode('utf-8')
        self.send_headers(code, len(body))
        if not head:
            self.wfile.write(body)

    def do_GET(self):
        self.route()

    def do_HEAD(self):
        self.route(head=True)

    def access_mode(self):
        peer = ipaddress.ip_address(self.client_address[0])
        host = self.headers.get('Host')
        port = self.server.server_port
        if peer.is_loopback and host in {f'127.0.0.1:{port}', f'localhost:{port}'}:
            return 'local'
        interface = self.server.lan_interface
        if interface and host == f'{interface.ip}:{port}' and any(
                peer in network for network in self.server.lan_networks):
            return 'lan'
        return None

    def console_event_stream(self):
        hub = self.server.console_events
        try: revision = hub.subscribe()
        except RuntimeError as exc:
            return self.json(503, {'error': str(exc)})
        self.close_connection = True
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Connection', 'close')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        def send(event, value):
            self.wfile.write(('event: '+event+'\ndata: '+json.dumps(value)+'\n\n').encode())
            self.wfile.flush()
        try:
            send('ready', hub.status())
            while True:
                current = hub.wait(revision)
                if current != revision:
                    # Coalesce bursts from one CLI action; no file scan or Agent turn.
                    time.sleep(.6)
                    revision = hub.revision
                    send('change', {'revision': revision})
                else:
                    self.wfile.write(b': keepalive\n\n'); self.wfile.flush()
        except (OSError, ConnectionError):
            pass
        finally:
            hub.unsubscribe()

    def do_POST(self):
        if self.access_mode() != 'local':
            self.close_connection = True
            return self.json(403, {'error': '局域网只读访问，管理操作请在本机进行。'})
        if urlsplit(self.path).path in {'/api/console/command', '/api/console/handoff', '/api/console/notified'}:
            return self.console_command()
        if urlsplit(self.path).path == '/api/ledger/action':
            return self.ledger_action()
        # Drain small rejected request bodies before closing: unread bytes can
        # cause Windows to reset the socket before the client receives the 405.
        try:
            length = max(0, int(self.headers.get('Content-Length', '0')))
        except ValueError:
            length = 0
        self.rfile.read(min(length, 65536))
        self.json(405, {'error': '此工作台只读取记录，不提供制作、修改或清理接口。'})
        self.close_connection = True

    do_PUT = do_POST
    do_PATCH = do_POST
    do_DELETE = do_POST

    def console_command(self):
        self.close_connection = True
        try:
            origin = 'http://'+str(self.headers.get('Host'))
            if origin not in {f'http://127.0.0.1:{self.server.server_port}', f'http://localhost:{self.server.server_port}'} or self.headers.get('Origin') != origin:
                raise PermissionError('跨站请求不允许')
            if not secrets.compare_digest(self.headers.get('X-Ledger-Token', ''), self.server.ledger_token):
                raise PermissionError('请刷新控制台后重试')
            length = int(self.headers.get('Content-Length', '0'))
            if self.headers.get_content_type() != 'application/json' or not 0 < length <= 65536:
                raise ValueError('请求格式不正确')
            payload = json.loads(self.rfile.read(length))
            action = urlsplit(self.path).path
            if action == '/api/console/handoff':
                result = handoff(self.server.console, payload['command_id'], payload.get('reserve') is True)
            elif action == '/api/console/notified':
                result = notified(self.server.console, payload['command_id'], payload['state'])
            else: result = self.server.console.enqueue(payload)
            return self.json(200, result)
        except PermissionError as exc:
            self.json(403, {'error': str(exc)})
        except (ValueError, TypeError, KeyError) as exc:
            self.json(400, {'error': str(exc)[:300]})
        except (OSError, RuntimeError):
            self.json(503, {'error': '指令暂未确认保存，请保留原指令ID核对；不要重新创建相同操作。'})

    def ledger_action(self):
        self.close_connection = True
        try:
            expected = {f'http://127.0.0.1:{self.server.server_port}', f'http://localhost:{self.server.server_port}'}
            host = self.headers.get('Host')
            if 'http://'+str(host) not in expected or self.headers.get('Origin') not in expected:
                raise PermissionError('跨站请求不允许')
            if not secrets.compare_digest(self.headers.get('X-Ledger-Token',''), self.server.ledger_token):
                raise PermissionError('请刷新工作台后重试')
            if self.headers.get_content_type() != 'application/json':
                raise ValueError('只接收 JSON')
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 32768:
                raise ValueError('请求过大或为空')
            payload = json.loads(self.rfile.read(length))
            action, spec = payload['action'], payload['data']
            if action == 'link':
                task = self.server.store.detail(spec.get('run_id'))
                if task.get('target_language') != spec.get('locale') or task.get('source_sha256') != spec.get('source_sha256'):
                    raise ValueError('任务的真实语言或源哈希不匹配')
            result = self.server.collector.ledger.action(action, spec, payload['operation_id'], payload.get('expected_revision'))
            return self.json(200, result)
        except PermissionError as exc:
            self.json(403, {'error': str(exc)})
        except Conflict as exc:
            self.json(409, {'error': str(exc)})
        except (ValueError, KeyError, TypeError):
            self.json(400, {'error': '输入不完整、时间范围不合法或关联证据不匹配；请核对后重试。'})
        except Exception:
            self.json(503, {'error': '台账暂不可写，请保留输入稍后重试。'})
        finally:
            self.close_connection = True

    def route(self, head=False):
        try:
            mode = self.access_mode()
            if mode is None:
                return self.json(403, {'error': '只接受本机或已配置局域网访问'}, head)
            remote = mode == 'lan'
            origin = self.headers.get('Origin')
            if origin and origin != 'http://' + self.headers['Host']:
                return self.json(403, {'error': '跨站请求不允许'}, head)
            url = urlsplit(self.path)
            args = parse_qs(url.query)
            arg = lambda key: args.get(key, [''])[0]
            store = self.server.store
            if url.path == '/api/console/events':
                if head: return self.json(200, self.server.console_events.status(), head=True)
                return self.console_event_stream()
            if url.path == '/api/console/sessions':
                return self.json(200, self.server.console.overview(arg('q'), arg('state') or 'all', int(arg('page') or 1), arg('archived') == 'true'), head)
            if url.path == '/api/console/requirements':
                return self.json(200, self.server.console.requirement_board(), head)
            if url.path == '/api/console/detail':
                return self.json(200, self.server.console.detail(arg('id'), arg('run') or None), head)
            if url.path == '/api/console/artifact':
                return self.json(200, self.server.console.artifact(arg('thread'), arg('run'), arg('id')), head)
            if url.path == '/api/console/knowledge':
                return self.json(200, self.server.console.knowledge_detail(arg('thread'), arg('run'), arg('id')), head)
            if url.path == '/api/console/automations':
                return self.json(200, self.server.console.automations(), head)
            if url.path == '/api/console/config':
                if remote:
                    return self.json(200, {'read_only': True, 'page_size': 8, 'commands': []}, head)
                return self.json(200, {'csrf_token': self.server.ledger_token, 'page_size': 8, 'pid': os.getpid(),
                                      'events': self.server.console_events.status(),
                                      'bridge': self.server.console.dispatch_status(), 'commands': self.server.console.commands()}, head)
            if url.path in {'/console', '/console/'}:
                return self.send_headers(302, 0, extra={'Location': '/'})
            if url.path in {'/console/app.js', '/console/styles.css', '/console-static/app.js', '/console-static/styles.css'}:
                return self.file(CONSOLE_STATIC/url.path.rsplit('/', 1)[1], head)
            if url.path == '/api/ledger':
                view = arg('view')
                if view not in {'', 'list', 'efficiency', 'history'}:
                    raise ValueError('Invalid ledger view')
                result = self.server.collector.view(activity=view == '')
                rows = result['requirements']
                source_rows = rows
                result['unlinked_total'] = sum(not r.get('countable') for r in rows)
                if view in {'', 'list'}:
                    add_ledger_evidence(store, rows)
                    result['source_capacity'] = project_capacity(store.root)
                query = arg('q').lower()
                state, progress = arg('state'), arg('progress')
                locale, owner = arg('locale'), arg('owner').lower()
                if query:
                    rows = [r for r in rows if query in json.dumps([
                        r['code'], r['title'], r.get('threads'), r.get('videos'), (r.get('claim') or {}).get('owner')
                    ], ensure_ascii=False).lower()]
                if state and state != 'all':
                    rows = [r for r in rows if (r.get('overdue') if state=='overdue' else not r.get('countable') if state=='unlinked' else r['state']==state)]
                elif state != 'unlinked':
                    rows = [r for r in rows if r.get('countable') is not False]
                if progress and progress != 'all':
                    if progress not in {'done', 'active', 'blocked', 'waiting'}:
                        raise ValueError('Invalid progress filter')
                    rows = [r for r in rows if r['progress_state'] == progress]
                if locale:
                    rows = [r for r in rows if any(locale in v['targets'] for v in r['videos'])]
                if owner:
                    rows = [r for r in rows if owner in json.dumps([r.get('claim'),r.get('threads')],ensure_ascii=False).lower()]
                days = int(arg('days') or 14)
                if days not in {7,14,30,90}: raise ValueError('Invalid period')
                ledger = self.server.collector.ledger
                start, zone = ledger.efficiency_settings() if view in {'history', 'list'} else (None, None)
                if view == 'history':
                    rows = ledger.efficiency_scope(rows, start, zone)
                    if start is not None:
                        today = datetime.fromisoformat(result['read_at']).astimezone(zone).date()
                        days = max(1, (today - start).days + 1)
                    result['efficiency_start_date'] = start.isoformat() if start else None
                if view == 'list':
                    result['daily_production'] = ledger.daily_production(
                        ledger.efficiency_scope(source_rows, start, zone), result['read_at'], start, zone)
                if view in {'', 'list'}:
                    rows.sort(key=lambda row: (
                        seconds(row.get('platform_created_at')) or seconds(row.get('received_at'))
                        or seconds(row.get('first_started_at')) or 0, row['code'],
                    ), reverse=True)
                    try:
                        _, coverage, counts = cached_summary(self.server.console, ledger)
                        for row in rows:
                            row['retry_counts'] = counts_for(counts, row['id'])
                        result['retry_coverage'] = coverage
                    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError):
                        result['retry_coverage'] = None
                metrics = (ledger.metrics(rows, at=result['read_at'], days=days, zone=zone.key) if view == 'history'
                           else ledger.metrics(rows, days=days))
                result.update(requirements=rows, metrics=metrics,
                              total_rows=len(result['requirements']), csrf_token=self.server.ledger_token)
                if view in {'', 'efficiency'}:
                    result['benchmark'] = ledger.benchmark(rows)
                if view == 'history':
                    with self.server.efficiency_lock:
                        result['historical_timing'] = ledger.historical_timing(
                            rows, result['metrics'], result['read_at'],
                            execution_windows=execution_windows(self.server.console, source_rows),
                            historical_cutoff=lambda row, finish, cutoff: first_closure_cutoff(store, row, finish, cutoff))
                    try:
                        result['legacy_benchmark'] = json.loads(
                            (store.root / 'workbench/legacy-benchmark.json').read_text(encoding='utf-8'))
                    except (OSError, ValueError):
                        result['legacy_benchmark'] = None
                from store import clean
                token = result.pop('csrf_token')
                result = clean(result)
                if not remote:
                    result['csrf_token'] = token
                return self.json(200, result, head)
            if url.path == '/api/ledger/detail':
                from store import clean
                value = self.server.collector.ledger.detail(arg('id'))
                add_ledger_evidence(store, [value['requirement']], include_description=True, tasks=value['tasks'])
                return self.json(200, clean(value), head)
            if url.path == '/api/snapshot':
                return self.json(200, self.server.snapshot(), head)
            if url.path == '/api/session-usage':
                return self.json(200, self.server.console.session_usage(), head)
            if url.path == '/api/retry-activity':
                identifier = arg('id')
                ledger = self.server.collector.ledger
                with ledger.connection() as db:
                    exists = db.execute("SELECT 1 FROM requirements WHERE id=? AND json_extract(data,'$.resolved') IS NOT 1",
                                        (identifier,)).fetchone()
                if not exists:
                    raise ValueError('Unknown requirement')
                return self.json(200, retry_activity(self.server.console, ledger, identifier, arg('before')), head)
            if url.path == '/api/task':
                return self.json(200, store.detail(arg('id')), head)
            if url.path == '/api/knowledge':
                return self.json(200, store.knowledge(), head)
            if url.path == '/api/document':
                return self.json(200, store.document(arg('path')), head)
            if url.path == '/api/media':
                return self.file(store.media(arg('path')), head)
            if url.path == '/':
                body = (STATIC/'index.html').read_text().replace(
                    '<!-- console-dialogs -->', (CONSOLE_STATIC/'dialogs.html').read_text())
                if remote:
                    body = body.replace('<body>', '<body data-access="lan">').replace(
                        '本机 · 台账与制作记录', '局域网 · 只读访问')
                body = body.encode('utf-8')
                self.send_headers(200, len(body), 'text/html; charset=utf-8')
                if not head:
                    self.wfile.write(body)
                return
            static = {'/app.js': 'app.js', '/ledger.js': 'ledger.js', '/ledger.css': 'ledger.css', '/styles.css': 'styles.css', '/tokens.css': 'tokens.css'}
            if url.path in static:
                return self.file(STATIC / static[url.path], head)
            return self.json(404, {'error': '入口不存在'}, head)
        except FileNotFoundError:
            self.json(404, {'error': '文件或任务已不存在；稍后刷新查看最新记录。'}, head)
        except (ValueError, KeyError):
            self.json(400, {'error': '请求路径或记录不符合读取范围。'}, head)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except OSError:
            self.json(503, {'error': '记录暂时无法读取；请稍后刷新。'}, head)
        except Exception:
            self.json(500, {'error': '记录格式暂不兼容；其他任务仍可独立查看。'}, head)

    def file(self, path, head=False):
        with path.open('rb') as stream:
            length = path.stat().st_size
            start, end, code = 0, length - 1, 200
            extra = {'Accept-Ranges': 'bytes'}
            value = self.headers.get('Range')
            if value:
                match = re.fullmatch(r'bytes=(\d*)-(\d*)', value)
                if not match or not any(match.groups()) or length == 0:
                    return self.send_headers(416, 0, extra={'Content-Range': f'bytes */{length}'})
                first, last = match.groups()
                if first:
                    start = int(first)
                    end = min(int(last), end) if last else end
                else:
                    size = int(last)
                    start = max(0, length - size)
                if start > end or start >= length or (not first and int(last) == 0):
                    return self.send_headers(416, 0, extra={'Content-Range': f'bytes */{length}'})
                code = 206
                extra['Content-Range'] = f'bytes {start}-{end}/{length}'
            count = max(0, end - start + 1)
            mime = mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
            if path.suffix == '.js':
                mime = 'text/javascript'
            if mime.startswith('text/'):
                mime += '; charset=utf-8'
            self.send_headers(code, count, mime, extra)
            if head:
                return
            stream.seek(start)
            remaining = count
            while remaining:
                part = stream.read(min(256 * 1024, remaining))
                if not part:
                    break
                self.wfile.write(part)
                remaining -= len(part)


def main():
    parser = argparse.ArgumentParser(description='视频本地化工作台与需求台账（本机）')
    parser.add_argument('--port', type=int, default=8768)
    parser.add_argument('--workspace', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--console-only', action='store_true', help='Read existing records without starting a second ledger collector')
    parser.add_argument('--lan-network', type=ipaddress.IPv4Interface, help='Enable read-only LAN access, e.g. 192.168.1.10/24')
    parser.add_argument('--lan-allow', type=ipaddress.IPv4Network, action='append', default=[],
                        help='Allow read-only access from an additional private IPv4 subnet. Repeat for more subnets.')
    args = parser.parse_args()
    if not (args.workspace / 'AGENTS.md').is_file():
        parser.error('Workspace must contain AGENTS.md')
    if args.lan_allow and not args.lan_network:
        parser.error('--lan-allow requires --lan-network')
    if args.lan_network:
        private_networks = [ipaddress.ip_network(value) for value in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')]
        for allowed_network in (args.lan_network.network, *args.lan_allow):
            if not any(allowed_network.subnet_of(network) for network in private_networks):
                parser.error('LAN networks must be within private IPv4 ranges')
    bind = '0.0.0.0' if args.lan_network else '127.0.0.1'
    with WorkbenchServer((bind, args.port), args.workspace, collect=not args.console_only,
                         lan_interface=args.lan_network, lan_allow=args.lan_allow) as server:
        print(f'Workbench ready: http://127.0.0.1:{server.server_port}', flush=True)
        if args.lan_network:
            print(f'LAN read-only: http://{args.lan_network.ip}:{server.server_port}', flush=True)
        try:
            server.serve_forever(poll_interval=.5)
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
