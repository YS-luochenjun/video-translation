"""Narrow revision reviews that preserve funded production."""
import re

from .common import file_hash, require, utc_now, write_json


def recover_snapshot_punctuation(previous, snap, sources, decision, targets, folder, root):
    from .common import object_hash
    from .fireplay import REQUIREMENT_CONTENT_FIELDS

    before, after = previous['snapshot']['brief'], snap['brief']
    original, current = before.get('description') or '', after.get('description') or ''
    prior_recovery = previous['snapshot'].get('punctuation_recovery')
    if prior_recovery and snap['content_version'] == prior_recovery['live_content_sha256']:
        return {**snap, 'content_version': previous['content_version'], 'punctuation_recovery': prior_recovery}
    damaged_spans = list(re.finditer('\ufffd+', original))
    require(decision.get('reviewed_content_version') == previous['content_version']
            and decision.get('revision_reason') and previous.get('budget')
            and all(before.get(field) == after.get(field) for field in REQUIREMENT_CONTENT_FIELDS if field != 'description')
            and not previous['snapshot'].get('attachment_fallback') and not snap.get('attachment_fallback')
            and targets == previous['targets']
            and [(item['source_url'], item['targets']) for item in sources]
            == [(item['source_url'], item['targets']) for item in previous['videos']]
            and snap['row'].get('canBindMaterials') is True
            and snap['row'].get('assigneeIds') == previous['snapshot']['row'].get('assigneeIds')
            and len(damaged_spans) == 1,
            'Snapshot punctuation recovery needs unchanged funded scope and one corrupted character span')
    span = damaged_spans[0]
    require(any(original[:span.start()] + punctuation + original[span.end():] == current
                for punctuation in '，。；、,.!?！？'),
            'Snapshot recovery can only resolve one corrupted punctuation mark')
    archive = folder / 'revisions' / (object_hash(previous) + '.json')
    write_json(archive, previous)
    return {**snap, 'content_version': previous['content_version'], 'punctuation_recovery': {
        'live_content_sha256': snap['content_version'], 'prior_snapshot': archive.relative_to(root).as_posix(),
        'reason': decision['revision_reason'], 'reviewed_at': utc_now(),
    }}


def accept_delivery_clarification(previous, snap, sources, decision, targets, folder, root):
    """Accept specific delivery specs without changing the inputs of funded work."""
    from .common import object_hash

    before, after = previous['snapshot']['brief'], snap['brief']
    stable_fields = ('id', 'code', 'deptId', 'title', 'refText', 'assetType', 'quantity', 'locales', 'channels')
    require(decision.get('reviewed_content_version') == previous['content_version']
            and decision.get('revision_reason') and previous.get('budget')
            and snap['row'].get('status') in ('not_started', 'in_progress', 'pending_upload')
            and snap['row'].get('canBindMaterials') is True
            and all(before.get(key) == after.get(key) for key in stable_fields)
            and previous['targets'] == targets
            and [(v['source_url'], v['targets']) for v in previous['videos']]
            == [(v['source_url'], v['targets']) for v in sources]
            and not any(folder.glob('return-*.json')),
            'Delivery clarification needs the exact prior version, unchanged funded scope and no existing return')
    old_text, new_text = before.get('description') or '', after.get('description') or ''
    start = next((i for i, (a, b) in enumerate(zip(old_text, new_text)) if a != b), len(old_text))
    end = start + len(new_text) - len(old_text)
    require(end > start and new_text[end:] == old_text[start:],
            'Delivery clarification must be a single addition to the original description')
    added = re.sub(r'[\s.。！!，,；;]', '', new_text[start:end])
    match_source_title = added == '标题文字要大一些跟原视频中差不多'
    require(added and (match_source_title or re.fullmatch(
        r'(?:(?:直接翻译)?(?:尺寸|画幅|比例)[:：]?9[:：]16)?'
        r'(?:(?:声音|音频)(?:要|需)?清晰)?', added)),
        'Delivery clarification only supports adding 9:16, clear audio or the source-matched title size')
    rules = dict(previous.get('delivery_specifications', {}))
    if '9:16' in added.replace('：', ':'):
        rules['aspect_ratio'] = [9, 16]
    if added.endswith('清晰'):
        rules['clear_audio'] = True
    if match_source_title:
        rules['title_scale'] = 'match_source'
    archive = folder / 'revisions' / (object_hash(previous) + '.json')
    write_json(archive, previous)
    return {**previous, 'content_version': snap['content_version'], 'delivery_specifications': rules,
            'revision_history': [*previous.get('revision_history', []), {
                'content_version': previous['content_version'], 'scope': 'delivery_clarification',
                'new_content_version': snap['content_version'], 'path': archive.relative_to(root).as_posix(),
                'reason': decision['revision_reason'], 'reviewed_at': utc_now()}]}


