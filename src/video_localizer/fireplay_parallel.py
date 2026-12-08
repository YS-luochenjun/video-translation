"""Persistent source ownership for host-delegated Fireplay production.

This is a coordination journal, not a process runner or a security sandbox.
It never creates chats, submits models, changes budgets, or writes to Fireplay.
Unknown dispatches and expired leases retain ownership until reconciled.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import re

from .common import ROOT, file_hash, inside, lock, object_hash, read_json, require, utc_now, write_json
from .fireplay import _code, _uuid


LIVE = {'active', 'dispatch_unknown', 'blocked'}
TERMINAL = {'worker_complete', 'released'}
SLOT_LOCK_WAIT_SECONDS = 30


def policy(root=ROOT):
    path = Path(root) / 'config/fireplay-parallel.json'
    value = read_json(path) if path.exists() else {'enabled': False}
    for field, default in (('max_active_sources_per_requirement', 2),
                           ('max_active_sources_global', 15), ('lease_minutes', 120)):
        number = value.get(field, default)
        if number is None and field != 'lease_minutes':
            value[field] = None
            continue
        require(isinstance(number, int) and not isinstance(number, bool) and number > 0,
                'Parallel policy limits must be positive integers or null; lease_minutes must be positive')
        value[field] = number
    return value


def _path(root):
    return Path(root) / 'state/fireplay/parallel.json'


def _state(root):
    path = _path(root)
    return read_json(path) if path.exists() else {'schema_version': 1, 'tasks': {}}


def slot_lock(root):
    return lock(_path(root).with_suffix('.lock'), wait_seconds=SLOT_LOCK_WAIT_SECONDS)


def paused_locales(record, video, root, missing, packages=None):
    """A closed, publication-blocked version remains pending, but needs no compute."""
    from .delivery_layout import catalog
    from .fireplay_publication import publication_decision, ACCEPTABLE
    root = Path(root)
    if packages is None:
        index = catalog(root)
        if not index.exists():
            index = root / 'outputs/index.json'
        packages = read_json(index).get('entries', []) if index.exists() else []
    outbox = root / 'state/fireplay' / record['code'] / f'return-{video["index"]}.json'
    if outbox.exists() and read_json(outbox).get('state') != 'returned':
        return []
    latest = {}
    for entry in packages:
        if (entry.get('origin_run_id') in video.get('members', [])
                and entry.get('source_sha256') == video.get('source', {}).get('sha256')
                and entry.get('target_language') in missing):
            locale = entry['target_language']
            if locale not in latest or (entry.get('archived_at') or '') >= (latest[locale].get('archived_at') or ''):
                latest[locale] = entry
    paused = []
    for locale, entry in latest.items():
        run_id, digest = entry['origin_run_id'], entry.get('video_sha256')
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}', run_id) or not digest:
            continue
        marker = root / 'state/storage-closed' / (run_id + '.json')
        if not marker.is_file() or (root / 'runs/.locks' / (run_id + '.lock')).exists():
            continue
        closed = read_json(marker)
        if closed.get('run') != run_id or closed.get('video_sha256') != digest:
            continue
        decision = publication_decision(record['code'], digest, root)
        if decision and decision not in ACCEPTABLE:
            paused.append(locale)
    return sorted(paused)


def active_sources(root, registry=None):
    from .fireplay_submission import coverage
    from .delivery_layout import catalog
    from .fireplay_monitor import _exclusion, _platform_rejected, _state as monitor_state
    root = Path(root)
    platform_status = monitor_state(root)
    monitor_config_path = root / 'config/fireplay-monitor.json'
    monitor_config = read_json(monitor_config_path) if monitor_config_path.exists() else {}
    index = catalog(root)
    if not index.exists():
        index = root / 'outputs/index.json'
    packages = read_json(index).get('entries', []) if index.exists() else []
    if registry is None:
        registry = _state(root)['tasks']
    active = {(task['requirement_id'], task['video_index']) for task in registry.values()
              if task['state'] in LIVE}
    for path in (Path(root) / 'state/fireplay').glob('*/request.json'):
        record = read_json(path)
        shared = record.get('chat', {}).get('threadId')
        shared_policy = record.get('thread_policy') != 'one_chat_per_source_video_all_locales'
        withdrawn = _exclusion(monitor_config, record['code'], record['requirement_id'])
        rejected = _platform_rejected(record, platform_status)
        for video in record['videos']:
            chat = video.get('chat', {})
            if (withdrawn or rejected) and chat.get('state') == 'ready':
                continue
            inherited = shared_policy and chat.get('threadId') == shared and video['index'] != 1
            occupied = (chat.get('state') in {'reserved', 'unknown', 'ready'}
                        and (not inherited or video.get('members')))
            key = record['requirement_id'], video['index']
            if occupied and key not in active:
                progress = coverage(record, video, root)
                missing = progress['missing_locales']
                if not progress['complete'] and (not missing or paused_locales(record, video, root, missing, packages) != missing):
                    active.add(key)
    return active


def capacity(root, active=None):
    limit = policy(root)['max_active_sources_global']
    count = len(active_sources(root) if active is None else active)
    return {'active_source_count': count, 'max_active_sources_global': limit,
            'available_source_slots': max(0, limit - count) if limit is not None else None}


def _record(code, root):
    return read_json(inside(Path(root) / 'state/fireplay', _code(code)) / 'request.json')


def _owner(record):
    chat = record.get('chat', {})
    require(chat.get('state') == 'ready' and _uuid(chat.get('threadId')),
            'Parallel production requires the existing ready owner chat')
    return chat['threadId']


def _scope(record, video, root):
    """Derive paths from the registered source only; callers cannot widen them."""
    root = Path(root).resolve()
    require(record.get('budget') and video.get('members') and video.get('pilot'),
            'Source needs owner fireplay-start and its original shared budget before delegation')
    source = video.get('source') or {}
    sha = source.get('sha256')
    require(isinstance(sha, str) and re.fullmatch('[0-9a-f]{64}', sha),
            'Source must have a registered SHA256 before delegation')
    source_path = inside(root, source.get('path', ''))
    require(source_path.is_file() and file_hash(source_path) == sha,
            'Source file is missing or its current SHA256 changed')
    runs = list(dict.fromkeys([*(video.get('members') or []),
                              *([video['pilot']] if video.get('pilot') else [])]))
    paths = []
    for name in runs:
        require(isinstance(name, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}', name),
                'Registered run id is invalid')
        path = inside(root, 'runs/' + name)
        paths.append(path.relative_to(root).as_posix())
    identity = {'requirement_id': record['requirement_id'],
                'content_version': video.get('source_scope_content_version', record['content_version']),
                'video_index': video['index'], 'source_sha256': sha}
    return {'task_id': object_hash(identity), **identity,
            'source_path': source_path.relative_to(root).as_posix(),
            'targets': list(video.get('targets') or record.get('targets') or []),
            'allowed_paths': sorted(set(paths)), 'budget_id': record.get('budget'),
            'owner_thread_id': _owner(record)}


def _expiry(task):
    raw = task.get('lease_expires_at')
    return bool(raw and datetime.fromisoformat(raw) <= datetime.now(timezone.utc))


def _public(task):
    return {**task, 'lease_expired': _expiry(task), 'auto_reassign': False,
            'whole_requirement_complete': False}


def status(code=None, root=ROOT):
    if code is not None:
        _code(code)
    tasks = [_public(t) for t in _state(root)['tasks'].values() if code is None or t['code'] == code]
    return {'policy': policy(root), 'tasks': tasks, **capacity(root),
            'external_actions': False, 'whole_requirement_completion_authority': 'existing_owner_only'}


def plan(code, root=ROOT):
    """Read-only source plan. Existing work must be inspected before a claim."""
    record = _record(code, root)
    owner = _owner(record)
    registry = _state(root)['tasks']
    settings = policy(root)
    result = []
    for video in record['videos']:
        item = {'video_index': video['index'], 'targets': video.get('targets', []), 'runnable': False}
        from .fireplay_submission import coverage
        if coverage(record, video, root)['complete']:
            item.update(state='already_bound', reason='All source locales already have verified acceptance; do not reproduce')
            result.append(item)
            continue
        if not record.get('budget') or not video.get('members') or not video.get('pilot'):
            item.update(state='needs_owner_start', reason='Owner must bind source runs to the existing shared budget before claiming')
            result.append(item)
            continue
        try:
            scope = _scope(record, video, root)
        except Exception as exc:
            # Missing/changed sources stay explicit, without fabricating a worker.
            from .common import WorkflowError
            if not isinstance(exc, (WorkflowError, FileNotFoundError)):
                raise
            item.update(state='source_not_ready', reason=str(exc))
        else:
            existing = registry.get(scope['task_id'])
            other = [t for t in registry.values() if t['requirement_id'] == scope['requirement_id']
                     and t['video_index'] == scope['video_index'] and t['state'] in LIVE
                     and t['task_id'] != scope['task_id']]
            item.update(scope, state=existing['state'] if existing else 'unclaimed',
                        runnable=settings.get('enabled') is True and not existing and not other and not record.get('blockers'),
                        task=_public(existing) if existing else None,
                        previous_live_claims=[t['task_id'] for t in other])
        result.append(item)
    return {'code': code, 'owner_thread_id': owner, 'budget_id': record.get('budget'),
            'sources': result, 'policy': policy(root), 'read_only': True,
            'next_action': 'Owner inspects existing tasks/files, claims its own source, then claims one independent source before spawning a child'}


def _evidence(paths, root, allowed=None):
    require(isinstance(paths, list) and bool(paths), 'Actual evidence files are required')
    result = []
    for value in paths:
        require(isinstance(value, str), 'Evidence must contain workspace-relative paths')
        path = inside(root, value)
        require(path.is_file(), 'Evidence file does not exist')
        if allowed is not None:
            require(any(path.is_relative_to(inside(root, folder)) for folder in allowed),
                    'Completion evidence is outside the assigned source paths')
        result.append({'path': path.relative_to(Path(root).resolve()).as_posix(), 'sha256': file_hash(path)})
    return result


def _touch(task, settings):
    task['updated_at'] = utc_now()
    task['lease_expires_at'] = (datetime.now(timezone.utc) + timedelta(minutes=settings['lease_minutes'])).isoformat(timespec='seconds')


def _current(task, record, root):
    video = next((v for v in record['videos'] if v['index'] == task['video_index']), None)
    require(video is not None, 'Assigned source was removed; reconcile or release the old task')
    scope = _scope(record, video, root)
    require(scope['task_id'] == task['task_id'], 'Assigned source or content version changed; review before continuing')
    require(scope['allowed_paths'] == task['allowed_paths'], 'Assigned run paths changed; reconcile the source scope')
    require(scope['targets'] == task['targets'] and scope['budget_id'] == task['budget_id'],
            'Assigned targets or shared budget changed; review the original claim')


def _migration_release(task, record, spec, root):
    chat = record['chat']
    receipt = chat.get('migration_receipt')
    require(spec.get('action') == 'release' and spec.get('actor_id') == _owner(record)
            and chat.get('predecessor_thread_id') == task['owner_thread_id']
            and isinstance(receipt, str) and receipt
            and spec.get('migration_receipt') == receipt
            and receipt in (spec.get('evidence') or []),
            'Owner chat changed; release requires the recorded migration receipt')
    path = inside(root, receipt)
    handoff = read_json(path)
    matches = [item for item in handoff.get('replacements', [])
               if item.get('code') == task['code']]
    require(handoff.get('status') == 'READY' and len(matches) == 1
            and matches[0].get('old_thread_id') == task['owner_thread_id']
            and matches[0].get('new_thread_id') == _owner(record),
            'Migration receipt does not confirm this source owner handoff')
    return {'previous_owner_thread_id': task['owner_thread_id'],
            'successor_thread_id': _owner(record), 'receipt': receipt,
            'sha256': file_hash(path)}


def update(code, spec, root=ROOT):
    require(isinstance(spec, dict), 'Expected a parallel update object')
    settings = policy(root)
    require(settings.get('enabled') is True, 'Source parallel production is not enabled')
    action = spec.get('action')
    require(action in {'claim', 'heartbeat', 'release', 'block', 'complete', 'reconcile'},
            'Unknown parallel action')
    path = _path(root)
    with slot_lock(root):
        state = _state(root)
        record = _record(code, root)
        owner = _owner(record)
        actor = spec.get('actor_id')
        token = spec.get('claim_token')
        require(isinstance(token, str) and 8 <= len(token) <= 200, 'Stable claim_token of 8 to 200 characters is required')
        require('allowed_paths' not in spec, 'Write paths are derived from the registered source; overrides are prohibited')
        if action == 'claim':
            require(record.get('thread_policy') != 'one_chat_per_source_video_all_locales',
                    'Dedicated source chats reserve their place with fireplay-chat')
            require(actor == owner and spec.get('owner_thread_id') == owner,
                    'Only the existing owner chat can claim a source')
            require(not record.get('blockers'), 'Resolve requirement blockers before delegation')
            video = next((v for v in record['videos'] if v['index'] == spec.get('video_index')), None)
            require(video is not None, 'Exact registered video_index is required')
            from .fireplay_submission import coverage
            require(not coverage(record, video, root)['complete'],
                    'Source is already fully bound; no automatic reproduction')
            scope = _scope(record, video, root)
            previous = state['tasks'].get(scope['task_id'])
            if previous and previous['claim_token'] == token:
                _current(previous, record, root)
                return _public(previous)
            require(not previous or previous['state'] == 'released', 'Source already has an owner; inspect its current claim')
            require(not any(t['state'] in LIVE and t['requirement_id'] == scope['requirement_id']
                            and t['video_index'] == scope['video_index'] for t in state['tasks'].values()),
                    'A previous source/content version still owns this video; reconcile or release it')
            live = active_sources(root, state['tasks'])
            global_limit = settings['max_active_sources_global']
            requirement_limit = settings['max_active_sources_per_requirement']
            already_counted = (scope['requirement_id'], scope['video_index']) in live
            require(already_counted or global_limit is None or len(live) < global_limit, 'Global active source limit reached')
            require(already_counted or requirement_limit is None or sum(key[0] == scope['requirement_id'] for key in live)
                    < requirement_limit, 'Requirement active source limit reached')
            kind = spec.get('assignee_kind')
            require(kind in ('owner', 'subagent'), 'Assignee kind must be owner or subagent')
            assignee = spec.get('assignee_id')
            require((kind == 'owner' and assignee == owner) or (kind == 'subagent' and not assignee),
                    'Owner claims must use the owner id; child dispatch must start unknown before actual spawn')
            task = {**scope, 'code': code, 'claim_token': token, 'assignee_kind': kind,
                    'assignee_id': assignee, 'state': 'active' if kind == 'owner' else 'dispatch_unknown',
                    'created_at': utc_now(), 'history': list(previous.get('history', [])) if previous else [],
                    'permissions': {'production_only': True, 'paid_submission': False, 'budget_mutation': False,
                                    'platform_submission': False, 'spawn_children': False}}
            if previous:
                task['history'].append({'action': 'previous_claim', 'task': {k: v for k, v in previous.items() if k != 'history'}})
        else:
            task = state['tasks'].get(spec.get('task_id'))
            require(task is not None and task['code'] == code, 'Exact existing source task is required')
            require(task['claim_token'] == token, 'Claim token does not match')
            require(actor == owner or (actor == task.get('assignee_id') and actor is not None),
                    'Only the owner or the assigned worker can update this task')
            migration = None
            if task['owner_thread_id'] != owner:
                migration = _migration_release(task, record, spec, root)
            if action == 'release':
                require(actor == owner, 'Only the owner chat can release source ownership')
                require(spec.get('relinquish') is True and spec.get('work_stopped') is True and spec.get('reason'),
                        'Release requires explicit relinquish, stopped-work confirmation and reason')
                if task['state'] == 'dispatch_unknown':
                    require(spec.get('reconciled_no_worker') is True,
                            'Unknown dispatch must be reconciled before release; expiry is insufficient')
                task['release_evidence'] = _evidence(spec.get('evidence'), root)
                if migration:
                    task['release_migration'] = migration
                task['state'] = 'released'
            elif action == 'reconcile':
                require(actor == owner, 'Only the owner chat can reconcile actual worker identity')
                require(task['state'] == 'dispatch_unknown', 'Only unknown dispatch accepts a worker receipt')
                assignee = spec.get('assignee_id')
                require(isinstance(assignee, str) and bool(assignee.strip()) and assignee != owner,
                        'Actual distinct spawned worker id is required')
                task['dispatch_evidence'] = _evidence(spec.get('evidence'), root)
                require(any(assignee in inside(root, item['path']).read_text(encoding='utf-8')
                            for item in task['dispatch_evidence']), 'Dispatch evidence must contain the actual worker id')
                task.update(assignee_id=assignee, state='active')
                # A stale task can be attached to its real worker for recovery, but cannot proceed.
                try:
                    _current(task, record, root)
                except Exception as exc:
                    from .common import WorkflowError
                    if not isinstance(exc, (WorkflowError, FileNotFoundError)):
                        raise
                    task.update(state='blocked', reason='Stale source scope after dispatch: ' + str(exc))
            else:
                require(task['state'] in LIVE and task['state'] != 'dispatch_unknown',
                        'Reconcile actual worker first; completed/released tasks cannot continue')
                if action == 'block':
                    require(spec.get('reason'), 'Blocked source needs a concrete reason')
                    task['block_evidence'] = _evidence(spec.get('evidence'), root)
                    task.update(state='blocked', reason=spec['reason'])
                else:
                    if action == 'heartbeat':
                        require(task['state'] == 'active', 'Blocked source needs explicit owner review, not an automatic resume')
                    elif action == 'complete':
                        require(task['state'] == 'active', 'Blocked source cannot be completed')
                    _current(task, record, root)
                    if action == 'complete':
                        task['completion_evidence'] = _evidence(spec.get('evidence'), root, task['allowed_paths'])
                        task.update(state='worker_complete', result='handed_off_for_owner_review')
        _touch(task, settings)
        task['history'].append({'action': action, 'actor_id': actor, 'at': utc_now(),
                                'state': task['state'], 'reason': spec.get('reason')})
        state['tasks'][task['task_id']] = task
        write_json(path, state)
        return _public(task)


def instruction(root=ROOT, *, legacy=False):
    settings = policy(root)
    if settings.get('enabled') is not True:
        return ''
    requirement_limit = settings['max_active_sources_per_requirement']
    global_limit = settings['max_active_sources_global']
    if not legacy and settings.get('worker_kind') == 'source_chat':
        return (f'\n每个原片会话只制作自己的原片和指定语种，全部原片共用本需求原账本。'
                f'调度端在建聊前全局登记原片名额，当前上限为 {global_limit}。'
                '各会话分批回传自己的成片。整单状态由已登记的协调会话收口。')
    limits = ('每需求活跃原片不设数量上限，' if requirement_limit is None
              else f'每需求最多{requirement_limit}条活跃原片（含负责聊天），')
    limits += ('全局活跃原片不设数量上限。' if global_limit is None
               else f'全局登记最多{global_limit}条。')
    return ('\n多原片按原片并行：保留本需求原负责聊天和共享预算，先读 agent/workflows/fireplay-parallel.md，'
            '用 fireplay-parallel plan 登记前检查各原片现场；负责聊天先认领自己处理的原片，'
            '再逐条claim登记dispatch_unknown，实际spawn子代理后用真实回执reconcile绑定。'
            f'{limits}每条原片仅一个负责人，'
            '子代理只写分派run目录、不再分派、不新建预算、不发付费模型、不做平台提交；'
            '所需付费调用交原负责聊天沿原账本调度。已发模型及未知费用先查原任务，不重复制作。'
            'lease到期不自动夺取；unknown先核查真实子代理。子代理完成只代表交回审核，'
            '原聊天负责正式封装、逐版固定提交和全部原片/语言completion-check及close。')
