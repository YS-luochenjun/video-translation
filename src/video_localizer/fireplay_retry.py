"""Bounded Fireplay publication retries that preserve the original attempts."""
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from .common import ROOT, file_hash, inside, lock, read_json, require, utc_now, write_json


def retry_upload(code, locale, spec, execute=False, root=ROOT, index=1):
    """Prepare a new upload attempt; this never calls the external connector."""
    from . import fireplay
    spec = fireplay.payload(spec)
    policy_file = Path(root) / 'config/fireplay-publication.json'
    policy = read_json(policy_file).get('completion', {}).get('upload_timeout_retry', {}) if policy_file.exists() else {}
    authority = spec.get('authority') or policy
    require(authority.get('authority') == 'user' and authority.get('authorization_ref') and authority.get('source_quote'),
            'Timeout re-upload needs an explicit user instruction or standing policy')
    evidence = inside(root, spec['timeout_evidence'])
    require(evidence.is_file() and re.search(r'timeout|timed.?out|超时', evidence.read_text(encoding='utf-8'), re.I),
            'Re-upload requires the actual timeout observation; an in-flight unknown is not enough')
    folder = fireplay._folder(code, root)
    path = folder / f'return-{index}.json'
    with lock(folder / 'request.lock'):
        outbox = read_json(path)
        matches = [(i, p) for i, p in enumerate(outbox['packages'], 1) if p['locale'] == locale]
        require(len(matches) == 1, 'Expected one exact outbox locale for re-upload')
        number, package = matches[0]
        key = f'upload-{number}'
        operation = outbox['operations'].get(key, {})
        require(operation.get('state') == 'unknown' and f'import-{number}' not in outbox['operations']
                and not operation.get('result'), 'Only an unknown upload without import or known resource can be retried')
        require(outbox['operations'].get('bind', {}).get('state') != 'unknown', 'Reconcile an in-flight binding before re-upload')
        require(file_hash(inside(root, package['file'])) == package['sha256'] and
                file_hash(inside(root, package['package']) / 'manifest.json') == package['manifest_sha256'],
                'Reviewed package changed before timeout re-upload')
        attempts = outbox.get('upload_attempts', {}).get(key, [])
        limit = policy.get('max_additional_attempts', 2)
        require(type(limit) is int and 0 < limit <= 2, 'Invalid automatic upload retry limit')
        if len(attempts) >= limit:
            grant = spec.get('one_time_retry', {})
            require(len(attempts) == limit and spec.get('authority')
                    and authority['authorization_ref'] != policy.get('authorization_ref')
                    and all(authority['authorization_ref'] != attempt['authority']['authorization_ref'] for attempt in attempts)
                    and grant == {'code': code, 'video_index': index, 'locale': locale,
                                  'video_sha256': package['sha256'], 'attempt': len(attempts) + 2}
                    and operation.get('attempt') == len(attempts) + 1,
                    'Upload retry limit reached; preserve the unresolved gap unless a new, exact one-time user grant applies')
        require(not any(a['timeout_evidence'] == spec['timeout_evidence'] and a['timeout_sha256'] == file_hash(evidence)
                        for a in attempts), 'Record a new timeout observation for each attempt')
        record = {'locale': locale, 'operation_id': key, 'next_attempt': len(attempts) + 2,
                  'previous_operation': operation, 'authority': authority,
                  'timeout_evidence': spec['timeout_evidence'], 'timeout_sha256': file_hash(evidence),
                  'video_sha256': package['sha256'], 'recorded_at': utc_now()}
        if len(attempts) >= limit:
            record['one_time_retry'] = grant
        if execute:
            attempt_number = len(attempts) + 1
            outbox.setdefault('upload_attempts', {}).setdefault(key, []).append(record)
            del outbox['operations'][key]
            if 'bind' in outbox['operations']:
                outbox.setdefault('binding_history', []).append(outbox['operations'].pop('bind'))
            if locale in outbox.get('deferred_uploads', {}):
                outbox.setdefault('upload_deferral_history', []).append(outbox['deferred_uploads'].pop(locale))
            outbox['state'] = 'ready'
            if locale not in outbox['pending_locales']:
                outbox['pending_locales'].append(locale)
            write_json(folder / 'receipts' / f'{index}-{key}-timeout-attempt-{attempt_number}.json', record)
            write_json(path, outbox)
        return {'state': 'retry_prepared' if execute else 'preview', 'record': record,
                'external_call_executed': False, 'next': 'Use fireplay-dispatch once for the new attempt; keep all previous unknown receipts'}