def verify_delivery_specifications(specs, movie, quality_records, video_sha256):
    # Title scale is a relative visual judgment in the existing publication review.
    if 'aspect_ratio' not in specs and not specs.get('clear_audio'):
        return
    from .media import probe

    media = probe(movie)
    if 'aspect_ratio' in specs:
        width, height = specs['aspect_ratio']
        require(media['width'] * height == media['height'] * width,
                'Final video does not match the clarified aspect ratio')
    if specs.get('clear_audio'):
        require(media['has_audio'] and any(
            q.get('video_sha256') == video_sha256
            and (q.get('decision') == 'pass' or (q.get('audio_model_check') or {}).get('decision') == 'pass')
            for q in quality_records),
            'Clarified clear-audio delivery needs a hash-bound passing audio review')


def linked_repair_request(previous, decision, root):
    from copy import deepcopy
    from .common import inside, read_json
    from . import bundles
    reference = decision.get('repair_continuity')
    if not reference:
        return previous
    require(decision.get('continue_user_requested_repair') is True
            and decision.get('repair_authority') == 'user'
            and decision.get('repair_authorization_ref') and decision.get('repair_source_quote'),
            'Linked repair requires explicit user repair authority')
    evidence = inside(root, reference['path'])
    require(evidence.is_file() and file_hash(evidence) == reference['sha256'],
            'Linked repair continuity evidence changed')
    data = read_json(evidence)
    require(data.get('delivery_requirement') == {
                'code': previous['code'], 'id': previous['requirement_id']}
            and data.get('authority', {}).get('authorization_ref')
            and data.get('authority', {}).get('source_quote'),
            'Linked repair evidence belongs to another delivery request')
    origin = data['original_requirement']
    original_path = inside(root, 'state/fireplay/' + origin['code'] + '/request.json')
    original = read_json(original_path)
    require(original['requirement_id'] == origin['id']
            and original.get('budget') == data.get('original_budget_id')
            and (not previous.get('budget') or previous['budget'] == original['budget']),
            'Linked repair must retain the original funded request')
    require(len(previous['videos']) == len(original['videos']) == 1
            and set(previous['targets']) == set(original['targets']) == set(data['targets']),
            'Linked repair source/language scope differs')
    current_video, original_video = previous['videos'][0], original['videos'][0]
    require(current_video['source_url'] == original_video['source_url']
            and current_video['source']['sha256'] == original_video['source']['sha256'] == data['source_sha256']
            and original_video.get('members') == data['original_runs']
            and original_video.get('chat', {}).get('threadId') == data['owner_thread_id'],
            'Linked repair production identity differs')
    outbox = read_json(inside(root, 'state/fireplay/' + previous['code'] + '/return-1.json'))
    require(outbox.get('state') == 'returned'
            and outbox.get('operations', {}).get('bind', {}).get('state') == 'verified'
            and all(operation.get('state') == 'verified' for operation in outbox['operations'].values()),
            'Settle prior external operations before linked repair')
    observed = set()
    for package in outbox['packages']:
        manifest = bundles.verify(inside(root, package['package']))
        metadata = manifest['metadata']
        require(metadata['origin_run_id'] in data['original_runs']
                and metadata['source_sha256'] == data['source_sha256']
                and metadata['target_language'] == package['locale']
                and metadata['video_sha256'] == package['sha256'],
                'Prior returned package does not belong to linked production')
        observed.add(package['locale'])
    require(observed == set(data['targets']), 'Linked repair requires the full prior delivery matrix')
    record = deepcopy(previous)
    record['budget'] = original['budget']
    record['repair_continuity'] = reference
    for key in ('members', 'pilot', 'batch', 'chat'):
        if key in original_video:
            record['videos'][0][key] = original_video[key]
    return record


