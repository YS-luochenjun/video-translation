"""Reusable local production steps. AI decisions and observed reviews stay explicit."""
from pathlib import Path

from .common import (ROOT, WorkflowError, file_hash, guarded, inside,
                     object_hash, read_json, require, write_json)
from . import batches, workflow


def _fingerprint(run, plan):
    # Conservative invalidation: final copy, source/voice assets, layout inputs,
    # model results, encoder version and renderer code must still match.
    from . import media
    from .library import _bound_assets, _asset_closure
    source = workflow.source_path(run)
    require(file_hash(source) == plan['source_sha256'], 'Production source changed')
    inventory = read_json(run / 'analysis/inventory.json')
    roots = [(source, plan['source_sha256'])]
    workspace_files = {}
    for value in (plan, inventory):
        for path, digest in _bound_assets(value):
            if path.startswith(('knowledge/','assets/','config/')):
                if path.startswith('knowledge/'):
                    from .knowledge_records import resolve
                    # Reviewed candidates keep their logical identity after
                    # archival. Verify the original bytes through that mapping.
                    asset = resolve(run.parent.parent, path)
                else:
                    asset = inside(run.parent.parent,path)
                require(asset.is_file() and file_hash(asset) == digest, 'Bound workspace dependency changed')
                workspace_files['workspace/'+path] = digest
            else:
                roots.append((inside(run,path),digest))
    dependencies = _asset_closure(run, roots)
    files = {**workspace_files, **{name: file_hash(path) for name, path in dependencies.items()}}
    jobs = []
    model_segments = {s['id'] for s in plan.get('segments', [])
                      if s.get('route') not in ('local_overlay', 'reference_composite', 'prepared_video')}
    reused_jobs = {s['reused_model_job'] for s in plan.get('segments', []) if s.get('reused_model_job')}
    for path in sorted((run / 'jobs').glob('*.json')):
        job = read_json(path)
        for asset in job.get('results', []) + ([{'path': job['result'], 'sha256': job['result_sha256']}] if job.get('result') else []):
            require(file_hash(inside(run, asset['path'])) == asset['sha256'], 'Model result changed')
        # Audio perception and billing receipts do not change rendered media.
        # Bound TTS/mix assets are already in the verified dependency closure.
        if job.get('id') in reused_jobs or (job.get('plan_id') == plan.get('id')
                                             and job.get('segment') in model_segments):
            jobs.append({key: job.get(key) for key in ('id', 'plan_id', 'segment', 'state', 'task_id',
                          'packet_sha256', 'result', 'result_sha256', 'results')})
    from .render_cache import implementation_signature
    code = implementation_signature()
    from .typography import selected, environment_identity
    if any(selected(i) for i in inventory.get('text_instances', [])):
        code['typography_environment'] = environment_identity(run.parent.parent)
    from .font_environment import fingerprint as font_fingerprint
    fonts = font_fingerprint(run.parent.parent)
    return object_hash({'plan': plan, 'inputs': files, 'jobs': jobs, 'code': code, 'fonts': fonts,
                        'encoder': media.command(['ffmpeg', '-version']).stdout})


