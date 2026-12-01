"""Read execution boundaries for dedicated production chats, not their contents."""
from collections import defaultdict
import json
from pathlib import Path
import re
import sqlite3

from video_localizer.common import object_hash
from video_localizer.ledger import seconds


ACTIVITY = {'reasoning', 'function_call', 'custom_tool_call', 'web_search_call', 'image_generation_call'}
WAITS = {'request_user_input', 'request_user_input_async', 'request_permissions'}
KINDS = re.compile(rb'"(?:task_started|task_complete|turn_aborted|reasoning|function_call|custom_tool_call|'
                   rb'web_search_call|image_generation_call|function_call_output|custom_tool_call_output|session_meta)"')


def read_turns(path, identifier, cutoff=None):
    turns, turn, matched = [], None, False

    def record_end(active, end):
        if active['start'] is not None and end > active['start']:
            pauses = active['pauses'] + [(start, end) for start in active['waiting'].values()]
            turns.append((active['start'], end, pauses))

    with path.open('rb') as stream:
        for line in stream:
            if not line.endswith(b'\n'):
                break
            if not KINDS.search(line):
                continue
            try:
                record = json.loads(line)
                channel, payload = record['type'], record['payload']
                kind = payload.get('type')
                at = seconds(record.get('timestamp'))
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            if channel == 'session_meta':
                if payload.get('id') != identifier:
                    return None
                matched = True
            if not matched or at is None:
                continue
            if cutoff is not None and at > cutoff:
                break
            if channel == 'event_msg' and kind == 'task_started':
                turn = {'id': payload.get('turn_id'), 'sent': at, 'start': None, 'last': None,
                        'pauses': [], 'waiting': {}}
            elif turn is not None and at >= turn['sent']:
                if (channel == 'event_msg' and kind in {'task_complete', 'turn_aborted'}
                        and turn['id'] and turn['id'] == payload.get('turn_id')):
                    record_end(turn, at)
                    turn = None
                elif channel == 'response_item':
                    if kind in ACTIVITY:
                        if turn['start'] is None:
                            turn['start'] = at
                        turn['last'] = at
                    elif turn['start'] is not None and kind in {'function_call_output', 'custom_tool_call_output'}:
                        turn['last'] = at
                    call = payload.get('call_id')
                    if call and kind in {'function_call', 'custom_tool_call'}:
                        if str(payload.get('name')).rsplit('.', 1)[-1] in WAITS:
                            turn['waiting'][call] = at
                    elif call in turn['waiting'] and kind in {'function_call_output', 'custom_tool_call_output'}:
                        turn['pauses'].append((turn['waiting'].pop(call), at))
    if cutoff is not None and turn is not None and turn['last'] is not None:
        record_end(turn, turn['last'])
    return turns if matched else None


def first_closure_cutoff(store, row, finish, cutoff):
    code = row['code']
    if not re.fullmatch(r'[A-Za-z0-9_-]+', code):
        return cutoff
    for path in store.glob(f'state/fireplay/{code}/delivery-closures', '*.json'):
        receipt = store.read(path)
        if (not isinstance(receipt, dict) or receipt.get('complete') is not True
                or receipt.get('code') != code or row['id'] != 'fireplay:' + str(receipt.get('requirement_id'))
                or receipt.get('content_version') != row.get('content_version')
                or receipt.get('verified_count') != row['task_count'] or receipt.get('expected_count') != row['task_count']):
            continue
        identity = {key: value for key, value in receipt.items() if key != 'closed_at'}
        if Path(path).stem != object_hash(identity):
            continue
        closed = seconds(receipt.get('closed_at'))
        if closed is not None and finish <= closed < cutoff:
            cutoff = closed
    return cutoff


def bound_threads(store, row):
    linked = {chat['threadId'] for chat in row.get('threads', []) if chat.get('threadId')}
    if row.get('origin') != 'fireplay':
        videos = {video['id']: {(video.get('thread') or {}).get('threadId')} & linked
                  for video in row.get('videos', [])}
        return videos if videos and all(videos.values()) else {None: linked}
    code = row['code']
    if not re.fullmatch(r'[A-Za-z0-9_-]+', code):
        return {}
    folder = f'state/fireplay/{code}/'
    request = store.read(folder + 'request.json')
    if (request.get('code') != code or row['id'] != 'fireplay:' + str(request.get('requirement_id'))
            or request.get('content_version') != row.get('content_version')):
        return {}
    owners = {}
    for video in request.get('videos', []):
        chat = video.get('chat') or request.get('chat') or {}
        if chat.get('threadId') not in linked:
            return {}
        video_owners = owners.setdefault('video:' + str(video['index']), set())
        visited = set()
        while chat.get('threadId') and chat['threadId'] not in visited:
            current = chat['threadId']
            visited.add(current)
            video_owners.add(current)
            previous, receipt = chat.get('predecessor_thread_id'), chat.get('migration_receipt')
            if not previous:
                break
            if not isinstance(receipt, str) or not receipt.startswith(folder):
                return {}
            handoff = store.read(receipt)
            if (handoff.get('status') != 'READY' or handoff.get('requirement_id') != request['requirement_id']
                    or handoff.get('content_version') != request.get('content_version')
                    or not any(item.get('code') == code and item.get('old_thread_id') == previous
                               and item.get('new_thread_id') == current for item in handoff.get('replacements', []))):
                return {}
            video_owners.add(previous)
            previous_chat = handoff.get('previous_chat') or {}
            chat = previous_chat if previous_chat.get('threadId') == previous else {}
    return owners


def execution_windows(console, rows):
    owners, threads = None, None
    demands = defaultdict(set)

    def load(identifier, requirement, cutoff):
        if demands[identifier] != {requirement} or identifier not in threads:
            return None
        path = Path(threads[identifier].get('rollout_path') or '')
        if not path.is_absolute():
            return None
        try:
            path = path.resolve(strict=True)
            if not any(path.is_relative_to(console.home.resolve()/area) for area in ('sessions', 'archived_sessions')):
                return None
            return read_turns(path, identifier, cutoff)
        except (OSError, RuntimeError):
            return None

    def lookup(row, cutoff=None):
        nonlocal owners, threads
        if owners is None:
            owners = {item['id']: bound_threads(console.store, item) for item in rows}
            for item in rows:
                identifiers = set().union(*owners[item['id']].values())
                for identifier in identifiers | {chat.get('threadId') for chat in item.get('threads', [])}:
                    demands[identifier].add(item['id'])
            try:
                threads = {thread['id']: thread for thread in console.threads()}
            except (OSError, sqlite3.Error):
                threads = {}
        sources = owners.get(row['id'], {})
        identifiers = set().union(*sources.values())
        turns = {identifier: load(identifier, row['id'], cutoff) for identifier in identifiers}
        all_windows = [window for records in turns.values() for window in records] if (
            all(records is not None for records in turns.values())
            and all(any(turns[identifier] for identifier in source) for source in sources.values())
        ) else []
        ambiguous = {identifier for identifier in identifiers
                     if sum(identifier in source for source in sources.values()) > 1}
        by_video = {video: [window for identifier in source for window in turns[identifier]]
                    for video, source in sources.items()
                    if video is not None and not source & ambiguous
                    and all(turns[identifier] is not None for identifier in source)}
        return all_windows, by_video

    return lookup