def completed_repair_pending(previous, folder, root, video_indices=None, repair_locale=None, repair_locales=None,
                             repair_packages=None):
    """Detect a newly finalized repair without reopening funding or writes.

    Used only with an explicit user repair decision. Settled prior receipts stay
    intact; missing/unchanged outputs and uncertain external operations do not
    qualify as a continuation of a completed requirement.
    """
    from .common import inside, read_json
    boxes = [read_json(path) for path in folder.glob('return-*.json')
             if path.stem.removeprefix('return-').isdigit()]
    if not boxes or any(b.get('state') != 'returned'
                        or b.get('operations', {}).get('bind', {}).get('state') != 'verified'
                        or any(op.get('state') != 'verified'
                               for op in b.get('operations', {}).values()) for b in boxes):
        return False
    prior = {(p['video_index'], p['locale']): p for b in boxes for p in b['packages']}
    expected = {(v['index'], locale) for v in previous.get('videos', []) for locale in v['targets']}
    if not expected or set(prior) != expected:
        return False
    requested = expected
    if video_indices is not None:
        if (not isinstance(video_indices, list) or not video_indices
                or any(not isinstance(i, int) or isinstance(i, bool) for i in video_indices)
                or len(set(video_indices)) != len(video_indices)
                or not set(video_indices) <= {v['index'] for v in previous['videos']}):
            return False
        requested = {key for key in expected if key[0] in video_indices}
    if repair_locale is not None or repair_locales is not None:
        locales = [repair_locale] if repair_locales is None else repair_locales
        if (repair_locale is not None and repair_locales is not None
                or not isinstance(locales, list) or not locales
                or any(not isinstance(locale, str) for locale in locales)
                or len(locales) != len(set(locales))):
            return False
        requested = {key for key in requested if key[1] in locales}
        if len(requested) != len(locales):
            return False
    if repair_packages is not None:
        from . import bundles, fireplay_publication

        require(isinstance(repair_packages, list), 'Repair packages must be a list')
        verified = set()
        sources = {video['index']: video['source']['sha256'] for video in previous['videos']}
        for package in repair_packages:
            key = (package['video_index'], package['locale'])
            require(key in requested and key not in verified, 'Repair package is outside the authorized source and locale scope')
            directory = inside(root, package['package'])
            manifest = bundles.verify(directory)
            metadata = manifest['metadata']
            require(manifest['kind'] == 'delivery'
                    and metadata['target_language'] == key[1]
                    and metadata['source_sha256'] == sources[key[0]]
                    and metadata['video_sha256'] != prior[key]['sha256']
                    and file_hash(directory / 'final.mp4') == metadata['video_sha256'],
                    'Repair package needs new verified bytes for the exact source and locale')
            if metadata['status'] == 'delivered' and metadata['technical_decision'] == 'pass':
                quality_path = directory / 'payload/outputs/quality.json'
                quality = read_json(quality_path) if quality_path.is_file() else {}
                require(quality.get('decision') == 'pass' and quality.get('video_sha256') == metadata['video_sha256'],
                        'Repair package needs its recorded quality pass for the exact new video')
            else:
                fireplay_publication.eligible(previous['code'], directory, manifest, root)
            fireplay_publication.require_clear(previous['code'], sources[key[0]], metadata['video_sha256'], root)
            verified.add(key)
        return verified == requested
    changed = set()
    for video in previous['videos']:
        for member in video.get('members', []):
            run = inside(root, 'runs/' + member)
            completion, request, final = (run / 'outputs/completion.json',
                                          run / 'inputs/request.json', run / 'outputs/final.mp4')
            if not all(p.is_file() for p in (completion, request, final)):
                continue
            done, req = read_json(completion), read_json(request)
            key = (video['index'], req.get('target_language'))
            if (key in expected and done.get('decode_passed') is True
                    and done.get('state') in {'delivered', 'delivered_with_issues'}
                    and done.get('source_sha256') == video.get('source', {}).get('sha256')
                    and done.get('video_sha256') != prior[key]['sha256']
                    and done.get('video_sha256') == file_hash(final)):
                changed.add(key)
    return requested <= changed if repair_locale is not None or repair_locales is not None else changed == requested


def _unexecuted_quality_repair(old, grant, root, digest):
    """Host-attested unsent uploads can be archived, never presumed cancelled."""
    if grant.get('unexecuted_quality_repair') is not True:
        return False
    from .common import inside, read_json
    from . import bundles, quality_holds
    ref = grant.get('host_non_execution', {})
    evidence = inside(root, ref.get('path', ''))
    require(evidence.is_file() and file_hash(evidence) == ref.get('sha256'),
            'Unsent repair needs hash-bound host non-execution evidence')
    observed = read_json(evidence)
    operations = old.get('operations', {})
    require(observed.get('outbox_sha256') == digest and observed.get('reviewer')
            and observed.get('basis') and observed.get('external_call_executed') is False
            and observed.get('file_selected') is False,
            'The host must explicitly verify that no file or external call was sent')
    require(operations and set(observed.get('operation_ids', [])) == set(operations)
            and all(key.startswith('upload-') and op.get('state') == 'unknown'
                    and not any(op.get(k) for k in ('result', 'receipt_sha256', 'last_observed_receipt'))
                    for key, op in operations.items()),
            'Only unsent upload preparations without receipts/import/bind can be archived')
    for package in old.get('packages', []):
        manifest = bundles.verify(inside(root, package['package']))
        require(manifest['metadata']['video_sha256'] == package['sha256']
                and quality_holds.active(manifest['metadata']['source_sha256'], package['sha256'], root),
                'Unsent repair applies only to the exact rejected package')
    require(bool(old.get('packages')), 'Unsent repair needs rejected packages')
    return True