@guarded
def advance(run, deliver=False, force_render=False):
    from .cli import capture
    if deliver and (run / 'review/finalization.json').exists():
        from .finalization import finish
        result = finish(run)
        return {'run': run.name, 'state': result['state'], 'delivery': result}
    if (run / 'plan.json').exists() and read_json(run / 'plan.json').get('mode') == 'fast':
        from . import fast_delivery
        result = fast_delivery.quality(run)
        return {'run': run.name, 'quality': result,
                'state': 'delivered' if deliver and result['decision'] == 'pass' else
                         'reviewed' if result['decision'] == 'pass' else 'needs_review',
                **({'delivery': fast_delivery.deliver(run)} if deliver and result['decision'] == 'pass' else {})}
    if not (run / 'analysis/inventory.json').exists():
        workflow.analyze(run)
        return {'run': run.name, 'state': 'needs_inventory', 'next': 'Inspect source evidence and complete inventory'}
    # Preserve an explicitly chosen experiment/route. A stale plan requires the
    # operator to re-plan; silently rebuilding could select a different algorithm.
    if not (run / 'plan.json').exists():
        workflow.build_plan(run)
    plan = workflow.current_plan(run)
    batches.gate(run, plan)
    for segment in plan['segments']:
        if segment.get('prepared_video'):
            from .prepared import verify_for_production
            verify_for_production(run, segment['prepared_video'], plan['source_sha256'])
    fingerprint = _fingerprint(run, plan)
    cache = run / 'outputs/production-checkpoint.json'
    saved = read_json(cache) if cache.exists() else {}
    candidate_path = run / 'outputs/candidate.json'
    candidate = read_json(candidate_path) if candidate_path.exists() else {}
    reusable = (not force_render and saved.get('fingerprint') == fingerprint
                and not candidate.get('typography_fallbacks')
                and candidate.get('plan_id') == plan['id'] and candidate.get('sha256') == saved.get('video_sha256')
                and inside(run, candidate.get('path', 'missing')).is_file()
                and file_hash(inside(run, candidate['path'])) == candidate['sha256'])
    from .quality_holds import require_clear
    if reusable:
        require_clear(plan['source_sha256'], candidate['sha256'], run.parent.parent)
    else:
        if force_render:
            workflow.render(run, force_segments=True)
        else:
            workflow.render(run)
        candidate = read_json(candidate_path)
        write_json(cache, {'fingerprint': fingerprint, 'video_sha256': candidate['sha256']})
    from .visual_audit import generate
    visual_evidence = generate(run)
    capture(run)  # Include new actual caption observations, never copy a prior pass.
    quality = workflow.quality(run)
    result = {'run': run.name, 'render_reused': reusable, 'quality': quality, 'visual_evidence': visual_evidence,
              'state': 'reviewed' if quality['decision'] == 'pass' else 'needs_review'}
    if deliver and quality['decision'] == 'pass':
        result['delivery'] = workflow.deliver(run)
        result['state'] = 'delivered'
    return result


def advance_batch(batch_id, deliver=False, root=ROOT):
    record = read_json(batches._path(batch_id, root))
    results = []
    finished = {'delivered', 'delivered_with_issues'} if deliver else {'reviewed', 'delivered', 'delivered_with_issues'}
    for name in record['members']:
        run = Path(root) / 'runs' / name
        try:
            # Fast and finalized branches return before advance's strict gate.
            # Every expansion still needs the current, explicitly released pilot.
            batches.gate(run)
            # Serial by default: no concurrent encoders competing for disk/memory.
            result = advance(run, deliver=deliver)
        except (WorkflowError, OSError, KeyError, ValueError) as exc:
            result = {'run': name, 'state': 'blocked', 'reason': str(exc)}
        results.append(result)
        if name == record['pilot'] and not record.get('pilot_release'):
            if result['state'] in finished:
                refreshed = read_json(batches._path(batch_id, root))
                pilot_request = Path(root) / 'runs' / name / 'inputs/request.json'
                if (not refreshed.get('pilot_release') and pilot_request.exists()
                        and read_json(pilot_request).get('delivery_mode') == 'fast'):
                    batches._auto_release_fast_pilot(refreshed, root)
                    refreshed = read_json(batches._path(batch_id, root))
                if refreshed.get('pilot_release'):
                    record = refreshed
                else:
                    break
            else:
                break  # A fast pilot must be complete before other locales start.
        # An isolated locale failure must not starve the remaining independent
        # languages. Provider/budget/pilot gates still run for every member.
    done = {row['run'] for row in results if row['state'] in finished}
    pending = [name for name in record['members'] if name not in done]
    issues = any(row['state'] == 'delivered_with_issues' for row in results)
    return {'batch': batch_id, 'results': results, 'pending_runs': pending,
            'state': 'needs_attention' if pending else 'completed_with_issues' if issues else 'completed',
            'quality_pass_claimed': not pending and not issues,
            'external_submission_claimed': False,
            'next': ('Complete pending members; release the current pilot explicitly before expansion' if pending else
                     'All local outputs completed; retain disclosed issues and verify every external submission')}


