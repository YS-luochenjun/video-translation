"""Check bounded file and material recovery with preserved original attempts."""
import unittest
import test_fireplay as fixtures
from video_localizer import fireplay, fireplay_retry
from video_localizer.common import WorkflowError, file_hash, read_json, utc_now, write_json


class UploadRetryTests(unittest.TestCase):
    setUp = fixtures.FireplayTests.setUp
    register = fixtures.FireplayTests.register
    record = fixtures.FireplayTests.record
    save = fixtures.FireplayTests.save
    downloaded = fixtures.FireplayTests.downloaded
    returned_setup = fixtures.FireplayTests.returned_setup
    verify_upload = fixtures.FireplayTests.verify_upload

    def start(self, **options):
        self.returned_setup(**options)
        self.box = self.root / 'state/fireplay' / fixtures.CODE / 'return-1.json'
        return fireplay.dispatch(fixtures.CODE, True, self.root)['operation']

    def spec(self, attempt=1):
        evidence = f'work/timeout-{attempt}.json'
        write_json(self.root / evidence, {'error': 'Connector request timed out', 'attempt': attempt})
        return {'timeout_evidence': evidence, 'authority': {
            'authority': 'user', 'authorization_ref': 'synthetic-standing-timeout-retry',
            'source_quote': 'Synthetic authorization to retry actual upload timeouts'}}

    def test_preview_and_retry_preserve_old_unknown_operation_and_frozen_package(self):
        self.start()
        original = read_json(self.box)
        spec = self.spec()
        self.assertEqual(fireplay_retry.retry_upload(fixtures.CODE, 'es', spec, root=self.root)['state'], 'preview')
        self.assertEqual(read_json(self.box), original)
        fireplay_retry.retry_upload(fixtures.CODE, 'es', spec, True, self.root)
        saved = read_json(self.box)
        self.assertEqual(saved['packages'], original['packages'])
        self.assertEqual(saved['upload_attempts']['upload-1'][0]['previous_operation'], original['operations']['upload-1'])
        operation = fireplay.dispatch(fixtures.CODE, True, self.root)['operation']
        self.assertEqual(operation['attempt'], 2)
        self.assertEqual(fireplay.dispatch(fixtures.CODE, True, self.root)['state'], 'needs_reconciliation')
        self.verify_upload('upload-1')
        self.assertEqual(fireplay.dispatch(fixtures.CODE, True, self.root)['operation']['id'], 'import-1')

    def test_new_attempt_needs_its_own_timeout_and_is_bounded(self):
        self.start()
        for attempt in [1, 2]:
            fireplay_retry.retry_upload(fixtures.CODE, 'es', self.spec(attempt), True, self.root)
            fireplay.dispatch(fixtures.CODE, True, self.root)
            if attempt == 1:
                with self.assertRaisesRegex(WorkflowError, 'new timeout observation'):
                    fireplay_retry.retry_upload(fixtures.CODE, 'es', self.spec(attempt), True, self.root)
        with self.assertRaisesRegex(WorkflowError, 'retry limit'):
            fireplay_retry.retry_upload(fixtures.CODE, 'es', self.spec(3), True, self.root)

    def test_known_upload_or_import_cannot_be_reuploaded(self):
        self.start()
        self.verify_upload('upload-1')
        with self.assertRaisesRegex(WorkflowError, 'Only an unknown upload'):
            fireplay_retry.retry_upload(fixtures.CODE, 'es', self.spec(), True, self.root)

    def test_exact_one_time_grant_can_extend_exhausted_automatic_retries_once(self):
        self.start()
        for attempt in [1, 2]:
            fireplay_retry.retry_upload(fixtures.CODE, 'es', self.spec(attempt), True, self.root)
            fireplay.dispatch(fixtures.CODE, True, self.root)
        original = read_json(self.box)
        grant = {'code': fixtures.CODE, 'video_index': 1, 'locale': 'es', 'attempt': 4,
                 'video_sha256': original['packages'][0]['sha256']}
        spec = self.spec(3)
        spec['one_time_retry'] = {**grant, 'locale': 'ja'}
        spec['authority']['authorization_ref'] = 'synthetic-one-time-confirmation'
        with self.assertRaisesRegex(WorkflowError, 'retry limit'):
            fireplay_retry.retry_upload(fixtures.CODE, 'es', spec, True, self.root)
        spec['one_time_retry'] = grant
        fireplay_retry.retry_upload(fixtures.CODE, 'es', spec, True, self.root)
        saved = read_json(self.box)['upload_attempts']['upload-1']
        self.assertEqual(saved[:2], original['upload_attempts']['upload-1'])
        self.assertEqual(saved[2]['previous_operation'], original['operations']['upload-1'])
        self.assertEqual(saved[2]['one_time_retry'], grant)
        self.assertEqual(fireplay.dispatch(fixtures.CODE, True, self.root)['operation']['attempt'], 4)
        spec['timeout_evidence'] = self.spec(4)['timeout_evidence']
        spec['one_time_retry'] = {**grant, 'attempt': 5}
        with self.assertRaisesRegex(WorkflowError, 'retry limit'):
            fireplay_retry.retry_upload(fixtures.CODE, 'es', spec, True, self.root)

    def test_deferred_upload_resumes_and_binding_clears_only_completed_gap(self):
        self.start()
        box = read_json(self.box)
        box['packages'] = box['packages'][:1]
        box['pending_locales'] = ['ko']
        write_json(self.box, box)
        fireplay.defer_unknown_upload(fixtures.CODE, 'es', {
            'authority': 'agent', 'authorization_ref': 'synthetic-timeout', 'source_quote': 'Observed timeout'}, self.root)
        fireplay_retry.retry_upload(fixtures.CODE, 'es', self.spec(), True, self.root)
        self.assertNotIn('es', read_json(self.box)['deferred_uploads'])
        fixtures.FireplayTests.complete_partial_locale(self, 1, 'es', fixtures.MID, [fixtures.MID])
        self.assertEqual(read_json(self.box)['pending_locales'], ['ko'])

    def test_plain_unknown_without_timeout_evidence_cannot_retry(self):
        self.start()
        spec = self.spec()
        write_json(self.root / spec['timeout_evidence'], {'state': 'still uploading'})
        with self.assertRaisesRegex(WorkflowError, 'actual timeout observation'):
            fireplay_retry.retry_upload(fixtures.CODE, 'es', spec, True, self.root)

    def test_interrupted_before_put_retries_only_with_current_evidence_and_404(self):
        operation = self.start(upload_route='presign')
        url = 'https://example.com/unstarted.mp4'
        presign = {'upload_attempt': 1, 'video_sha256': operation['video_sha256'],
                   'response': {'publicUrl': url, 'resourceId': fixtures.RESOURCE}}
        checkpoint = fireplay.receipt(fixtures.CODE, 'upload-1', presign, self.root)['presign']
        self.assertEqual(fireplay.dispatch(fixtures.CODE, True, self.root)['state'], 'needs_reconciliation')
        evidence = 'work/unstarted-put.json'
        observation = {'upload_attempt': 1, 'resource_id': fixtures.RESOURCE, 'put_dispatched': False}
        check = {'upload_attempt': 1, 'resource_id': fixtures.RESOURCE, 'url': url,
                 'http_method': 'GET', 'http_status': 404, 'completed': False, 'checked_at': utc_now()}
        spec = {'unstarted_put_evidence': evidence, 'reconciliation': check, 'authority': {
            'authority': 'user', 'authorization_ref': 'synthetic-standing-retry',
            'source_quote': 'Synthetic authorization for bounded file recovery'}}
        original = read_json(self.box)
        for invalid in ({'put_dispatched': True}, {'put_dispatched': None},
                        {'upload_attempt': 2}, {'resource_id': fixtures.THREAD}):
            with self.subTest(invalid=invalid):
                write_json(self.root / evidence, {**observation, **invalid})
                with self.assertRaisesRegex(WorkflowError, 'PUT was not dispatched'):
                    fireplay_retry.retry_upload(fixtures.CODE, 'es', spec, True, self.root)
        write_json(self.root / evidence, observation)
        with self.assertRaisesRegex(WorkflowError, 'HTTP 404'):
            fireplay_retry.retry_upload(fixtures.CODE, 'es', {
                **spec, 'reconciliation': {**check, 'http_status': None}}, True, self.root)
        self.assertEqual(read_json(self.box), original)
        retry = fireplay_retry.retry_upload(fixtures.CODE, 'es', spec, True, self.root)
        self.assertEqual(retry['state'], 'retry_prepared')
        self.assertEqual(retry['record']['previous_operation']['presign'], checkpoint)
        self.assertEqual(retry['record']['reconciliation'], check)
        self.assertEqual(retry['record']['unstarted_put_sha256'], file_hash(self.root / evidence))
        self.assertNotIn('timeout_evidence', retry['record'])
        self.assertEqual(fireplay.dispatch(fixtures.CODE, True, self.root)['operation']['attempt'], 2)

        next_url = url + '.second'
        fireplay.receipt(fixtures.CODE, 'upload-1', {**presign, 'upload_attempt': 2,
                         'response': {'publicUrl': next_url, 'resourceId': fixtures.THREAD}}, self.root)
        next_check = {**check, 'upload_attempt': 2, 'resource_id': fixtures.THREAD,
                      'url': next_url, 'checked_at': utc_now()}
        with self.assertRaisesRegex(WorkflowError, 'PUT was not dispatched'):
            fireplay_retry.retry_upload(fixtures.CODE, 'es', {
                **spec, 'reconciliation': next_check}, True, self.root)
        fireplay_retry.retry_upload(fixtures.CODE, 'es', {
            **self.spec(2), 'reconciliation': next_check}, True, self.root)
        self.assertEqual(fireplay.dispatch(fixtures.CODE, True, self.root)['operation']['attempt'], 3)
        with self.assertRaisesRegex(WorkflowError, 'retry limit'):
            fireplay_retry.retry_upload(fixtures.CODE, 'es', spec, True, self.root)

    def test_checkpointed_timeout_retries_only_after_readback_and_keeps_attempts(self):
        operation = self.start(upload_route='presign')
        for attempt, (resource_id, status) in enumerate(((fixtures.RESOURCE, 404), (fixtures.THREAD, None)), 1):
            with self.subTest(attempt=attempt):
                response = {'publicUrl': f'https://example.com/{resource_id}.mp4', 'resourceId': resource_id}
                presign = {'upload_attempt': attempt, 'video_sha256': operation['video_sha256'], 'response': response}
                checkpoint = fireplay.receipt(fixtures.CODE, 'upload-1', presign, self.root)['presign']
                self.assertEqual(checkpoint['upload_attempt'], operation['attempt'])
                spec = self.spec(attempt)
                with self.assertRaisesRegex(WorkflowError, 'before retrying'):
                    fireplay_retry.retry_upload(fixtures.CODE, 'es', spec, True, self.root)
                check = {'upload_attempt': attempt, 'resource_id': resource_id, 'url': response['publicUrl'],
                         'http_method': 'GET', 'http_status': status, 'completed': False, 'checked_at': utc_now()}
                for wrongly_bound in ({'upload_attempt': attempt + 1}, {'url': response['publicUrl'] + '.other'}):
                    with self.assertRaisesRegex(WorkflowError, 'exact saved presign'):
                        fireplay_retry.retry_upload(fixtures.CODE, 'es', {
                            **spec, 'reconciliation': {**check, **wrongly_bound}}, True, self.root)
                with self.assertRaisesRegex(WorkflowError, 'belong to the current upload attempt'):
                    fireplay_retry.retry_upload(fixtures.CODE, 'es', {**spec, 'reconciliation': {
                        **check, 'checked_at': '2000-01-01T00:00:00Z'}}, True, self.root)
                with self.assertRaisesRegex(WorkflowError, 'matches the frozen video'):
                    fireplay_retry.retry_upload(fixtures.CODE, 'es', {**spec, 'reconciliation': {
                        **check, 'http_status': 200, 'completed': True,
                        'bytes': checkpoint['bytes'], 'sha256': checkpoint['sha256']}}, True, self.root)
                retry = fireplay_retry.retry_upload(fixtures.CODE, 'es', {
                    **spec, 'reconciliation': check}, True, self.root)
                self.assertEqual(retry['state'], 'retry_prepared')
                self.assertEqual(retry['record']['previous_operation']['presign'], checkpoint)
                self.assertEqual(retry['record']['reconciliation'], check)
                operation = fireplay.dispatch(fixtures.CODE, True, self.root)['operation']
                self.assertEqual(operation['attempt'], attempt + 1)
                with self.assertRaisesRegex(WorkflowError, 'current upload attempt'):
                    fireplay.receipt(fixtures.CODE, 'upload-1', presign, self.root)
        with self.assertRaisesRegex(WorkflowError, 'retry limit'):
            fireplay_retry.retry_upload(fixtures.CODE, 'es', self.spec(3), True, self.root)
        self.assertEqual(len(read_json(self.box)['upload_attempts']['upload-1']), 2)
        self.assertEqual(len(list(self.box.with_name('receipts').glob('1-upload-1-presign-attempt-*.json'))), 2)