def _replace_untransferred_presign(path, old, value, grant, root, digest):
    from copy import deepcopy
    from . import bundles, quality_holds
    from .common import inside, read_json

    require(len(value['packages']) == 1 and old.get('state') == 'returned',
            'Presign repair needs one reviewed replacement after a partial return')
    replacement = value['packages'][0]
    locale = replacement['locale']
    matches = [(number, package) for number, package in enumerate(old['packages'], 1)
               if (package['video_index'], package['locale']) == (replacement['video_index'], locale)]
    require(len(matches) == 1, 'Presign repair must match one existing locale')
    number, previous = matches[0]
    operations = old['operations']
    key = f'upload-{number}'
    operation = operations.get(key, {})
    deferred = old.get('deferred_uploads', {}).get(locale, {})
    require(locale in old.get('pending_locales', []) and deferred.get('operation_id') == key
            and deferred.get('video_sha256') == previous['sha256']
            and operation.get('tool') == 'material_r2_presign_upload'
            and operation.get('state') == 'unknown'
            and not operation.get('result') and not operation.get('receipt_sha256')
            and not old.get('upload_attempts', {}).get(key)
            and not any(f'{phase}-{number}' in operations for phase in ('import', 'attribute', 'verify'))
            and operations.get('bind', {}).get('state') == 'verified'
            and all(op.get('state') == 'verified' for op_key, op in operations.items() if op_key != key),
            'Presign repair requires the deferred upload only and verified remaining operations')
    ref = deferred.get('authority', {}).get('evidence', {})
    evidence = inside(root, ref.get('path', ''))
    require(evidence.is_file() and file_hash(evidence) == ref.get('sha256'),
            'Presign repair needs the original hash-bound deferral observation')
    observed = read_json(evidence)
    proof_ref = grant['untransferred_presign']
    proof = inside(root, proof_ref['path'])
    require(proof.is_file() and file_hash(proof) == proof_ref.get('sha256'),
            'Presign repair needs hash-bound expiry and object lookup evidence')
    check = read_json(proof)
    resource = observed.get('prior_presign_resource_id')
    require(observed.get('rejected_sha256') == previous['sha256'] and resource
            and observed.get('transport_observation')
            == 'Presign issued. File PUT did not occur, and no material import or binding occurred.'
            and check.get('presign_denial', {}).get('Code') == 'ExpiredRequest'
            and any(row.get('resource_id') == resource and row.get('transport_exit') == 0
                    and row.get('public_head_status') == 404 for row in check.get('head_checks', [])),
            'Presign repair requires observed non-transfer, expiry and an absent object for that resource')
    manifest = bundles.verify(inside(root, previous['package']))
    require(manifest['metadata']['video_sha256'] == previous['sha256']
            and quality_holds.active(manifest['metadata']['source_sha256'], previous['sha256'], root)
            and replacement['sha256'] != previous['sha256'],
            'Presign repair requires an exact rejected package and new reviewed bytes')

    archive = path.parent / 'return-revisions' / f'{path.stem}-{digest}.json'
    if not archive.exists():
        write_json(archive, old)
    require(file_hash(archive) == digest, 'Prior return archive differs from the verified outbox')
    result = deepcopy(old)
    result['packages'][number - 1] = replacement
    result['operations'].pop(key)
    result['operations'].pop(f'reuse-{number}', None)
    result.setdefault('binding_history', []).append(result['operations'].pop('bind'))
    result.setdefault('upload_deferral_history', []).append(result['deferred_uploads'].pop(locale))
    result.setdefault('revision_history', []).append({
        'prior_outbox': str(archive.relative_to(root)), 'prior_outbox_sha256': digest,
        'authorization': grant, 'recorded_at': utc_now(),
        'boundary': 'Replaced only the rejected untransferred presign slot. Prior material IDs and bindings are preserved.'})
    result['state'] = 'ready'
    write_json(path, result)
    return result


