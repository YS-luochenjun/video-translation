"""Journaled, source-bound KIE audio tasks and small diagnostic video probes."""
from __future__ import annotations

import copy
import re
from pathlib import Path
from urllib.parse import unquote, urlparse

from . import audio, media
from .common import file_hash, guarded, inside, lock, object_hash, read_json, require, require_number, utc_now, write_json
from .kie import ApiError, KieClient, download
from .retry_activity import observed_job

VIDEO_MODELS = ('wan/3-0-video', 'wan/2-7-videoedit', 'bytedance/seedance-2-fast', 'wan/2-6-flash-video-to-video', 'bytedance/seedance-2-mini')
GEMINI_FLASH_TTS = 'google/gemini-3-8-flash-tts'
GEMINI_38_TTS_MODELS = (GEMINI_FLASH_TTS, 'google/gemini-3-8-flash-lite-tts')
GEMINI_TTS_MODELS = ('google/gemini-2-5-pro-tts', 'google/gemini-3-1-flash-tts', *GEMINI_38_TTS_MODELS)
ELEVENLABS_V3 = 'elevenlabs/text-to-dialogue-v3'
ELEVENLABS_V2 = 'elevenlabs/text-to-speech-multilingual-v2'
ELEVENLABS_TURBO = 'elevenlabs/text-to-speech-turbo-2-5'
TTS_MODELS = (*GEMINI_TTS_MODELS, ELEVENLABS_V3, ELEVENLABS_V2, ELEVENLABS_TURBO)


def tts_language_code(locale):
    return locale.replace('_', '-').split('-', 1)[0].lower()


def tts_input_text(model, inputs):
    if model in GEMINI_TTS_MODELS:
        return ''.join(turn['text'] for turn in inputs['dialogue_turns'])
    if model == ELEVENLABS_V3:
        return ''.join(turn['text'] for turn in inputs['dialogue'])
    return inputs['text']