@guarded
def tts_packet(run, voice, estimate, speech_ids=None, fallback_voices=None):
    import re
    from . import budgets, model_tasks
    from .model_routing import policy
    from .tts_recovery import fallback_voice_coverage, validate_fallback_voices
    inventory = read_json(run / 'analysis/inventory.json')
    lines = inventory.get('speech_segments', [])
    ids = speech_ids or [line['id'] for line in lines]
    selected = {line['id']: line for line in lines}
    require(ids and all(key in selected for key in ids), 'Select existing final speech segments')
    locale = read_json(run / 'inputs/request.json')['target_language']
    model = budgets.tts_request_model(run)
    if model in (model_tasks.ELEVENLABS_V3, model_tasks.ELEVENLABS_V2):
        require(re.fullmatch(r'[A-Za-z0-9]{20}', voice), 'Use a verified ElevenLabs voice ID with --voice')
        require(fallback_voices is None, 'The request uses a fixed TTS model. Use --voice for the primary voice.')
        route = next(route for route in policy(run.parent.parent)['tts_recovery']['fallbacks']
                     if route['model'] == model)
        language = model_tasks.tts_language_code(locale)
        require(language in route['language_codes'].split(), 'The request TTS model does not support the target language')
        texts = [selected[key]['target_text'] for key in ids]
        if model == model_tasks.ELEVENLABS_V3:
            inputs = {'language_code': language, 'dialogue': [{'text': text, 'voice': voice} for text in texts]}
        else:
            texts = [' '.join(texts)]
            inputs = {'language_code': language, 'text': texts[0], 'voice': voice}
        data = {'source_sha256': file_hash(workflow.source_path(run)),
                'purpose': 'Narration from finalized speech copy',
                'estimated_credits': max(estimate, model_tasks.elevenlabs_estimate(route, texts)),
                'speech_ids': ids, 'payload': {'model': model, 'input': inputs}}
        relative = 'inputs/tts-' + object_hash(data)[:16] + '.json'
        write_json(run / relative, data)
        model_tasks.packet(run, relative)
        return {'packet': relative, 'model': model, 'estimated_credits': data['estimated_credits'],
                'paid_submission': False,
                'next': 'Review the exact copy and verified voice before submitting the request-fixed model'}
    direction = (f'Read only the exact supplied dialogue in {locale}, in the given order. '
                 'Preserve names, numbers and claims. Do not translate, paraphrase, omit, repeat, '
                 'or speak instructions or speaker labels. Use clear natural advertising speech '
                 'and finish every word. Voice only: no music, sound effects or extra speech.')
    turn = {'speaker_id': 'Speaker 1', 'text': '\n\n'.join(selected[key]['target_text'] for key in ids)}
    inputs = {'speakers': [{'speaker_id': 'Speaker 1', 'voice_name': voice}], 'dialogue_turns': [turn]}
    if model in model_tasks.GEMINI_38_TTS_MODELS:
        turn['style'] = direction
    else:
        inputs['scene'] = direction
    data = {'source_sha256': file_hash(workflow.source_path(run)),
            'purpose': 'Narration from finalized speech copy; alignment and actual listening/review remain required',
            'estimated_credits': estimate, 'speech_ids': ids,
            'payload': {'model': model, 'input': inputs}}
    if fallback_voices is not None:
        validate_fallback_voices(run, model, ids, fallback_voices)
        data['fallback_voices'] = fallback_voices
    relative = 'inputs/tts-' + object_hash(data)[:16] + '.json'
    write_json(run / relative, data)
    model_tasks.packet(run, relative)
    result = {'packet': relative, 'paid_submission': False,
              'next': 'Inspect model-task packet; submit only if the selected voice/style and budget fit the task'}
    if model in model_tasks.GEMINI_TTS_MODELS:
        coverage = fallback_voice_coverage(run, locale, ids, fallback_voices)
        result['backup_voice_coverage'] = coverage
        if any(route['missing_speech_ids'] for route in coverage):
            result['backup_voice_advisory'] = (
                'Before primary dispatch, fill missing verified voice IDs with --fallback-voices when available; '
                'otherwise retain the manual recovery path. This check does not submit or block the primary task.')
    return result