def _replace_settled_locale(path, old, value, grant, root, digest):
    from copy import deepcopy
    from . import fireplay, fireplay_submission

    replacements = value['packages']
    require(replacements and not old.get('pending_locales') and not old.get('deferred_uploads'),
            'Settled locale repair needs replacements and a full prior return')
    authorization = grant.get('replace_material_ids')
    if authorization is None and len(replacements) == 1:
        authorization = {replacements[0]['locale']: grant.get('replace_material_id')}
    require(isinstance(authorization, dict) and set(authorization) == {item['locale'] for item in replacements},
            'Settled locale repair needs one authorized old material ID per replacement locale')
    rows = fireplay_submission._canonical_materials(old)
    base_ids = [row['material_id'] for row in rows]
    require(len(set(base_ids)) == len(old['packages']) == len(base_ids),
            'Settled locale repair needs all verified prior slots')
    selected = {}
    old_ids = {}
    for replacement in replacements:
        locale = replacement['locale']
        matches = [(slot, package) for slot, package in enumerate(old['packages'], 1)
                   if (package['video_index'], package['locale']) == (replacement['video_index'], locale)]
        require(len(matches) == 1 and matches[0][1]['sha256'] != replacement['sha256'],
                'Settled locale repair needs new reviewed bytes for an existing locale')
        slot, previous = matches[0]
        prior = [row for row in rows if row['locale'] == locale and row['sha256'] == previous['sha256']]
        old_id = authorization[locale]
        require(fireplay._uuid(old_id) and len(prior) == 1 and prior[0]['material_id'] == old_id,
                'Settled locale repair needs the exact old material for each replacement')
        selected[slot] = replacement
        old_ids[str(slot)] = old_id

    archive = path.parent / 'return-revisions' / f'{path.stem}-{digest}.json'
    if not archive.exists():
        write_json(archive, old)
    require(file_hash(archive) == digest, 'Prior return archive differs from the verified outbox')
    result = deepcopy(old)
    for slot, replacement in selected.items():
        result['packages'][slot - 1] = replacement
        for phase in ('reuse', 'upload', 'import', 'attribute', 'verify'):
            result['operations'].pop(f'{phase}-{slot}', None)
        result.get('upload_attempts', {}).pop(f'upload-{slot}', None)
    for phase, field in (('import', 'import_batches'), ('attribute', 'attribution_batches')):
        if field in result:
            replaced_operations = {f'{phase}-{slot}' for slot in selected}
            result[field] = {key: batch for key, batch in result[field].items()
                             if replaced_operations.isdisjoint(batch['operation_ids'])}
    result.setdefault('binding_history', []).append(result['operations'].pop('bind'))
    result.setdefault('revision_history', []).append({
        'prior_outbox': str(archive.relative_to(root)), 'prior_outbox_sha256': digest,
        'authorization': grant, 'recorded_at': utc_now(),
        'boundary': 'Replace only authorized verified associations and retain prior library materials.'})
    repair = {'base_material_ids': base_ids, 'old_material_ids': old_ids}
    if len(selected) == 1:
        slot = next(iter(selected))
        repair.update(slot=slot, old_material_id=old_ids[str(slot)])
    result.update(state='ready', pending_locales=[item['locale'] for item in replacements],
                  settled_locale_repair=repair)
    write_json(path, result)
    return result


def return_revision(path, old, value, grant, root):
    """Archive a settled return before an explicitly requested, reviewed repair.

    This changes the active delivery record only. Previously bound platform
    materials and all of their receipts remain in the immutable archive.
    """
    from . import fireplay

    require(grant.get('authority') == 'user' and grant.get('authorization_ref')
            and grant.get('source_quote') and grant.get('reason'),
            'Return revision needs the actual user repair instruction')
    replacement_grant = grant.get('replace_material_id') or grant.get('replace_material_ids')
    if replacement_grant and old.get('settled_locale_repair') and old.get('revision_history'):
        repair = old['settled_locale_repair']
        slots = [int(slot) for slot in repair['old_material_ids']] if 'old_material_ids' in repair else [repair['slot']]
        if (old['revision_history'][-1]['authorization'] == grant
                and value['packages'] == [old['packages'][slot - 1] for slot in slots]):
            return old
    digest = file_hash(path)
    require(grant.get('previous_outbox_sha256') == digest,
            'Return revision must bind the exact previous outbox')
    if grant.get('untransferred_presign'):
        return _replace_untransferred_presign(path, old, value, grant, root, digest)
    operations = old.get('operations', {})
    settled = (old.get('state') == 'returned' and operations.get('bind', {}).get('state') == 'verified')
    # A defect found after import must not force binding the rejected video just
    # to replace it. Reconcile every imported object first; never erase an
    # uncertain write or a dispatched binding with this pre-binding branch.
    unbound = (grant.get('unbound_reviewed_repair') is True and 'bind' not in operations
               and bool(old.get('packages'))
               and all(fireplay._package_verified(old, number, include_attribution=False)
                       for number, _ in enumerate(old['packages'], 1)))
    unsent = _unexecuted_quality_repair(old, grant, root, digest)
    require((settled or unbound or unsent)
            and (unsent or all(op.get('state') == 'verified' for op in operations.values())),
            'Settle all prior return operations before a repair revision')
    if replacement_grant:
        require(settled, 'Settled locale repair requires verified binding')
        return _replace_settled_locale(path, old, value, grant, root, digest)
    previous = {(p['video_index'], p['locale']): p for p in old['packages']}
    current = {(p['video_index'], p['locale']): p for p in value['packages']}
    require(previous.keys() <= current.keys(), 'Repair revision must retain every previously submitted locale')
    require(all(current[k]['sha256'] != p['sha256'] for k, p in previous.items()),
            'Repair revision requires new reviewed video bytes for every replaced locale')
    archive = path.parent / 'return-revisions' / f'{path.stem}-{digest}.json'
    if not archive.exists():
        write_json(archive, old)
    require(file_hash(archive) == digest, 'Prior return archive differs from the verified outbox')
    value['revision_history'] = [*old.get('revision_history', []), {
        'prior_outbox': str(archive.relative_to(root)), 'prior_outbox_sha256': digest,
        'authorization': grant, 'recorded_at': utc_now(),
        'boundary': 'New active repaired deliveries only; prior platform bindings are preserved, not deleted.'}]
    write_json(path, value)
    return value


