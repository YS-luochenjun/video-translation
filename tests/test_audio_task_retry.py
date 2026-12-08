import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from video_localizer import fireplay_recovery, model_tasks, workflow
from video_localizer.common import WorkflowError, file_hash, object_hash, read_json, write_json
from video_localizer.model_routing import selected


class AudioTaskRetryTests(unittest.TestCase):
    def _packet(self, run, estimate):
        write_json(run / 'inputs/request.json', {'target_language': 'en'})
        return {'source_sha256': 'source', 'purpose': 'fixed narration', 'estimated_credits': estimate,
                'speech_ids': ['opening'], 'payload': {'model': selected('tts'), 'input': {
                    'language_code': 'en', 'dialogue': [{'text': 'Test.', 'voice': 'EXAVITQu4vr4xnSDxMaL'}]}}}

    def test_coordinator_retry_accepts_only_settled_short_tts_response(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1] / 'work/test-tmp') as tmp:
            run = Path(tmp) / 'runs/fixture'
            packet = self._packet(run, 4)
            job_id = object_hash(packet)
            original_path = run / 'jobs' / f'{job_id}.json'
            old = {'id': job_id, 'kind': 'audio_task', 'model': packet['payload']['model'],
                   'state': 'response_invalid', 'provider_state': 'success', 'task_id': 'short-take',
                   'error': 'tts_audio_too_short', 'credits_consumed': 1.68,
                   'result_manifest': 'outputs/audio/manifest.json', 'result_manifest_sha256': 'hash'}
            write_json(original_path, old)
            grant = {'job_id': job_id, 'reason': 'One settled short-audio retry'}
            self.assertIsNone(fireplay_recovery.provider_retry({job_id: grant}, {**old, 'credits_consumed': None}))
            self.assertIsNone(fireplay_recovery.provider_retry({job_id: grant}, {**old, 'error': 'other'}))
            client = Mock()
            client.credits.return_value = 100
            client.create.return_value = 'accepted'
            limits = {'max_paid_jobs_per_run': 30, 'max_estimated_credits_per_run': 60, 'max_revision_rounds': 2}
            with patch.object(model_tasks, 'packet', return_value=packet), \
                 patch.object(workflow, 'execution_limits', return_value=limits), \
                 patch('video_localizer.batches.reserve', return_value={}) as reserve:
                with patch.object(fireplay_recovery, 'grants', return_value=[]):
                    with self.assertRaisesRegex(WorkflowError, 'scoped coordinator decision'):
                        model_tasks.submit(run, 'inputs/tts.json', client, retry_failed=True)
                with patch.object(fireplay_recovery, 'grants', return_value=[grant]):
                    result = model_tasks.submit(run, 'inputs/tts.json', client, retry_failed=True)
                    self.assertEqual(read_json(original_path), old)
                    self.assertEqual(reserve.call_args.args[1], result['job'])
                    self.assertTrue(model_tasks.submit(run, 'inputs/tts.json', client, retry_failed=True)['reused'])
                    client.create.assert_called_once()

    def test_coordinator_decisions_are_scoped_and_do_not_repeat_timeout_retries(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1] / 'work/test-tmp') as tmp:
            root = Path(tmp)
            run = root / 'runs/fixture'
            code = 'KEY-20261201-001'
            authority_ref = 'fixture-user-coordinator-approval'
            write_json(root / 'config/fireplay-intake.json', {'coordinator_recovery': {
                'authority': 'user', 'authorization_ref': authority_ref}})
            write_json(root / f'state/fireplay/{code}/request.json', {
                'requirement_id': 'request', 'content_version': 'version', 'budget': 'budget',
                'videos': [{'members': [run.name]}]})
            packet = self._packet(run, 1)
            job_id = object_hash(packet)
            original_path = run / 'jobs' / f'{job_id}.json'
            old = {'id': job_id, 'state': 'ambiguous', 'error': 'KIE HTTP 524: timeout',
                   'estimated_credits': 1}
            write_json(original_path, old)
            decisions = run / 'inputs/coordinator-recovery'
            grant = {'authority': 'coordinator', 'coordinator_thread_id': 'fixture-control',
                     'authorization_ref': authority_ref, 'code': code, 'requirement_id': 'request',
                     'content_version': 'version', 'video_index': 1, 'run': run.name, 'budget': 'budget',
                     'reason': 'Confirmed timeout with no retrievable result and a recorded retry decision',
                     'evidence_path': original_path.relative_to(root).as_posix(),
                     'evidence_sha256': file_hash(original_path)}
            write_json(decisions / 'revision.json', {**grant, 'action': 'full_revision'})
            write_json(decisions / 'duplicate.json', {**grant, 'action': 'full_revision'})
            self.assertEqual(fireplay_recovery.revision_rounds(run, 2), 3)
            client = Mock()
            client.credits.return_value = 100
            client.create.return_value = 'accepted'
            limits = {'max_paid_jobs_per_run': 30, 'max_estimated_credits_per_run': 60, 'max_revision_rounds': 2}
            with patch.object(model_tasks, 'packet', return_value=packet), \
                 patch.object(workflow, 'execution_limits', return_value=limits), \
                 patch('video_localizer.batches.reserve', return_value={}):
                retry = {**grant, 'action': 'provider_retry', 'job_id': job_id}
                write_json(decisions / 'retry.json', {**retry, 'content_version': 'stale'})
                with self.assertRaisesRegex(WorkflowError, 'scoped coordinator decision'):
                    model_tasks.submit(run, 'inputs/tts.json', client, retry_failed=True)
                client.create.assert_not_called()
                write_json(decisions / 'retry.json', retry)
                result = model_tasks.submit(run, 'inputs/tts.json', client, retry_failed=True)
                self.assertEqual(read_json(original_path), old)
                new_job = read_json(run / 'jobs' / f"{result['job']}.json")
                self.assertEqual(new_job['coordinator_recovery']['job_id'], job_id)
                self.assertTrue(model_tasks.submit(run, 'inputs/tts.json', client, retry_failed=True)['reused'])
                client.create.assert_called_once()

    def test_authorized_429_gets_new_reservation_without_rewriting_old_job(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]/'work/test-tmp') as tmp:
            run=Path(tmp)/'runs/fixture';run.mkdir(parents=True)
            packet = self._packet(run, 2)
            first=object_hash(packet)
            old={'id':first,'state':'failed','error':'KIE code 429: call frequency too high','estimated_credits':2}
            path=run/'jobs'/f'{first}.json';write_json(path,old)
            client=Mock();client.credits.return_value=100;client.create.return_value='accepted'
            limits={'max_paid_jobs_per_run':30,'max_estimated_credits_per_run':60,'max_revision_rounds':2}
            with patch.object(model_tasks,'packet',return_value=packet), \
                 patch.object(workflow,'execution_limits',return_value=limits), \
                 patch('video_localizer.batches.reserve',return_value={}) as reserve:
                with self.assertRaisesRegex(WorkflowError,'zero-cost'):
                    model_tasks.submit(run,'inputs/tts.json',client,retry_failed=True)
                write_json(run/'inputs/request.json',{'target_language': 'en', 'provider_retry_authorization':{
                    'allow_explicit_429':True,'authorization_ref':'real-user-retry','source_quote':'Retry KIE'}})
                result=model_tasks.submit(run,'inputs/tts.json',client,retry_failed=True)
                self.assertNotEqual(result['job'],first)
                self.assertEqual(read_json(path),old)
                self.assertEqual(reserve.call_args.args[1],result['job'])
                self.assertTrue(model_tasks.submit(run,'inputs/tts.json',client,retry_failed=True)['reused'])
                self.assertEqual(client.create.call_count,1)
                old.update(error='KIE code 524: timeout',state='ambiguous');write_json(path,old)
                with self.assertRaisesRegex(WorkflowError,'zero-cost'):
                    model_tasks.submit(run,'inputs/tts.json',client,retry_failed=True)

    def test_coordinator_grant_reaches_existing_retry_after_initial_grant_is_removed(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1] / 'work/test-tmp') as tmp:
            run = Path(tmp) / 'runs/fixture'
            packet = self._packet(run, 3)
            first = object_hash(packet)
            timed_out = object_hash({'packet': packet, 'retry_of': first})
            first_path = run / 'jobs' / f'{first}.json'
            timeout_path = run / 'jobs' / f'{timed_out}.json'
            original = {'id': first, 'state': 'failed', 'error': 'KIE code 429: rate limit', 'estimated_credits': 3}
            timeout = {'id': timed_out, 'retry_of': first, 'state': 'fail', 'task_id': 'timed-out',
                       'provider_code': '524', 'credits_consumed': 0}
            write_json(first_path, original)
            write_json(timeout_path, timeout)
            grant = {'job_id': timed_out, 'reason': 'Retry the settled timeout once'}
            client = Mock()
            client.credits.return_value = 100
            client.create.return_value = 'accepted'
            limits = {'max_paid_jobs_per_run': 30, 'max_estimated_credits_per_run': 60, 'max_revision_rounds': 1}
            with patch.object(model_tasks, 'packet', return_value=packet), \
                 patch.object(workflow, 'execution_limits', return_value=limits), \
                 patch.object(fireplay_recovery, 'grants', return_value=[grant]), \
                 patch('video_localizer.batches.reserve', return_value={}) as reserve:
                result = model_tasks.submit(run, 'inputs/tts.json', client, retry_failed=True)
                self.assertEqual(read_json(first_path), original)
                self.assertEqual(read_json(timeout_path), timeout)
                self.assertEqual(reserve.call_args.args[1], result['job'])
                new_job_path = run / 'jobs' / f"{result['job']}.json"
                new_job = read_json(new_job_path)
                self.assertEqual(new_job['retry_of'], timed_out)
                self.assertEqual(new_job['coordinator_recovery'], grant)
                self.assertTrue(model_tasks.submit(run, 'inputs/tts.json', client, retry_failed=True)['reused'])
                write_json(new_job_path, {**new_job, 'state': 'fail', 'credits_consumed': 0, 'provider_code': '524'})
                with self.assertRaisesRegex(WorkflowError, 'retry limit'):
                    model_tasks.submit(run, 'inputs/tts.json', client, retry_failed=True)
                client.create.assert_called_once()

    def test_two_zero_cost_rounds_are_idempotent_and_do_not_retry_ambiguous_or_paid_failures(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]/'work/test-tmp') as tmp:
            run=Path(tmp)/'runs/fixture';run.mkdir(parents=True)
            packet = self._packet(run, 1)
            first=object_hash(packet)
            write_json(run/'jobs'/f'{first}.json',{'id':first,'state':'fail','task_id':'original','credits_consumed':0})
            client=Mock();client.credits.return_value=100;client.create.side_effect=['retry1','retry2']
            limits={'max_paid_jobs_per_run':30,'max_estimated_credits_per_run':60,'max_revision_rounds':2}
            with patch.object(model_tasks,'packet',return_value=packet), \
                 patch.object(workflow,'execution_limits',return_value=limits), \
                 patch('video_localizer.batches.reserve',return_value={}):
                one=model_tasks.submit(run,'inputs/tts.json',client,retry_failed=True)
                repeated=model_tasks.submit(run,'inputs/tts.json',client,retry_failed=True)
                self.assertEqual(one['job'],repeated['job']);self.assertEqual(client.create.call_count,1)
                path=run/'jobs'/f"{one['job']}.json";job=read_json(path)
                job.update(state='ambiguous',credits_consumed=None);write_json(path,job)
                self.assertTrue(model_tasks.submit(run,'inputs/tts.json',client,retry_failed=True)['reused'])
                self.assertEqual(client.create.call_count,1)
                job.update(state='fail',credits_consumed=1);write_json(path,job)
                with self.assertRaisesRegex(WorkflowError,'zero-cost'):
                    model_tasks.submit(run,'inputs/tts.json',client,retry_failed=True)
                job['credits_consumed']=0;write_json(path,job)
                two=model_tasks.submit(run,'inputs/tts.json',client,retry_failed=True)
                self.assertEqual(client.create.call_count,2)
                path=run/'jobs'/f"{two['job']}.json";job=read_json(path)
                self.assertEqual(job['retry_of'],one['job']);self.assertEqual(job['retry_attempt'],2)
                job.update(state='fail',credits_consumed=0);write_json(path,job)
                with self.assertRaisesRegex(WorkflowError,'retry limit'):
                    model_tasks.submit(run,'inputs/tts.json',client,retry_failed=True)
                self.assertEqual(client.create.call_count,2)
