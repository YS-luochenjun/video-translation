"""Apply scoped coordinator decisions without changing frozen production inputs."""
from .common import file_hash, inside, read_json


def grants(run, action):
    directory = run / 'inputs/coordinator-recovery'
    if not directory.is_dir():
        return []
    from . import fireplay
    from .common import WorkflowError

    root = run.parent.parent
    policy = read_json(root / 'config/fireplay-intake.json').get('coordinator_recovery', {})
    if policy.get('authority') != 'user' or not policy.get('authorization_ref'):
        return []
    monitor_config = root / 'config/fireplay-monitor.json'
    manifest_name = (read_json(monitor_config).get('completion_watch', {}).get('manifest')
                     if monitor_config.is_file() else None)
    manifest = inside(root, manifest_name) if manifest_name else None
    controller = read_json(manifest).get('controller_thread_id') if manifest and manifest.is_file() else None
    approved = []
    for path in sorted(directory.glob('*.json')):
        grant = read_json(path)
        if (grant.get('action') != action or grant.get('authority') != 'coordinator'
                or not grant.get('coordinator_thread_id')
                or (controller and grant['coordinator_thread_id'] != controller)
                or grant.get('authorization_ref') != policy['authorization_ref']
                or grant.get('run') != run.name or not grant.get('reason')):
            continue
        try:
            record = fireplay._record(grant.get('code', ''), root)
            video = fireplay._video(record, grant.get('video_index'))
            evidence = inside(root, grant.get('evidence_path', ''))
        except (WorkflowError, FileNotFoundError):
            continue
        if (record['requirement_id'] == grant.get('requirement_id')
                and record['content_version'] == grant.get('content_version')
                and record.get('budget') and record['budget'] == grant.get('budget')
                and run.name in video.get('members', [])
                and evidence.is_file() and file_hash(evidence) == grant.get('evidence_sha256')):
            approved.append({**grant, 'decision_id': path.stem})
    return approved


def revision_rounds(run, default):
    grants_by_evidence = {grant['evidence_sha256'] for grant in grants(run, 'full_revision')}
    return default + len(grants_by_evidence)


def provider_retry(grants_by_job, job):
    grant = grants_by_job.get(job.get('id'))
    if not grant:
        return None
    if job.get('state') == 'response_invalid':
        from .model_tasks import TTS_MODELS
        from .tts_recovery import _settled_invalid_audio

        if (job.get('kind') == 'audio_task' and job.get('model') in TTS_MODELS
                and job.get('error') == 'tts_audio_too_short'
                and _settled_invalid_audio(job)):
            return grant
        return None
    if job.get('state') not in ('fail', 'failed', 'ambiguous'):
        return None
    error = str(job.get('error', '')).lower()
    transient_codes = {'408', '425', '429', '500', '502', '503', '504', '524'}
    if (str(job.get('provider_code')) in transient_codes
            or error.startswith('kie transport/response failure')
            or any(error.startswith((f'kie code {code}:', f'kie http {code}:')) for code in transient_codes)):
        return grant
    return None