def quantity_correction(previous, snap, decision, targets):
    if not decision.get('review_quantity_only') or previous.get('content_version') == snap['content_version']:
        return False
    before = previous.get('snapshot', {}).get('brief', {})
    after = snap['brief']
    keys = ('id', 'code', 'deptId', 'title', 'description', 'refText', 'assetType', 'locales', 'channels')
    require(previous.get('budget') and any(v.get('members') for v in previous.get('videos', []))
            and previous.get('decision', {}).get('quantity_mode') == 'one_per_locale'
            and decision.get('quantity_mode') == 'one_per_locale'
            and decision.get('reviewed_content_version') == previous.get('content_version')
            and decision.get('revision_reason') and previous.get('targets') == targets
            and all(before.get(k) == after.get(k) for k in keys)
            and before.get('quantity') != after.get('quantity')
            and (after.get('quantity') == 1
                 or after.get('quantity') == sum(len(v['targets']) for v in previous.get('videos', []))
                 or after.get('quantity') == len(previous.get('videos', []))
                 or (len(previous.get('videos', [])) > 1
                     and after.get('quantity') == len(targets))),
            'Quantity-only review needs unchanged funded source/language scope and the exact old version')
    return True


def reference_scope_correction(previous, snap, sources, decision, targets, folder, root):
    """Reconcile an official reference-only URL correction after delivery.

    The platform's audited content edit may remove a URL that was parsed as a
    second source. This preserves the delivered source/run/budget records,
    archives the old request, and drops only unproduced reference entries.
    """
    from copy import deepcopy
    from .common import inside, object_hash, read_json

    require(decision.get('review_reference_scope_correction') is True
            and decision.get('reviewed_content_version') == previous.get('content_version')
            and decision.get('revision_reason'),
            'Reference scope correction needs the exact old content version and reason')
    require(previous.get('budget') and len(previous.get('videos', [])) >= 2
            and len(sources) == 1 and any(v.get('members') for v in previous['videos']),
            'Reference scope correction needs a funded multi-source request with production')
    require(all(not v.get('members') and not v.get('run') and not v.get('batch')
                for v in previous['videos'][1:]),
            'Reference scope correction cannot remove a produced source')
    require(previous['videos'][0].get('source_url') == sources[0].get('source_url')
            and previous['videos'][0].get('youtube_video_id') == sources[0].get('youtube_video_id')
            and previous['videos'][0].get('targets') == targets
            and targets == previous.get('targets'),
            'Reference scope correction must retain source 1 and all target languages')
    removed_urls = [v['source_url'] for v in previous['videos'][1:]]
    require(decision.get('removed_reference_urls') == removed_urls,
            'Reference scope correction must name every removed reference URL')
    receipt_path = inside(root, decision.get('revision_receipt', 'missing'))
    require(receipt_path.is_file(), 'Reference scope correction needs the platform edit receipt')
    require(file_hash(receipt_path) == decision.get('revision_receipt_sha256'),
            'Reference scope correction receipt changed')
    receipt = read_json(receipt_path)
    applied = receipt.get('write_result', {}).get('items', [{}])[0]
    readback = receipt.get('readback', {})
    require(receipt.get('tool') == 'requirement_edit_fields'
            and receipt.get('requirement_id') == previous.get('requirement_id')
            and applied.get('outcome') == 'applied'
            and applied.get('success') is True
            and readback.get('ref_text') == snap['brief'].get('refText')
            and readback.get('removed_reference_urls') == removed_urls,
            'Platform receipt does not prove the exact reference-only edit')
    archive = folder / 'revisions' / (object_hash(previous) + '.json')
    if archive.exists():
        require(read_json(archive) == previous, 'Existing scope revision archive changed')
    else:
        write_json(archive, previous)
    result = deepcopy(previous)
    retained = deepcopy(previous['videos'][0])
    retained['index'] = 1
    retained['title'] = sources[0].get('title') or retained.get('title')
    retained['targets'] = list(targets)
    result['videos'] = [retained]
    result['revision_history'] = [*previous.get('revision_history', []), {
        'content_version': previous['content_version'],
        'new_content_version': snap['content_version'],
        'path': archive.relative_to(root).as_posix(),
        'scope': 'reference_only_source_exclusion',
        'reason': decision['revision_reason'],
        'removed_reference_urls': removed_urls,
        'reviewed_at': utc_now(),
        'authority': {
            'receipt': decision['revision_receipt'],
            'sha256': decision['revision_receipt_sha256']},
        'budget_preserved': previous['budget'],
        'delivery_preserved': True}]
    result['content_version'] = snap['content_version']
    result['source_scope_content_version'] = snap['content_version']
    return result