class ImportRetryTests(unittest.TestCase):
    setUp = fixtures.FireplayTests.setUp
    register = fixtures.FireplayTests.register
    record = fixtures.FireplayTests.record
    save = fixtures.FireplayTests.save
    downloaded = fixtures.FireplayTests.downloaded
    returned_setup = fixtures.FireplayTests.returned_setup

    def prepare_batch(self):
        self.returned_setup()
        self.box = self.root / 'state/fireplay' / fixtures.CODE / 'return-1.json'
        config = self.root / 'config/fireplay-publication.json'
        policy = read_json(config) if config.exists() else {}
        policy.setdefault('completion', {})['unknown_import_retry'] = {
            'authority': 'user', 'authorization_ref': 'test-recovery', 'source_quote': 'Test fixture',
            'max_additional_attempts': 1, 'transient_http_statuses': [502],
        }
        write_json(config, policy)
        for number, resource in ((1, fixtures.RESOURCE), (2, fixtures.THREAD)):
            fireplay.dispatch(fixtures.CODE, True, self.root, package_index=number)
            fireplay.receipt(fixtures.CODE, f'upload-{number}', {'response': {
                'publicUrl': f'https://example.com/video-{number}.mp4', 'resourceId': resource}}, self.root)
        self.batch = fireplay.dispatch_import_batch(fixtures.CODE, True, self.root)['operation']
        evidence_path = self.root / 'work/import-reconciliation.json'
        write_json(evidence_path, {'fixture': 'No matching material found for the exact resource'})
        self.spec = {'reconciliation': {
            'original_operation': 'import-1', 'resource_id': fixtures.RESOURCE,
            'video_sha256': read_json(self.box)['packages'][0]['sha256'],
            'checked_at': utc_now(), 'outcome': 'inconclusive',
            'evidence': [{'path': str(evidence_path.relative_to(self.root)), 'sha256': file_hash(evidence_path)}],
        }}

    def test_gateway_failure_allows_only_one_single_item_recovery(self):
        self.prepare_batch()
        self.assertEqual(set(self.batch['arguments']), {'items'})
        with self.assertRaisesRegex(WorkflowError, 'Failed batch receipt'):
            fireplay.receipt(fixtures.CODE, self.batch['id'], {'response': {
                'success': False, 'error': 'HTTP 502 Bad Gateway', 'status': 502}}, self.root)
        original = read_json(self.box)
        original['operations']['import-1']['arguments']['VedioSouce'] = 'YouTube'
        write_json(self.box, original)
        preview = fireplay_retry.retry_import(fixtures.CODE, 'es', self.spec, root=self.root)
        self.assertEqual(preview['state'], 'preview')
        self.assertEqual(original, read_json(self.box))
        dispatch = fireplay_retry.retry_import(fixtures.CODE, 'es', self.spec, True, self.root)
        operation = dispatch['operation']
        saved = read_json(self.box)
        self.assertEqual(operation['id'], 'import-1-retry-2')
        self.assertEqual(operation['arguments'], {'items': original['operations']['import-1']['arguments']['items']})
        self.assertEqual(saved['operations']['import-2'], original['operations']['import-2'])
        self.assertEqual(saved['import_attempts']['import-1'][0]['previous_operation'],
                         original['operations']['import-1'])
        with self.assertRaisesRegex(WorkflowError, 'retry limit'):
            fireplay_retry.retry_import(fixtures.CODE, 'es', self.spec, True, self.root)
        self.assertEqual(fireplay.dispatch_import_batch(fixtures.CODE, True, self.root)['state'],
                         'insufficient_ready_imports')

        original_item_receipt = {'response': {'material_id': fixtures.THREAD}}
        archived = fireplay.receipt(fixtures.CODE, 'import-1', original_item_receipt, self.root)
        self.assertEqual(archived['state'], 'superseded_receipt')
        self.assertEqual(read_json(self.root / archived['receipt']), original_item_receipt)
        old_rows = [{'item_index': slot, 'success': True, 'material_imported': True, 'material_id': material}
                    for slot, material in enumerate((fixtures.THREAD, fixtures.RID))]
        late = fireplay.receipt(fixtures.CODE, self.batch['id'], {'response': {'results': old_rows}}, self.root)
        self.assertEqual(late['verified'], ['import-2'])
        self.assertEqual(read_json(self.box)['operations']['import-1']['state'], 'unknown')
        fireplay.receipt(fixtures.CODE, operation['id'], {'response': {'results': [
            {'success': True, 'material_imported': True, 'material_id': fixtures.MID}]}}, self.root)
        binding = fireplay.dispatch(fixtures.CODE, True, self.root)['operation']
        self.assertEqual(binding['id'], 'bind')
        self.assertEqual(set(binding['arguments']['items'][0]['material_ids']), {fixtures.MID, fixtures.RID})

    def test_private_head_failure_requires_matching_public_get(self):
        self.prepare_batch()
        rows = [{'item_index': 0, 'success': False, 'error_code': 'MCP_R2_VIDEO_HEAD_FAILED'}]
        fireplay.receipt(fixtures.CODE, self.batch['id'], {'response': {'results': rows}}, self.root)
        with self.assertRaisesRegex(WorkflowError, 'observed transient Fireplay failure'):
            fireplay_retry.retry_import(fixtures.CODE, 'es', self.spec, root=self.root)
        check = self.spec['reconciliation']
        package = read_json(self.box)['packages'][0]
        check['resource_get'] = {
            'url': 'https://example.com/video-1.mp4', 'http_status': 200, 'video_sha256': package['sha256'],
        }
        check['evidence'].append({'path': package['file'], 'sha256': package['sha256']})
        preview = fireplay_retry.retry_import(fixtures.CODE, 'es', self.spec, root=self.root)
        self.assertEqual(preview['operation']['arguments']['items'], self.batch['arguments']['items'][:1])

    def test_live_unknown_or_known_material_does_not_enable_a_retry(self):
        self.prepare_batch()
        with self.assertRaisesRegex(WorkflowError, 'original transient Fireplay response'):
            fireplay_retry.retry_import(fixtures.CODE, 'es', self.spec, root=self.root)
        rows = [{'item_index': 0, 'success': False, 'status': 502}]
        fireplay.receipt(fixtures.CODE, self.batch['id'], {'response': {'results': rows}}, self.root)
        self.spec['reconciliation']['material_id'] = fixtures.MID
        with self.assertRaisesRegex(WorkflowError, 'reuse any matching material'):
            fireplay_retry.retry_import(fixtures.CODE, 'es', self.spec, root=self.root)
        rows[0]['material_id'] = fixtures.MID
        self.spec['reconciliation'].pop('material_id')
        fireplay.receipt(fixtures.CODE, self.batch['id'], {'response': {'results': rows}}, self.root)
        with self.assertRaisesRegex(WorkflowError, 'known Fireplay material'):
            fireplay_retry.retry_import(fixtures.CODE, 'es', self.spec, root=self.root)