def elevenlabs_estimate(route, texts):
    characters = sum(len(text.encode('utf-16-le')) // 2 for text in texts)
    return max(.01, route.get('minimum_reservation', 0), characters * (route['credits_per_1000'] / 1000))


def _reference_image(path):
    from PIL import Image
    try:
        with Image.open(path) as image:
            require(image.format in ('PNG', 'JPEG', 'WEBP') and not getattr(image, 'is_animated', False),
                    'Video task reference must be a static PNG, JPEG or WebP image')
            require(image.width > 0 and image.height > 0, 'Reference image dimensions must be positive')
            image.verify()
        with Image.open(path) as image:
            image.load()
    except (OSError, ValueError, SyntaxError):
        require(False, 'Video task reference image cannot be decoded')


def packet(run, relative):
    from .workflow import source_path
    data = read_json(inside(run, relative))
    require(data.get('source_sha256') == file_hash(source_path(run)), 'Audio task source binding mismatch')
    require(bool(data.get('purpose')), 'Audio task needs an explicit purpose')
    require_number(data.get('estimated_credits'), 'Audio task estimate', minimum=0.01, maximum=10000)
    payload = data.get('payload', {})
    inputs = payload.get('input', {})
    model = payload.get('model')
    video_model = model in VIDEO_MODELS
    require(video_model or model in (*TTS_MODELS, 'ai-music-api/separate-vocals'), 'Unsupported model task')
    require(set(payload) == {'model', 'input'}, 'Unexpected audio task payload fields')
    if video_model:
        from .repair_scope import validate_packed
        validate_packed(run, data)
        require(isinstance(inputs.get('prompt'), str) and 0 < len(inputs['prompt']) <= 5000, 'Video probe needs a bounded prompt')
        require('video' in data.get('assets', {}) and data.get('source_interval') and len(data['source_interval']) == 2, 'Video probe needs a source interval and clip')
        start, end = data['source_interval']
        require(0 <= start < end and end - start <= (15 if model == 'wan/3-0-video' else 10), 'Diagnostic video probe interval exceeds model input limit')
        if model == 'wan/3-0-video':
            from .wan3 import validate
            validate(data)
        elif model == 'wan/2-6-flash-video-to-video':
            duration=inputs.get('duration')
            require(duration in ('5','10') and abs(end-start-int(duration))<=.15,'Wan Flash probe needs its actual 5/10s interval')
            require(inputs.get('video_urls')==['ASSET:video'] and inputs.get('audio') is False
                    and inputs.get('resolution')=='720p' and inputs.get('multi_shots') is False,'Low-cost Wan Flash probe requires one source video, silent 720p and no new shots')
            require(len(inputs['prompt'])<=1500 and data['estimated_credits']>=int(duration)*4,'Wan Flash prompt/price reservation invalid')
        elif model == 'wan/2-7-videoedit':
            require(inputs.get('video_url') == 'ASSET:video' and inputs.get('audio_setting') == 'origin' and inputs.get('prompt_extend') is False, 'Visual diagnostic probe must keep source audio and exact prompt')
            if inputs.get('reference_image') == 'ASSET:image':
                require('image' in data.get('assets', {}), 'Reference image needs a bound image asset')
        else:
            require(inputs.get('reference_video_urls') == ['ASSET:video'] and inputs.get('generate_audio') is False, 'Seedance visual probe requires an explicit source video and no generated audio')
    elif model == 'ai-music-api/separate-vocals':
        require(set(inputs) <= {'audio_url', 'type', 'stem_name'} and inputs.get('audio_url') == 'ASSET:audio', 'Separation requires a bound uploaded audio file')
        require(inputs.get('type') in ('separate_vocal', 'split_stem', 'split_stem_advanced'), 'Unknown separation type')
        require(inputs.get('type') != 'split_stem_advanced' or bool(inputs.get('stem_name')), 'Advanced separation needs a stem')
    elif model in (ELEVENLABS_TURBO, ELEVENLABS_V2):
        route_name = 'ElevenLabs Multilingual v2' if model == ELEVENLABS_V2 else 'ElevenLabs Turbo'
        require(set(inputs) <= {'text', 'voice', 'stability', 'similarity_boost', 'style', 'speed',
                                'language_code'} | ({'timestamps', 'previous_text', 'next_text'}
                                                     if model == ELEVENLABS_TURBO else set()),
                'Unsupported ' + route_name + ' input field')
        require(isinstance(inputs.get('text'), str) and bool(inputs['text'].strip())
                and len(inputs['text']) <= 5000 and bool(inputs.get('voice')),
                route_name + ' needs bounded exact text and an explicit voice')
        request = read_json(run / 'inputs/request.json')
        require(inputs.get('language_code') in (tts_language_code(request['target_language']), request['target_language']),
                route_name + ' language must match the target request')
        for key in ('stability', 'similarity_boost', 'style'):
            if key in inputs:
                require_number(inputs[key], 'ElevenLabs ' + key, minimum=0, maximum=1)
        if 'speed' in inputs:
            require_number(inputs['speed'], 'ElevenLabs speed', minimum=.7, maximum=1.2)
        if 'timestamps' in inputs:
            require(isinstance(inputs['timestamps'], bool), 'ElevenLabs timestamps must be boolean')
    elif model == ELEVENLABS_V3:
        require(set(inputs) <= {'dialogue', 'stability', 'language_code'}, 'Unsupported ElevenLabs V3 input field')
        dialogue = inputs.get('dialogue')
        require(isinstance(dialogue, list) and bool(dialogue) and all(
            isinstance(turn, dict) and set(turn) == {'text', 'voice'}
            and isinstance(turn['text'], str) and turn['text'].strip()
            and isinstance(turn['voice'], str) and turn['voice'].strip() for turn in dialogue),
            'ElevenLabs V3 needs exact dialogue text and explicit voices')
        characters = sum(len(turn['text'].encode('utf-16-le')) // 2 for turn in dialogue)
        require(characters <= 5000, 'ElevenLabs V3 dialogue exceeds 5000 characters')
        if 'stability' in inputs:
            require_number(inputs['stability'], 'ElevenLabs stability', minimum=0, maximum=1)
    elif model in GEMINI_TTS_MODELS:
        modern = model in GEMINI_38_TTS_MODELS
        allowed = ({'speakers', 'dialogue_turns', 'temperature', 'filler_words'} if modern
                   else {'speakers', 'dialogue_turns', 'scene', 'temperature', 'sample_context'})
        require(set(inputs) <= allowed,
                'Unsupported Gemini TTS input field; use tts-packet instead of guessing provider parameters')
        require(1 <= len(inputs.get('speakers', [])) <= 2, 'Gemini TTS supports one or two speakers per request')
        if modern:
            require(inputs.get('filler_words', False) is False, 'Exact-copy localization forbids generated filler words')
            require_number(inputs.get('temperature', 1), 'Gemini temperature', minimum=0, maximum=2)
            require(all(set(turn) <= {'speaker_id', 'text', 'style'}
                        and isinstance(turn.get('text'), str) and 0 < len(turn['text']) <= 10000
                        and ('style' not in turn or isinstance(turn['style'], str))
                        for turn in inputs.get('dialogue_turns', [])), 'Invalid Gemini 3.8 dialogue turn')
        require(bool(inputs.get('speakers')) and bool(inputs.get('dialogue_turns')), 'Gemini TTS needs speaker configuration and lines')
        speaker_fields = {'speaker_id', 'voice_name'}
        if model != GEMINI_FLASH_TTS:
            speaker_fields.update({'audio_profile', 'accent', 'style', 'pace'})
        require(all(isinstance(s, dict) and set(s) <= speaker_fields
                    and isinstance(s.get('voice_name'), str) and s['voice_name'].strip()
                    for s in inputs['speakers']), 'Gemini TTS needs explicit voice_name and documented speaker fields')
        # Optional delivery controls remain available. Their provider enums must be
        # verified before submission; the local shape check does not invent enums.
        require(all(isinstance(s[key], str) and s[key].strip() for s in inputs['speakers']
                    for key in ('audio_profile', 'accent', 'style', 'pace') if key in s),
                'Gemini speaker controls must be nonempty strings')
        speakers = {speaker.get('speaker_id') for speaker in inputs['speakers']}
        require(len(speakers) == len(inputs['speakers']), 'Duplicate Gemini TTS speaker')
        require(all(isinstance(speaker, str) and re.fullmatch(r'Speaker [1-9][0-9]*', speaker) for speaker in speakers), 'Gemini speaker_id must use Speaker N format')
        require(all(turn.get('speaker_id') in speakers and turn.get('text') for turn in inputs['dialogue_turns']), 'Unbound Gemini TTS speaker or text')
    if model in TTS_MODELS:
        from .captions import normalized, validate_spoken_copy
        inventory = read_json(run / 'analysis/inventory.json')
        ids = data.get('speech_ids', [])
        require(isinstance(ids, list) and bool(ids) and len(ids) == len(set(ids)), 'TTS needs ordered unique speech_ids from the final script')
        speeches = {item['id']: item for item in inventory.get('speech_segments', [])}
        require(all(key in speeches for key in ids), 'TTS speech_ids not found in final script')
        actual_text = tts_input_text(model, inputs)
        require(normalized(actual_text) == normalized(''.join(speeches[key]['target_text'] for key in ids)),
                'TTS copy differs from final speech script')
        validate_spoken_copy(inventory, [speeches[key] for key in ids])
        if 'fallback_voices' in data:
            from .tts_recovery import validate_fallback_voices
            validate_fallback_voices(run, model, ids, data['fallback_voices'])
    for name, asset in data.get('assets', {}).items():
        path = inside(run, asset['path'])
        require(path.is_file() and file_hash(path) == asset['sha256'], 'Audio task asset missing or changed')
        if video_model and name == 'video':
            meta = media.probe(path)
            require(abs(meta['duration'] - (data['source_interval'][1]-data['source_interval'][0])) <= .15, 'Video probe clip duration differs from interval')
            if model == 'wan/3-0-video':
                from .wan3 import validate_media
                validate_media(path, meta)
        elif video_model:
            require(name == 'image' and ((model == 'wan/2-7-videoedit'
                    and inputs.get('reference_image') == 'ASSET:image') or (model == 'wan/3-0-video'
                    and inputs.get('reference_image_urls') == ['ASSET:image'])),
                    'Video task has an unsupported or unbound reference asset')
            _reference_image(path)
            if model == 'wan/3-0-video':
                from .wan3 import validate_image
                validate_image(path)
        else:
            require(audio.inspect(path)[0]['has_track'], 'Audio task asset has no audio')
    if model == 'ai-music-api/separate-vocals':
        require('audio' in data.get('assets', {}), 'Missing separation source audio')
    if video_model and (data.get('model_authorization') or model == 'bytedance/seedance-2-mini'):
        from .video_tests import check_packet
        check_packet(run, data)
    return data


def _authorize_dispatch(run, data):
    from .model_routing import policy, require_remote_task
    model = data['payload']['model']
    if data.get('tts_fallback_source_packet'):
        require(data.get('model_authorization'), 'TTS recovery needs its original request-bound authorization')
    require_remote_task(model, run=run, authorization=data.get('model_authorization'))
    if model not in (ELEVENLABS_V2, ELEVENLABS_V3):
        return
    route = next(route for route in policy(run.parent.parent)['tts_recovery']['fallbacks']
                 if route['model'] == model)
    locale = read_json(run / 'inputs/request.json')['target_language']
    language = tts_language_code(locale)
    inputs = data['payload']['input']
    require(language in route['language_codes'].split()
            and inputs.get('language_code') in (language, locale),
            'ElevenLabs language must match a supported target request')
    voices = [turn['voice'] for turn in inputs['dialogue']] if model == ELEVENLABS_V3 else [inputs['voice']]
    require(all(re.fullmatch(r'[A-Za-z0-9]{20}', voice) for voice in voices),
            'Use a verified ElevenLabs voice ID for every selected speech line')
    texts = [turn['text'] for turn in inputs['dialogue']] if model == ELEVENLABS_V3 else [inputs['text']]
    require(data['estimated_credits'] >= elevenlabs_estimate(route, texts),
            'Reserve the configured ElevenLabs character price')


def _reconcile_paused_tts(run, data, jobs):
    from .model_routing import policy
    from .workflow import pending_poll
    paused = set(policy(run.parent.parent).get('tts_paused', []))
    selected = set(data['speech_ids'])
    for job in jobs:
        if job.get('model') not in paused:
            continue
        state = job.get('state')
        if not (pending_poll(job) or state in ('ambiguous', 'submitting')
                or (state == 'response_invalid' and job.get('credits_consumed') is None)):
            continue
        path = inside(run, job['packet']) if job.get('packet') else None
        previous = read_json(path) if path and path.is_file() else {}
        previous_ids = previous.get('speech_ids')
        require(previous_ids and selected.isdisjoint(previous_ids),
                'Reconcile the existing Gemini TTS task and billing for these lines before submitting replacement audio')


def _authorized_rate_limit_retry(run, job):
    """An explicit 429 rejection has no accepted task; keep its old cost reservation."""
    request_path = run / 'inputs/request.json'
    grant = read_json(request_path).get('provider_retry_authorization', {}) if request_path.exists() else {}
    return (grant.get('allow_explicit_429') is True and bool(grant.get('authorization_ref'))
            and bool(grant.get('source_quote')) and job.get('state') == 'failed'
            and not job.get('task_id') and str(job.get('error', '')).startswith('KIE code 429:'))


def _tts_fallback_hint(run, data, job):
    from .tts_recovery import tts_recovery_model
    request_path = run / 'inputs/request.json'
    if not request_path.is_file():
        return None
    request = read_json(request_path)
    fallback = tts_recovery_model(run.parent.parent, job, locale=request.get('target_language'))
    if fallback:
        return {'model': fallback,
                'prepare': ['tts-fallback', run.name,
                            data.get('tts_fallback_source_packet', job['packet']), job['id']],
                'required_args': ['--voice SPEECH_ID=OFFICIAL_VOICE_ID']}
    return None


@guarded
def submit(run, relative, client=None, retry_failed=False, retry_upload=False):
    from . import fireplay_recovery
    from .workflow import execution_limits, reserved_credits
    data = packet(run, relative)
    require(not (retry_failed and retry_upload), 'Choose a provider retry or a pre-dispatch upload recovery')
    digest = object_hash(data)
    original = digest
    retry_attempt = 0
    recovery_decision = None
    if retry_failed:
        # Follow the recorded chain instead of repeatedly returning a failed
        # first retry. Active/ambiguous attempts are reused, never duplicated.
        retry_limits = execution_limits(run)
        max_retries = min(4, retry_limits.get('max_provider_task_retries', retry_limits.get('max_revision_rounds', 2)))
        grants = {grant['job_id']: grant for grant in fireplay_recovery.grants(run, 'provider_retry')
                  if grant.get('job_id')}
        for retry_attempt in range(1, max_retries + len(grants) + 1):
            failed = read_json(run / 'jobs' / (original + '.json'))
            digest = object_hash({'packet': data, 'retry_of': original})
            previous_retry = run / 'jobs' / (digest + '.json')
            saved = read_json(previous_retry) if previous_retry.exists() else None
            if (saved and saved.get('id') == digest and saved.get('retry_of') == original
                    and fireplay_recovery.provider_retry(grants, saved)):
                original = digest
                continue
            recovery_decision = fireplay_recovery.provider_retry(grants, failed)
            require(recovery_decision or (retry_attempt <= max_retries and not failed.get('coordinator_recovery') and (
                    (failed.get('state') in ('fail', 'failed') and failed.get('task_id')
                     and failed.get('credits_consumed') == 0
                     and str(failed.get('provider_code') or '') in ('', '500', '502', '503', '504', '524'))
                    or _authorized_rate_limit_retry(run, failed))),
                    'Retry requires a known terminal zero-cost provider failure or a scoped coordinator decision')
            if saved is None:
                break
            if (not fireplay_recovery.provider_retry(grants, saved) and
                    (saved.get('state') not in ('fail', 'failed') or
                     (not saved.get('task_id') and not _authorized_rate_limit_retry(run, saved)))):
                break
            original = digest
        else:
            require(False, 'Audio task retry limit reached; preserve all attempts')
    path = run / 'jobs' / (digest + '.json')
    with lock(run / 'jobs/.submit.lock'):
        if path.exists():
            saved = read_json(path)
            fallback = _tts_fallback_hint(run, data, saved) if data['payload']['model'] in TTS_MODELS else None
            if fallback and not retry_upload:
                return {'job': digest, 'state': saved['state'], 'task_id': saved.get('task_id'),
                        'error': saved.get('error'), 'tts_fallback': fallback, 'reused': True}
            if saved['state'] == 'failed' and not saved.get('task_id'):
                if data['payload']['model'] in TTS_MODELS:
                    _authorize_dispatch(run, data)
                require(not data.get('assets') or retry_upload,
                        'Asset-bearing failures require explicit upload recovery')
                from .budgets import resume_undispatched
                resume_undispatched(run, digest)
                return _resume_undispatched(run, data, saved, path, client or KieClient(), retry_upload)
            return {'job': digest, 'state': saved['state'], 'task_id': saved.get('task_id'), 'reused': True}
        require(not retry_upload, 'No failed upload to recover')
        _authorize_dispatch(run, data)
        client = client or KieClient()
        if data['payload']['model'] in VIDEO_MODELS:
            from .cost import check_new_video_task
            check_new_video_task(data['payload']['model'], data['estimated_credits'],
                                 run=run, authorization=data.get('model_authorization'))
        limits = execution_limits(run)
        jobs = [read_json(p) for p in (run / 'jobs').glob('*.json')]
        primary_tts = data['payload']['model'] in TTS_MODELS and not data.get('tts_fallback_source_packet')
        if primary_tts:
            _reconcile_paused_tts(run, data, jobs)
        require(len(jobs) < limits['max_paid_jobs_per_run'], 'Paid job budget reached')
        require(sum(reserved_credits(job, limits['max_estimated_credits_per_run']) for job in jobs) + data['estimated_credits'] <= limits['max_estimated_credits_per_run'], 'Estimated credit budget reached')
        from .batches import reserve
        options = {}
        if primary_tts:
            options['tts_model'] = data['payload']['model']
        batch_budget = reserve(run, digest, data['estimated_credits'], **options)
        job = {'id': digest, 'kind': 'audio_task', 'plan_id': 'audio:' + digest[:16], 'segment': 'audio-model',
               'packet': relative, 'packet_sha256': digest, 'source_sha256': data['source_sha256'],
               'model': data['payload']['model'], 'purpose': data['purpose'], 'state': 'preparing',
               'estimated_credits': data['estimated_credits'], 'created_at': utc_now(), 'credits_before': None,
               'task_result_kind': 'video' if data['payload']['model'] in VIDEO_MODELS else 'audio',
               'execution_limits': {key: limits[key] for key in ('max_paid_jobs_per_run', 'max_estimated_credits_per_run')}}
        job['batch_budget'] = batch_budget
        if options.get('tts_model') in (ELEVENLABS_V3, ELEVENLABS_V2):
            job['tts_request_primary'] = True
        if data.get('model_authorization'):
            job['model_authorization'] = data['model_authorization']
        if retry_failed:
            job['retry_of'] = original
            job['retry_attempt'] = retry_attempt
            if recovery_decision:
                job['retry_reason'] = recovery_decision['reason']
                job['coordinator_recovery'] = recovery_decision
            else:
                job['retry_reason'] = ('Explicit user-authorized identical-packet retry after provider 429 rejection; '
                                       'prior billing reservation retained'
                                       if _authorized_rate_limit_retry(run, failed) else
                                       'Explicit identical-packet retry after known zero-cost terminal provider failure')
        observed_job(path, job)
        try:
            job['credits_before'] = client.credits()
            write_json(path, job)
            uploaded = {}
            for name, asset in data.get('assets', {}).items():
                uploaded[name] = client.upload(inside(run, asset['path']))
            payload = copy.deepcopy(data['payload'])
            for key, value in payload['input'].items():
                if isinstance(value, str) and value.startswith('ASSET:'):
                    payload['input'][key] = uploaded[value.split(':', 1)[1]]
                elif isinstance(value, list):
                    payload['input'][key] = [uploaded[v.split(':', 1)[1]] if isinstance(v, str) and v.startswith('ASSET:') else v for v in value]
            job['state'] = 'submitting'
            write_json(path, job)
            job['task_id'] = (client.create(payload, run=run, model_authorization=data.get('model_authorization'))
                              if data.get('model_authorization') or data['payload']['model'] in TTS_MODELS
                              else client.create(payload))
            job['state'] = 'submitted'
        except ApiError as exc:
            submitted = job['state'] == 'submitting'
            job['state'] = 'ambiguous' if exc.ambiguous and job['state'] == 'submitting' else 'failed'
            job['error'] = str(exc)
            observed_job(path, job)
            fallback = _tts_fallback_hint(run, data, job) if submitted and data['payload']['model'] in TTS_MODELS else None
            if fallback:
                return {'job': digest, 'state': job['state'], 'task_id': None, 'error': job['error'],
                        'tts_fallback': fallback}
            raise
        except Exception:
            job['state'] = 'ambiguous' if job['state'] == 'submitting' else 'failed'
            job['error'] = 'Local audio task failure; inspect journal before retry'
            observed_job(path, job)
            raise
        observed_job(path, job)
    return {'job': digest, 'state': job['state'], 'task_id': job['task_id']}


def _resume_undispatched(run, data, job, path, client, retry_upload=False):
    # The request ledger proves no charged POST was attempted. Keep its identity,
    # budget reservation and failure history rather than minting another job.
    require(not data.get('assets') or retry_upload, 'Asset-bearing failures require explicit upload recovery')
    if retry_upload:
        history = job.get('upload_retry_history', [])
        require(len(history) < 2, 'Model asset upload recovery limit reached')
        snapshot = path.parent / (job['id'] + '-attempts') / f'upload-{len(history) + 1:02d}.json'
        if snapshot.exists():
            require(file_hash(snapshot) == file_hash(path), 'Upload recovery snapshot changed')
        else:
            write_json(snapshot, job)
        job['upload_retry_history'] = [*history, {'path': snapshot.relative_to(run).as_posix(),
                                                'sha256': file_hash(snapshot)}]
    job.setdefault('recovery_history', []).append({'at': utc_now(), 'previous_error': job.get('error'),
                                                  'basis': 'request ledger has no dispatch'})
    observed_job(path, job, recovering=True)
    try:
        job['credits_before'] = client.credits()
        uploaded = {name: client.upload(inside(run, asset['path']))
                    for name, asset in data.get('assets', {}).items()}
        payload = copy.deepcopy(data['payload'])
        for key, value in payload['input'].items():
            if isinstance(value, str) and value.startswith('ASSET:'):
                payload['input'][key] = uploaded[value.split(':', 1)[1]]
            elif isinstance(value, list):
                payload['input'][key] = [uploaded[v.split(':', 1)[1]] if isinstance(v, str)
                                        and v.startswith('ASSET:') else v for v in value]
        job['state'] = 'submitting'
        write_json(path, job)
        job['task_id'] = (client.create(payload, run=run, model_authorization=data.get('model_authorization'))
                          if data.get('model_authorization') or data['payload']['model'] in TTS_MODELS
                          else client.create(payload))
        job['state'] = 'submitted'
        job.pop('error', None)
    except ApiError as exc:
        job['state'] = 'ambiguous' if exc.ambiguous and job['state'] == 'submitting' else 'failed'
        job['error'] = str(exc)
        observed_job(path, job)
        raise
    except Exception:
        job['state'] = 'ambiguous' if job['state'] == 'submitting' else 'failed'
        job['error'] = 'Local model asset recovery failure; inspect journal before retry'
        observed_job(path, job)
        raise
    observed_job(path, job)
    return {'job': job['id'], 'state': job['state'], 'task_id': job['task_id'], 'resumed_before_dispatch': True}


@guarded
def collect(run, job, urls):
    """Keep every returned stem, its original name, signal report and content hash."""
    records = []
    is_tts = job.get('model') in TTS_MODELS
    for index, url in enumerate(urls):
        name = unquote(Path(urlparse(url).path).name)
        suffix = Path(name).suffix.lower()
        require(suffix in ('.mp3', '.wav', '.m4a', '.flac', '.ogg', '.aac', '.json'), 'Unexpected audio result type')
        destination = run / 'outputs/audio-models' / job['id'] / f'{index:02d}{suffix}'
        if not destination.exists():
            download(url, destination)
        record = {'path': destination.relative_to(run).as_posix(), 'sha256': file_hash(destination), 'provider_name': name}
        if suffix == '.json':
            require(isinstance(read_json(destination), (dict, list)), 'Invalid TTS alignment JSON')
        else:
            report, _ = audio.inspect(destination, allow_empty=is_tts)
            record['signal'] = report
            audible = report['has_track'] and report['audible_signal']
            if not is_tts:
                require(audible, 'Audio model result is missing or silent')
            elif not audible:
                record['validation_error'] = 'tts_silent'
            elif report['duration'] < .15 and job.get('packet'):
                packet_data = read_json(inside(run, job['packet']))
                text = tts_input_text(job['model'], packet_data['payload']['input'])
                if audio.obviously_short_speech(text, report['duration']):
                    record['validation_error'] = 'tts_audio_too_short'
        records.append(record)
    require(any('signal' in record for record in records), 'No audio result returned')
    manifest = run / 'outputs/audio-models' / job['id'] / 'manifest.json'
    write_json(manifest, {'task_id': job['task_id'], 'source_sha256': job['source_sha256'], 'model': job['model'], 'results': records})
    job.update(results=records, result_manifest=manifest.relative_to(run).as_posix(),
               result_manifest_sha256=file_hash(manifest))
    first = next((record for record in records if 'signal' in record and 'validation_error' not in record), None)
    if first is None:
        job.pop('result', None)
        job.pop('result_sha256', None)
        job.update(state='response_invalid', provider_state='success',
                   error=', '.join(dict.fromkeys(record['validation_error'] for record in records
                                                if 'validation_error' in record)))
    else:
        if job.get('provider_state') == 'success':
            job.pop('provider_state')
            job.pop('error', None)
        job.update(result=first['path'], result_sha256=first['sha256'])