def reconcile_quantity_return(record, outbox, path, root):
    from .common import inside, object_hash, read_json

    if outbox.get('content_version') == record['content_version']:
        return outbox
    revisions = [entry for entry in record.get('revision_history', [])
                 if entry.get('scope') == 'quantity_only'
                 and entry.get('content_version') == outbox.get('content_version')]
    require(len(revisions) == 1, 'Return version needs an exact quantity-only revision')
    previous = read_json(inside(root, revisions[0]['path']))
    decision = dict(record['decision'], reviewed_content_version=previous['content_version'])
    require(quantity_correction(previous, record['snapshot'], decision, record['targets'])
            and previous['videos'] == record['videos']
            and previous.get('budget') == record.get('budget')
            and outbox.get('requirement_id') == record['requirement_id']
            and outbox.get('state') == 'returned'
            and outbox.get('operations', {}).get('bind', {}).get('state') == 'verified'
            and all(operation.get('state') == 'verified' for operation in outbox['operations'].values()),
            'Only settled unchanged submissions can follow a quantity-only revision')
    archive = path.parent / 'revisions' / ('return-quantity-' + object_hash(outbox) + '.json')
    write_json(archive, outbox)
    outbox.setdefault('content_revision_history', []).append({
        'content_version': outbox['content_version'], 'scope': 'quantity_only',
        'path': archive.relative_to(root).as_posix(), 'reason': revisions[0]['reason'],
        'reviewed_at': utc_now()})
    outbox['content_version'] = record['content_version']
    write_json(path, outbox)
    return outbox


def append_reviewed_sources(previous, snap, sources, decision, targets, folder, root):
    """Append explicitly approved sources to an active, unsubmitted funded request.

    Existing source scopes, worker identities, chat, runs and all budget bytes stay
    intact. This function makes no model call, publication or budget mutation.
    """
    import copy
    import re
    from pathlib import Path
    from .common import inside, object_hash, read_json

    require(decision.get('review_source_addition') is True
            and decision.get('source_addition_authority') == 'user'
            and decision.get('reviewed_content_version') == previous.get('content_version')
            and decision.get('revision_reason'),
            'Source addition needs the exact previous version and explicit human review')
    require(snap['row'].get('id') == previous.get('requirement_id')
            and snap['row'].get('canBindMaterials') is True
            and snap['row'].get('status') in ('not_started', 'in_progress'),
            'Source addition requires the same writable requirement in not_started or in_progress')
    require(previous.get('budget') and previous.get('chat', {}).get('state') == 'ready',
            'Preserve the existing funded owner chat')
    require(not list(folder.glob('return-*.json')),
            'Settle and explicitly review existing return batches before adding sources')
    old_sources = previous.get('videos') or []
    require(old_sources and len(sources) > len(old_sources)
            and targets == previous.get('targets'),
            'This review only appends sources with unchanged target languages')
    require(all((a['source_url'], a.get('youtube_video_id'), a['index'], a.get('targets'))
                == (b['source_url'], b.get('youtube_video_id'), b['index'], b.get('targets'))
                for a, b in zip(old_sources, sources)),
            'Existing source order, identity, index and languages must stay unchanged')
    added = sources[len(old_sources):]
    added_urls = [v['source_url'] for v in added]
    require(len(set(v['source_url'] for v in sources)) == len(sources)
            and decision.get('approved_source_urls') == added_urls
            and all(v.get('targets') == targets for v in added),
            'Human approval must cover exactly the distinct appended source URLs')

    authority = read_json(inside(root, decision['authorization_ref']))
    require(authority.get('authority') == 'user'
            and authority.get('source_quote') == decision.get('source_quote')
            and authority.get('requirement_id') == previous['requirement_id']
            and authority.get('approved_source_urls') == added_urls
            and authority.get('budget_id') == previous['budget'],
            'Bind the actual human source-addition receipt to this requirement and original budget')
    budget_path = inside(root, 'state/budgets/' + previous['budget'] + '.json')
    budget = read_json(budget_path)
    require(budget.get('state') == 'open'
            and decision.get('keep_credit_limit') == budget.get('credit_limit')
            and authority.get('credit_limit') == budget.get('credit_limit'),
            'Source addition must retain the original open shared credit limit')

    def clean_text(value, urls):
        text = str(value or '').replace('\\n', '\n')
        for url in sorted(urls, key=len, reverse=True):
            text = text.replace(url, '')
        return re.sub(r'\s+', ' ', text).strip()

    old_brief, new_brief = previous['snapshot']['brief'], snap['brief']
    urls = [v['source_url'] for v in sources]
    for key in ('title', 'description', 'refText'):
        require(clean_text(old_brief.get(key), urls) == clean_text(new_brief.get(key), urls),
                'This review cannot change non-source brief content: ' + key)
    for key in ('landingUrl', 'assetType', 'aiMode', 'bizLine', 'category',
                'locales', 'channels', 'priority', 'tags', 'requesterIds', 'dueDate'):
        require(old_brief.get(key) == new_brief.get(key),
                'This review cannot change other requirement fields: ' + key)
    require(old_brief.get('quantity') == new_brief.get('quantity')
            or (old_brief.get('quantity') == sum(len(video['targets']) for video in old_sources)
                and new_brief.get('quantity') == sum(len(video['targets']) for video in sources)),
            'Source addition quantity must preserve the count or match the exact appended locale matrix')
    require(set(previous['snapshot']['row'].get('assigneeIds') or [])
            == set(snap['row'].get('assigneeIds') or []),
            'Review an assignee change separately from source addition')

    # Archive first; the caller holds request.json's lock and writes the new
    # current snapshot atomically after this return. Budget and worker registries
    # are never rewritten here.
    archive = folder / 'revisions' / (object_hash(previous) + '.json')
    write_json(archive, previous)
    result = copy.deepcopy(previous)
    for video in result['videos']:
        video.setdefault('source_scope_content_version', previous['content_version'])
    for video in added:
        result['videos'].append({**copy.deepcopy(video),
                                 'source_scope_content_version': snap['content_version']})
    result.setdefault('revision_history', []).append({
        'scope': 'append_only_sources_before_return',
        'content_version': previous['content_version'],
        'path': archive.relative_to(root).as_posix(),
        'reason': decision['revision_reason'], 'reviewed_at': utc_now(),
        'authority': {'path': decision['authorization_ref'],
                      'sha256': file_hash(inside(root, decision['authorization_ref']))},
        'added_source_urls': added_urls, 'budget_id': previous['budget'],
        'credit_limit_unchanged': budget['credit_limit']})
    result['content_version'] = snap['content_version']
    return result


