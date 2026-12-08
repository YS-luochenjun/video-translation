import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import Mock, patch

from video_localizer import budgets, model_tasks, workflow
from video_localizer.common import WorkflowError, file_hash, object_hash, read_json, write_json
from video_localizer.kie import ApiError, KieClient
from video_localizer.model_routing import policy
from video_localizer.production import tts_packet
from video_localizer.tts_recovery import advance_tts_fallback, prepare_tts_fallback


class ModelRoutingTests(unittest.TestCase):
    def test_new_plan_and_demo_reject_retired_generation_route_at_argument_parsing(self):
        entry = Path(__file__).resolve().parents[1] / 'bin/va.py'
        commands = [
            ['plan', '../retired-entry-probe', '--experiment', 'regenerate'],
            ['demo', '--id', '../retired-entry-probe', '--route', 'regenerate'],
        ]
        for arguments in commands:
            with self.subTest(command=arguments[0]):
                result = subprocess.run([sys.executable, str(entry), *arguments],
                                        capture_output=True, text=True, encoding='utf-8')
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn('invalid choice', result.stderr)

    def test_retired_video_models_are_rejected_before_network(self):
        client = KieClient(key='fixture-key')
        for model in ('veo-3-1', 'wan/2-7-videoedit', 'kling-3.0-omni/transformation', 'wan/2-6-flash-video-to-video',
                      'bytedance/seedance-2-fast', 'elevenlabs/text-to-speech-turbo-2-5',
                      'google/gemini-2-5-pro-tts',
                      model_tasks.GEMINI_FLASH_TTS,
                      'ai-music-api/separate-vocals'):
            with self.subTest(model=model), patch.object(client, '_request') as request:
                with self.assertRaises(WorkflowError):
                    client.create({'model': model, 'input': {}})
                request.assert_not_called()

    def test_single_video_and_tts_models_are_accepted(self):
        client = KieClient(key='fixture-key')
        for model in ('wan/3-0-video', model_tasks.ELEVENLABS_V3):
            with patch.object(client, '_request', return_value={'taskId': 'fixture-task'}):
                self.assertEqual(client.create({'model': model, 'input': {}}), 'fixture-task')

    def test_tts_route_is_shared_by_runs_and_stays_pinned_after_a_default_change(self):
        run, legacy_packet, budget, client, voice = self._tts_production_fixture()
        root = run.parent.parent
        current = {**policy(), 'tts': model_tasks.ELEVENLABS_V3}
        routing = root / 'config/model-routing.json'
        write_json(routing, current)
        with self.assertRaisesRegex(WorkflowError, 'submissions are paused'):
            model_tasks.submit(run, legacy_packet, client)
        client.create.assert_not_called()
        primary = tts_packet(run, voice, .01, ['opening'])
        result = read_json(run / primary['packet'])
        self.assertEqual(result['payload'], {'model': model_tasks.ELEVENLABS_V3, 'input': {
            'language_code': 'ar', 'dialogue': [{'text': 'مرحبًا.', 'voice': voice}]}})
        self.assertGreater(primary['estimated_credits'], .01)
        client.create.side_effect = ['primary-task', 'second-task']
        submitted = model_tasks.submit(run, primary['packet'], client)
        self.assertEqual(budgets.for_run(run)['tts_model'], model_tasks.ELEVENLABS_V3)
        client.status.return_value = {'state': 'fail', 'failCode': '524', 'creditsConsumed': 0}
        failed = workflow.poll(run, submitted['job'], client=client, auto_tts_fallback=True)
        self.assertNotIn('tts_fallback', failed)
        self.assertEqual(client.create.call_count, 1)
        write_json(routing, {**current, 'tts': model_tasks.ELEVENLABS_V2})
        other = run.with_name('other-locale')
        other.mkdir()
        (other / 'source.mp4').write_bytes((run / 'source.mp4').read_bytes())
        write_json(other / 'run.json', read_json(run / 'run.json'))
        write_json(other / 'inputs/request.json', {'target_language': 'de'})
        write_json(other / 'analysis/inventory.json', {'speech_segments': [
            {'id': 'speech', 'target_text': 'Guten Tag.', 'caption_policy': 'none',
             'caption_ids': [], 'caption_reason': 'Fixture has no source captions.'}]})
        second = tts_packet(other, voice, .01)
        self.assertEqual(second['model'], model_tasks.ELEVENLABS_V3)
        model_tasks.submit(other, second['packet'], client)
        self.assertEqual(budgets.for_run(other)['id'], budget['id'])
        self.assertEqual([call.args[0]['model'] for call in client.create.call_args_list],
                         [model_tasks.ELEVENLABS_V3, model_tasks.ELEVENLABS_V3])

    def test_tts_packet_reports_partial_backup_coverage_before_dispatch(self):
        run, _, _, client, voice = self._tts_production_fixture(frozen=False)
        assignments = {model_tasks.ELEVENLABS_V3: {'opening': voice}}
        result = tts_packet(run, 'Kore', 3, fallback_voices=assignments)
        self.assertFalse(result['paid_submission'])
        self.assertEqual(result['backup_voice_coverage'], [
            {'model': model_tasks.ELEVENLABS_V3, 'missing_speech_ids': ['ending']},
            {'model': model_tasks.ELEVENLABS_V2, 'missing_speech_ids': ['opening', 'ending']},
        ])
        self.assertIn('manual recovery', result['backup_voice_advisory'])
        self.assertEqual(read_json(run / result['packet'])['fallback_voices'], assignments)
        selected = tts_packet(run, 'Kore', 3, ['opening'], {
            model: {'opening': voice} for model in (model_tasks.ELEVENLABS_V3, model_tasks.ELEVENLABS_V2)})
        self.assertTrue(all(not route['missing_speech_ids'] for route in selected['backup_voice_coverage']))
        self.assertNotIn('backup_voice_advisory', selected)
        client.create.assert_not_called()

    def test_audio_default_is_flash_and_pro_does_not_silently_fallback(self):
        client = KieClient(key='fixture-key')
        with patch.object(client, '_request', return_value={'choices': [{}]}) as request:
            client.analyze_audio('https://example.invalid/source.wav', 'inspect')
            self.assertIn('/gemini-3-8-flash-openai/', request.call_args.args[0])
        with patch.object(client, '_request') as request:
            with self.assertRaises(WorkflowError):
                client.analyze_audio('https://example.invalid/source.wav', 'inspect', 'gemini-3-pro')
            request.assert_not_called()

    def test_tts_fallback_preserves_copy_voices_and_budget_after_settled_timeout(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = Path(temporary) / 'runs' / 'fallback'
            run.mkdir(parents=True)
            source = run / 'source.mp4'
            source.write_bytes(b'fixture source')
            source_hash = file_hash(source)
            write_json(run / 'run.json', {'source': source.name, 'source_sha256': source_hash})
            write_json(run / 'inputs/request.json', {'target_language': 'de'})
            speech = [('one', 'Guten Tag.'), ('two', 'Hallo!')]
            write_json(run / 'analysis/inventory.json', {'speech_segments': [
                {'id': key, 'target_text': text, 'caption_policy': 'none',
                 'caption_ids': [], 'caption_reason': 'Fixture has no source captions.'}
                for key, text in speech]})
            packet_path = 'inputs/flash.json'
            write_json(run / packet_path, {
                'purpose': 'Two-character localization', 'source_sha256': source_hash,
                'speech_ids': [key for key, _ in speech], 'estimated_credits': 2,
                'payload': {'model': model_tasks.GEMINI_FLASH_TTS, 'input': {
                    'speakers': [{'speaker_id': 'Speaker 1', 'voice_name': 'Kore'},
                                 {'speaker_id': 'Speaker 2', 'voice_name': 'Aoede'}],
                    'dialogue_turns': [{'speaker_id': f'Speaker {index}', 'text': text}
                                       for index, (_, text) in enumerate(speech, 1)]}}})
            job_id = 'a' * 64
            failure_path = run / 'jobs' / f'{job_id}.json'
            failure = {'id': job_id, 'kind': 'audio_task', 'model': model_tasks.GEMINI_FLASH_TTS,
                       'packet': packet_path, 'source_sha256': source_hash, 'task_id': 'remote-timeout',
                       'provider_code': '524', 'state': 'fail', 'credits_consumed': 0}
            write_json(failure_path, failure)
            budget = {'id': 'original-budget', 'state': 'open'}
            with patch('video_localizer.budgets.for_run', return_value=budget), \
                 patch.object(model_tasks, 'KieClient') as client:
                voice_flags = ['one=EXAVITQu4vr4xnSDxMaL', 'two=21m00Tcm4TlvDq8ikWAM']
                result = prepare_tts_fallback(run, packet_path, job_id, elevenlabs_voices=voice_flags)
                self.assertEqual(result['model'], model_tasks.ELEVENLABS_V3)
                self.assertEqual(result['request_budget'], budget['id'])
                self.assertEqual(read_json(failure_path), failure)
                self.assertEqual(result, prepare_tts_fallback(run, packet_path, job_id, elevenlabs_voices=voice_flags))
                for record, (key, text), assignment in zip(result['packets'], speech, voice_flags):
                    self.assertEqual(record['speech_id'], key)
                    inputs = read_json(run / record['packet'])['payload']['input']
                    self.assertEqual(inputs['dialogue'], [{'voice': assignment.split('=')[1], 'text': text}])
                    self.assertEqual(inputs['language_code'], 'de')
                for update in ({'credits_consumed': None}, {'credits_consumed': 1}, {'state': 'generating'}):
                    with self.subTest(**update):
                        write_json(failure_path, {**failure, **update})
                        with self.assertRaisesRegex(WorkflowError, 'terminal zero-credit'):
                            prepare_tts_fallback(run, packet_path, job_id)

                write_json(failure_path, {**failure, 'model': 'google/gemini-2-5-pro-tts'})
                options = {'elevenlabs_voices': voice_flags, 'combine': True}
                short = prepare_tts_fallback(run, packet_path, job_id, **options)
                self.assertEqual(short['model'], model_tasks.ELEVENLABS_V3)
                self.assertLess(short['packets'][0]['estimated_credits'], 6)
                self.assertEqual(short['packets'][0]['speech_ids'], ['one', 'two'])

                dialogue_failure = {**failure, 'model': model_tasks.ELEVENLABS_V3}
                write_json(failure_path, dialogue_failure)
                write_json(run / 'inputs/request.json', {'target_language': 'vi'})
                with self.assertRaisesRegex(WorkflowError, 'No compatible next TTS route'):
                    prepare_tts_fallback(run, packet_path, job_id, **options)
                write_json(run / 'inputs/request.json', {'target_language': 'zh-TW'})
                with self.assertRaisesRegex(WorkflowError, 'one voice per task'):
                    prepare_tts_fallback(run, packet_path, job_id, **options)
                voice_flags[1] = 'two=EXAVITQu4vr4xnSDxMaL'
                long_text = '這是經過確認的繁體中文配音稿。' * 35
                inventory_path = run / 'analysis/inventory.json'
                inventory = read_json(inventory_path)
                inventory['speech_segments'][0]['target_text'] = long_text
                write_json(inventory_path, inventory)
                source_packet = read_json(run / packet_path)
                source_packet['payload']['input']['dialogue_turns'][0]['text'] = long_text
                write_json(run / packet_path, source_packet)
                combined = prepare_tts_fallback(run, packet_path, job_id, **options)
                self.assertEqual(combined['model'], model_tasks.ELEVENLABS_V2)
                prepared = read_json(run / combined['packets'][0]['packet'])
                self.assertEqual(prepared['estimated_credits'], 12)
                self.assertEqual(prepared['payload']['input']['language_code'], 'zh')
                self.assertEqual(prepared['payload']['input']['text'], long_text + ' Hallo!')
                write_json(run / 'jobs' / ('b' * 64 + '.json'),
                           {**dialogue_failure, 'state': 'ambiguous', 'task_id': None, 'credits_consumed': None})
                with self.assertRaisesRegex(WorkflowError, 'Reconcile outstanding'):
                    prepare_tts_fallback(run, packet_path, job_id, **options)
                unknown_packet = {**source_packet, 'speech_ids': ['one']}
                write_json(run / 'inputs/unknown.json', unknown_packet)
                write_json(run / 'jobs' / ('b' * 64 + '.json'),
                           {**dialogue_failure, 'state': 'ambiguous', 'task_id': None, 'credits_consumed': None,
                            'packet': 'inputs/unknown.json', 'packet_sha256': object_hash(unknown_packet)})
                other_line = prepare_tts_fallback(run, packet_path, job_id, speech_ids=['two'],
                                                  elevenlabs_voices=voice_flags[1:])
                self.assertEqual(other_line['packets'][0]['speech_id'], 'two')
                with self.assertRaisesRegex(WorkflowError, 'Reconcile outstanding'):
                    prepare_tts_fallback(run, packet_path, job_id, **options)
                unknown_job_id = 'b' * 64
                unknown_job_path = run / 'jobs' / f'{unknown_job_id}.json'
                undispatched = {**read_json(unknown_job_path), 'id': unknown_job_id,
                                'error': 'Local audio task failure; inspect journal before retry'}
                write_json(unknown_job_path, undispatched)
                reservation = {'run': run.name, 'job': unknown_job_id, 'created_at': '2026-11-25T04:00:00Z'}
                budget['reservations'] = {unknown_job_id: reservation}
                self.assertEqual(prepare_tts_fallback(run, packet_path, job_id, **options)['packets'][0]['speech_ids'],
                                 ['one', 'two'])
                self.assertEqual(read_json(unknown_job_path), undispatched)
                reservation['dispatch'] = {'endpoint': '/api/v1/jobs/createTask'}
                with self.assertRaisesRegex(WorkflowError, 'Reconcile outstanding'):
                    prepare_tts_fallback(run, packet_path, job_id, **options)

                write_json(failure_path, failure)
                write_json(run / 'inputs/request.json', {'target_language': 'de'})
                rejected_record = result['packets'][0]
                rejected_packet = read_json(run / rejected_record['packet'])
                rejected_voice = rejected_packet['payload']['input']['dialogue'][0]['voice']
                rejection = {**undispatched, 'state': 'failed', 'packet': rejected_record['packet'],
                             'packet_sha256': object_hash(rejected_packet),
                             'error': f'KIE code 422: Invalid voice parameter: {rejected_voice}. '
                                      'Please refer to the documentation for the list of supported voices.'}
                write_json(unknown_job_path, rejection)
                reservation['dispatch']['request_sha256'] = object_hash(rejected_packet['payload'])
                with self.assertRaisesRegex(WorkflowError, 'Reconcile outstanding'):
                    prepare_tts_fallback(run, packet_path, job_id, **options)
                corrected = {**options, 'elevenlabs_voices': ['one=cgSgspJ2msm6clMCkdW9', voice_flags[1]]}
                self.assertEqual(prepare_tts_fallback(run, packet_path, job_id, **corrected)['model'],
                                 model_tasks.ELEVENLABS_V3)
                self.assertIsNone(read_json(unknown_job_path)['credits_consumed'])
                reservation['dispatch']['request_sha256'] = 'unverified'
                with self.assertRaisesRegex(WorkflowError, 'Reconcile outstanding'):
                    prepare_tts_fallback(run, packet_path, job_id, **corrected)

                rejection = {**rejection, 'error': 'KIE code 422: invalid decr count'}
                write_json(unknown_job_path, rejection)
                reservation['dispatch']['request_sha256'] = object_hash(rejected_packet['payload'])
                next_model = prepare_tts_fallback(
                    run, packet_path, unknown_job_id, speech_ids=['one'], elevenlabs_voices=voice_flags[:1])
                self.assertEqual(next_model['model'], model_tasks.ELEVENLABS_V2)
                self.assertIsNone(next_model['failed_task_id'])
                self.assertEqual(read_json(unknown_job_path), rejection)
                self.assertEqual(budget['reservations'][unknown_job_id], reservation)
                with self.assertRaisesRegex(WorkflowError, 'Reconcile outstanding'):
                    prepare_tts_fallback(run, packet_path, job_id, **options)
                reservation['dispatch']['request_sha256'] = 'unverified'
                with self.assertRaisesRegex(WorkflowError, 'Explicit rejection must match'):
                    prepare_tts_fallback(
                        run, packet_path, unknown_job_id, speech_ids=['one'], elevenlabs_voices=voice_flags[:1])

                rate_limited_packet = read_json(run / packet_path)
                rate_limited = {**undispatched, 'state': 'failed', 'packet': packet_path,
                                'model': model_tasks.GEMINI_FLASH_TTS,
                                'packet_sha256': object_hash(rate_limited_packet),
                                'error': 'KIE code 429: Your call frequency is too high. Please try again later.'}
                write_json(unknown_job_path, rate_limited)
                reservation['dispatch']['request_sha256'] = object_hash(rate_limited_packet['payload'])
                after_rate_limit = prepare_tts_fallback(
                    run, packet_path, unknown_job_id, speech_ids=['one'], elevenlabs_voices=voice_flags[:1])
                self.assertEqual(after_rate_limit['model'], model_tasks.ELEVENLABS_V3)
                self.assertEqual(read_json(unknown_job_path), rate_limited)
                rate_limited['error'] = 'KIE HTTP 429: Unexpected gateway response'
                write_json(unknown_job_path, rate_limited)
                with self.assertRaisesRegex(WorkflowError, 'Reconcile outstanding'):
                    prepare_tts_fallback(run, packet_path, job_id, **options)
                client.assert_not_called()

    def test_retired_task_polling_remains_available(self):
        client = KieClient(key='fixture-key')
        with patch.object(client, '_request', return_value={'state': 'success'}) as request:
            client.status('old-task')
            self.assertIn('recordInfo', request.call_args.args[0])

    def _tts_production_fixture(self, *, frozen=True):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        write_json(root / 'config/model-routing.json',
                   {**policy(), 'tts': model_tasks.GEMINI_FLASH_TTS, 'tts_paused': []})
        run = root / 'runs' / 'fixture'
        run.mkdir(parents=True)
        source = run / 'source.mp4'
        source.write_bytes(b'fixture source')
        write_json(run / 'run.json', {'source': source.name, 'source_sha256': file_hash(source)})
        write_json(run / 'inputs/request.json', {'target_language': 'ar'})
        write_json(run / 'inputs/budget.json', {'source_sha256': file_hash(source), 'reason': 'Test route chain',
                                               'max_paid_jobs_per_run': 6, 'max_estimated_credits_per_run': 60})
        write_json(run / 'analysis/inventory.json', {'speech_segments': [
            {'id': 'opening', 'target_text': 'مرحبًا.', 'caption_policy': 'none',
             'caption_ids': [], 'caption_reason': 'Fixture has no source captions.'},
            {'id': 'ending', 'target_text': 'شكرًا.', 'caption_policy': 'none',
             'caption_ids': [], 'caption_reason': 'Fixture has no source captions.'},
        ]})
        voice = 'EXAVITQu4vr4xnSDxMaL'
        assignments = {model: {'opening': voice, 'ending': voice}
                       for model in (model_tasks.ELEVENLABS_V3, model_tasks.ELEVENLABS_V2)}
        budget = budgets.open_request({'authority': 'user', 'authorization_ref': 'fixture-authorization',
                                       'user_request': 'Test budget', 'mode': 'first', 'source': str(source)}, root)
        packet = tts_packet(run, 'Kore', 3, fallback_voices=assignments if frozen else None)['packet']
        client = Mock()
        client.credits.return_value = 100
        return run, packet, budget, client, voice

    def test_production_tts_switches_429_then_524_and_resumes_without_duplicate_dispatch(self):
        run, packet, budget, client, _ = self._tts_production_fixture()
        packet = tts_packet(run, 'Kore', 3, ['opening'], {
            model: {'opening': 'EXAVITQu4vr4xnSDxMaL'}
            for model in (model_tasks.ELEVENLABS_V3, model_tasks.ELEVENLABS_V2)})['packet']

        def create(payload, **kwargs):
            budgets.authorize_request('https://api.kie.ai/api/v1/jobs/createTask', payload)
            if payload['model'] == model_tasks.GEMINI_FLASH_TTS:
                raise ApiError('KIE code 429: Your call frequency is too high. Please try again later.')
            return payload['model']

        client.create.side_effect = create
        original = model_tasks.submit(run, packet, client)
        original_job = original['job']
        self.assertIsNone(original['task_id'])
        first = advance_tts_fallback(run, original, client)['automatic_tts_fallback'][0]
        self.assertEqual(first['model'], model_tasks.ELEVENLABS_V3)
        self.assertEqual(first['state'], 'submitted')
        client.status.return_value = {'state': 'generating'}
        self.assertEqual(workflow.poll(run, first['job'], client=client,
                                       auto_tts_fallback=True)['state'], 'generating')
        self.assertEqual(client.create.call_count, 2)
        client.status.return_value = {'state': 'fail', 'failCode': '524', 'creditsConsumed': 0}
        inspection = workflow.poll(run, first['job'], client=client)
        self.assertEqual(inspection['tts_fallback']['model'], model_tasks.ELEVENLABS_V2)
        self.assertEqual(client.create.call_count, 2)
        resumed = workflow.poll_batch(run, [first['job'], original_job], client,
                                      auto_tts_fallback=True)
        self.assertTrue(resumed['new_paid_submission'])
        second = resumed['jobs'][0]['automatic_tts_fallback'][0]
        self.assertEqual(second['model'], model_tasks.ELEVENLABS_V2)
        self.assertEqual(resumed['jobs'][1]['automatic_tts_fallback'][0]['job'], second['job'])
        self.assertEqual([call.args[0]['model'] for call in client.create.call_args_list],
                         [model_tasks.GEMINI_FLASH_TTS, model_tasks.ELEVENLABS_V3, model_tasks.ELEVENLABS_V2])
        self.assertEqual(budgets.for_run(run)['id'], budget['id'])
        reservations = budgets.for_run(run)['reservations']
        self.assertEqual(reservations[original_job]['reserved_credits'], 3)
        self.assertIsNone(reservations[original_job]['actual_credits'])
        self.assertEqual(reservations[first['job']]['actual_credits'], 0)
        self.assertEqual(reservations[second['job']]['reserved_credits'], 12)

    def test_paid_short_tts_waits_for_billing_then_resumes_only_the_missing_line(self):
        run, _, budget, client, voice = self._tts_production_fixture()
        packet = tts_packet(run, 'Kore', 3, ['opening'],
                            {model_tasks.ELEVENLABS_V3: {'opening': voice}})['packet']
        client.create.side_effect = ['original-task', 'backup-task']
        primary = model_tasks.submit(run, packet, client)['job']
        write_json(run.parent.parent / 'config/model-routing.json', policy())
        replacement = tts_packet(run, voice, .01, ['opening'])['packet']
        with self.assertRaisesRegex(WorkflowError, 'Reconcile the existing Gemini TTS task'):
            model_tasks.submit(run, replacement, client)
        client.create.assert_called_once()
        short_status = {'state': 'success', 'resultJson': {'resultUrls': ['https://example.invalid/short.wav']}}
        client.status.return_value = short_status

        def download(url, destination):
            destination.parent.mkdir(parents=True, exist_ok=True)
            with wave.open(str(destination), 'wb') as audio_file:
                audio_file.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
                audio_file.writeframes(b'\x00\x10\x00\xf0' * (240 if url.endswith('/short.wav') else 8000))

        with patch.object(model_tasks, 'download', side_effect=download):
            unknown = workflow.poll(run, primary, client=client, auto_tts_fallback=True)
            self.assertEqual(unknown['state'], 'response_invalid')
            self.assertNotIn('tts_fallback', unknown)
            self.assertIsNone(budgets.for_run(run)['reservations'][primary]['actual_credits'])
            with self.assertRaisesRegex(WorkflowError, 'Reconcile the existing Gemini TTS task'):
                model_tasks.submit(run, replacement, client)
            client.create.assert_called_once()

            client.status.return_value = {**short_status, 'creditsConsumed': .12}
            inspected = workflow.poll(run, primary, client=client)
            self.assertEqual(inspected['error'], 'tts_audio_too_short')
            self.assertIsNone(inspected['result'])
            self.assertEqual(inspected['tts_fallback']['model'], model_tasks.ELEVENLABS_V3)
            client.create.assert_called_once()

            recovered = workflow.poll(run, primary, client=client, auto_tts_fallback=True)
            backup = recovered['automatic_tts_fallback'][0]
            self.assertTrue(recovered['new_paid_submission'])
            self.assertEqual((backup['speech_ids'], backup['task_id']), (['opening'], 'backup-task'))
            self.assertEqual(client.create.call_args.args[0]['input']['dialogue'],
                             [{'text': 'مرحبًا.', 'voice': voice}])
            repeated = workflow.poll(run, primary, client=client, auto_tts_fallback=True)
            self.assertEqual(repeated['automatic_tts_fallback'][0]['job'], backup['job'])
            self.assertFalse(repeated['new_paid_submission'])
            self.assertEqual(client.create.call_count, 2)
            self.assertEqual(client.status.call_count, 2)
            self.assertTrue((run / inspected['result_manifest']).is_file())
            self.assertEqual(read_json(run / f'jobs/{primary}.json')['provider_state'], 'success')

            client.status.return_value = {'state': 'success', 'creditsConsumed': .08,
                                          'resultJson': {'resultUrls': ['https://example.invalid/backup.wav']}}
            usable = workflow.poll(run, backup['job'], client=client, auto_tts_fallback=True)
            self.assertEqual(usable['state'], 'success')
            self.assertTrue((run / usable['result']).is_file())
            completed = workflow.poll(run, primary, client=client, auto_tts_fallback=True)
            self.assertEqual(completed['automatic_tts_fallback'][0]['result'], usable['result'])
            self.assertEqual(client.create.call_count, 2)
            updated_budget = budgets.for_run(run)
            self.assertEqual(updated_budget['id'], budget['id'])
            self.assertEqual(updated_budget['reservations'][primary]['actual_credits'], .12)
            self.assertEqual(updated_budget['reservations'][backup['job']]['actual_credits'], .08)

    def test_production_tts_leaves_unplanned_voices_and_overlapping_unknown_requests_for_recovery(self):
        run, packet, _, client, voice = self._tts_production_fixture(frozen=False)
        client.create.return_value = 'fixture-task'
        primary = model_tasks.submit(run, packet, client)
        client.status.return_value = {'state': 'fail', 'failCode': '524', 'creditsConsumed': 0}
        legacy = workflow.poll(run, primary['job'], client=client, auto_tts_fallback=True)
        self.assertIn('tts_fallback', legacy)
        self.assertNotIn('automatic_tts_fallback', legacy)
        self.assertEqual(client.create.call_count, 1)
        current = tts_packet(run, 'Kore', 3, fallback_voices={
            model_tasks.ELEVENLABS_V3: {'opening': voice}})['packet']
        prior = tts_packet(run, 'Aoede', 3, ['opening'])['packet']
        client.create.side_effect = ApiError('KIE HTTP 524: timeout', ambiguous=True)
        with self.assertRaises(ApiError):
            model_tasks.submit(run, prior, client)
        client.create.side_effect = None
        frozen = model_tasks.submit(run, current, client)
        receipt = workflow.poll(run, frozen['job'], client=client, auto_tts_fallback=True)
        self.assertEqual([take['state'] for take in receipt['automatic_tts_fallback']],
                         ['blocked', 'needs_backup_voice'])
        self.assertIn('Reconcile outstanding', receipt['automatic_tts_fallback'][0]['reason'])
        self.assertEqual(client.create.call_count, 3)

    def test_prior_rate_limit_reservation_does_not_block_fallback_after_gemini_timeouts(self):
        run, _, budget, client, voice = self._tts_production_fixture()
        rejected_packet = tts_packet(run, 'Aoede', 3, ['opening'])['packet']
        first_timeout_packet = tts_packet(run, 'Charon', 3, ['opening'])['packet']
        latest_packet = tts_packet(run, 'Kore', 3, ['opening'],
                                   fallback_voices={model_tasks.ELEVENLABS_V3: {'opening': voice}})['packet']
        task_ids = iter(['gemini-first', 'gemini-latest', 'backup-task'])

        def create(payload, **kwargs):
            budgets.authorize_request('https://api.kie.ai/api/v1/jobs/createTask', payload)
            if client.create.call_count == 1:
                raise ApiError('KIE code 429: Your call frequency is too high. Please try again later.')
            return next(task_ids)

        client.create.side_effect = create
        client.status.return_value = {'state': 'fail', 'failCode': '524', 'creditsConsumed': 0}
        rejected = model_tasks.submit(run, rejected_packet, client)
        rejected_path = run / 'jobs' / f"{rejected['job']}.json"
        frozen_rejection = read_json(rejected_path)
        initial_timeout = model_tasks.submit(run, first_timeout_packet, client)
        workflow.poll(run, initial_timeout['job'], client=client)
        latest = model_tasks.submit(run, latest_packet, client)
        result = workflow.poll(run, latest['job'], client=client, auto_tts_fallback=True)
        backup = result['automatic_tts_fallback'][0]
        self.assertEqual((backup['model'], backup['task_id']), (model_tasks.ELEVENLABS_V3, 'backup-task'))
        repeated = workflow.poll(run, latest['job'], client=client, auto_tts_fallback=True)
        self.assertEqual(repeated['automatic_tts_fallback'][0]['job'], backup['job'])
        self.assertEqual(client.create.call_count, 4)
        self.assertEqual(read_json(rejected_path), frozen_rejection)
        current_budget = budgets.for_run(run)
        self.assertEqual(current_budget['id'], budget['id'])
        self.assertIsNone(current_budget['reservations'][rejected['job']]['actual_credits'])
        self.assertEqual(current_budget['reservations'][rejected['job']]['reserved_credits'], 3)

    def test_production_tts_recovers_hash_bound_combined_backup_as_one_take(self):
        run, packet, _, client, voice = self._tts_production_fixture()
        client.create.side_effect = ['primary-task', 'backup-task']
        original = model_tasks.submit(run, packet, client)
        client.status.return_value = {'state': 'fail', 'failCode': '524', 'creditsConsumed': 0}
        workflow.poll(run, original['job'], client=client)
        combined = prepare_tts_fallback(run, packet, original['job'], combine=True,
                                        elevenlabs_voices=[f'opening={voice}', f'ending={voice}'])
        backup = model_tasks.submit(run, combined['packets'][0]['packet'], client)
        receipt = workflow.poll(run, original['job'], client=client, auto_tts_fallback=True)
        self.assertEqual([take['job'] for take in receipt['automatic_tts_fallback']], [backup['job']] * 2)
        self.assertTrue(all(take['speech_ids'] == ['opening', 'ending']
                            for take in receipt['automatic_tts_fallback']))
        self.assertFalse(receipt['new_paid_submission'])
        self.assertEqual(client.create.call_count, 2)

    def test_retired_asr_size_is_blocked_before_download_or_inference(self):
        import tempfile
        from pathlib import Path
        from video_localizer import asr
        with tempfile.TemporaryDirectory() as tmp, patch.object(asr.model_cache, 'ensure') as install:
            with self.assertRaises(WorkflowError):
                asr.transcribe(Path(tmp), size='base', download=True)
            install.assert_not_called()