def retry_import(code, locale, spec, execute=False, root=ROOT, index=1):
    from . import fireplay
    spec = fireplay.payload(spec)

    policy = read_json(Path(root) / 'config/fireplay-publication.json').get('completion', {}).get('unknown_import_retry', {})
    require(policy.get('authority') == 'user' and policy.get('authorization_ref') and policy.get('source_quote'),
            'Import recovery needs standing user authorization')
    limit = policy.get('max_additional_attempts')
    require(type(limit) is int and 1 <= limit <= 2, 'Invalid import retry limit')
    folder = fireplay._folder(code, root)
    path = folder / f'return-{index}.json'
    with lock(folder / 'request.lock'):
        record, outbox = fireplay._record(code, root), read_json(path)
        fireplay._fresh(record)
        require(outbox['requirement_id'] == record['requirement_id']
                and outbox['content_version'] == record['content_version'], 'Requirement changed before import recovery')
        matches = [(number, package) for number, package in fireplay._active_packages(outbox)
                   if package['locale'] == locale]
        require(len(matches) == 1, 'Expected one exact active outbox locale for import recovery')
        number, package = matches[0]
        operations = outbox['operations']
        key = f'import-{number}'
        original = operations.get(key, {})
        attempts = outbox.get('import_attempts', {}).get(key, [])
        require(len(attempts) < limit, 'Import retry limit reached for this frozen locale')
        require(fireplay._unknown_import(operations, number) and not original.get('result')
                and original.get('tool') == 'material_upload_from_url'
                and not outbox.get('settled_locale_repair'),
                'Import recovery requires an unknown ordinary import and a verified uploaded resource')
        require(operations.get('bind', {}).get('state') != 'unknown',
                'Reconcile the in-flight binding before retrying import')
        upload = operations[f'upload-{number}']['result']
        items = original['arguments']['items']
        require(len(items) == 1 and items[0].get('already_in_r2') is True
                and items[0].get('resource_id') == upload['resourceId'] and items[0].get('url') == upload['publicUrl'],
                'Import recovery must reuse the exact verified resource')
        failed_batch = outbox.get('import_batches', {}).get(original.get('batch_id'), {})
        failure_path = original.get('last_observed_receipt') or failed_batch.get('last_observed_receipt')
        require(failure_path, 'Record the original transient Fireplay response first')
        failure = inside(root, failure_path)
        response = read_json(failure)['response']
        require(isinstance(response, dict), 'Original import needs an observed transient Fireplay failure')
        if not response.get('isError'):
            response = fireplay.payload(response)
            if failed_batch and failure_path == failed_batch.get('last_observed_receipt') and response.get('results'):
                slot = failed_batch['operation_ids'].index(key)
                response = next((row for row in response['results'] if row.get('item_index') == slot), {})
            require(not fireplay._collect(response, 'material_id'),
                    'Reuse or verify the known Fireplay material before retrying import')
        serialized = json.dumps(response, ensure_ascii=False)
        transient = '|'.join(str(status) for status in policy['transient_http_statuses'])
        require(bool(re.search(
            rf'(?i)(?:\bHTTP(?:\s+status)?\s+|"(?:status|statusCode|http_status|code)"\s*:\s*"?)'
            rf'(?:{transient})\b|\b(?:timeout|timed out)\b|超时', serialized)),
            'Original import needs an observed transient Fireplay failure')
        check = spec.get('reconciliation', {})
        require(check.get('original_operation') == original['id']
                and check.get('resource_id') == upload['resourceId']
                and check.get('video_sha256') == package['sha256']
                and check.get('outcome') in ('not_found', 'inconclusive')
                and not check.get('material_id') and check.get('checked_at')
                and isinstance(check.get('evidence'), list) and check['evidence'],
                'Read the exact resource and requirement first, and reuse any matching material ID')
        checked_at = datetime.fromisoformat(check['checked_at'].replace('Z', '+00:00'))
        dispatched_at = datetime.fromisoformat(original['dispatched_at'])
        require(checked_at.tzinfo is not None and checked_at >= dispatched_at
                and -60 <= (datetime.now(timezone.utc) - checked_at).total_seconds() <= 600,
                'Refresh reconciliation for this import before retrying')
        for evidence in check['evidence']:
            saved = inside(root, evidence['path'])
            require(saved.is_file() and file_hash(saved) == evidence['sha256'],
                    'Import reconciliation evidence is missing or changed')
        fireplay._verify_frozen_package(code, record, package, root, {})
        operation = {'id': f'{key}-retry-{len(attempts) + 2}', 'tool': original['tool'],
                     'arguments': {'items': items}, 'materialize': None, 'state': 'unknown',
                     'dispatched_at': utc_now(), 'content_version': outbox['content_version']}
        if execute:
            outbox.setdefault('import_attempts', {}).setdefault(key, []).append({
                'previous_operation': original, 'new_operation_id': operation['id'],
                'failure_receipt': {'path': failure_path, 'sha256': file_hash(failure)},
                'reconciliation': check, 'authority': policy['authorization_ref']})
            operations[key] = operation
            write_json(path, outbox)
        return {'state': 'dispatch_once' if execute else 'preview', 'operation': operation,
                'external_call_executed': False, 'authorization_ref': policy['authorization_ref'],
                'next': 'Execute this single Fireplay import once and record its distinct operation ID with fireplay-receipt'}