def reviewed_download_metadata(root, video, metadata, local, reference):
    """Verify an attributed, byte-bound review of contradictory library metadata.

    Retain the raw lookup/detail claims. A verified resource URL, current source
    identity, downloaded bytes and actual visual evidence are all required;
    merely ignoring dimensions or supplying another local file is insufficient.
    """
    from .common import inside, object_hash, read_json
    report_path = inside(root, reference['path'])
    require(file_hash(report_path) == reference.get('sha256'), 'Source metadata review changed')
    report = read_json(report_path)
    resolved = video.get('resolved', {})
    detail = video.get('source_detail', {}).get('material', {})
    resources = [r for r in detail.get('resources', [])
                 if r.get('id') == resolved.get('source_resource_id')
                 and r.get('backupUrl') == resolved.get('video_r2_url')
                 and r.get('youtubeVideoId') == video.get('youtube_video_id')]
    require(detail.get('id') == resolved.get('material_id') and len(resources) == 1,
            'Metadata review needs the exact current library resource and YouTube identity')
    resource = resources[0]
    require(resource.get('fileSize') in (0, None, local.stat().st_size),
            'A contradictory nonzero resource byte size needs separate source reconciliation')
    require(report.get('reviewer') and report.get('reason')
            and report.get('decision') == 'use_verified_recorded_resource_bytes'
            and report.get('youtube_video_id') == video['youtube_video_id']
            and report.get('resource_id') == resource['id']
            and report.get('resource_url') == resource['backupUrl']
            and report.get('lookup_sha256') == object_hash(resolved)
            and report.get('material_detail_sha256') == object_hash(video['source_detail']),
            'Source metadata review must bind the actual raw lookup and material detail')
    require(report.get('source_sha256') == file_hash(local)
            and report.get('bytes') == local.stat().st_size
            and report.get('actual_dimensions') == [metadata['width'], metadata['height']]
            and report.get('reported_dimensions') == [resolved['width'], resolved['height']]
            and abs(report.get('actual_duration', -1) - metadata['duration']) < .001,
            'Source metadata review belongs to different downloaded bytes or dimensions')
    actual_ratio = metadata['width'] / metadata['height']
    reported_ratio = resolved['width'] / resolved['height']
    require(abs(actual_ratio - reported_ratio) < .002
            and abs(metadata['duration'] - resolved.get('duration', metadata['duration'])) < 1,
            'Source geometry or duration differs beyond a metadata resolution conflict')
    evidence = report.get('evidence')
    require(isinstance(evidence, list) and len(evidence) >= 2
            and {x.get('role') for x in evidence} >= {'actual_native_frame', 'platform_thumbnail'},
            'Inspect the actual source and platform thumbnail before reconciling metadata')
    for item in evidence:
        path = inside(root, item['path'])
        require(path.suffix.lower() in ('.png', '.jpg', '.jpeg')
                and path.is_file() and file_hash(path) == item.get('sha256'),
                'Source identity image evidence changed')
    return {'reason': report['reason'], 'method': 'attributed_exact_resource_byte_review',
            'review': reference, 'resource_id': resource['id'], 'bytes': local.stat().st_size,
            'reported_dimensions': report['reported_dimensions'],
            'actual_dimensions': report['actual_dimensions'],
            'original_resolution_claim': resource.get('extraInfo', {}).get('youtube', {}).get('resolution'),
            'material_detail_sha256': object_hash(video['source_detail']), 'reviewed_at': utc_now()}
