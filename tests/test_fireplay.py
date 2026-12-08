import copy
import json
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / 'src'))
from video_localizer import bundles, fireplay, fireplay_pinterest, fireplay_reuse, fireplay_submission, workflow
from video_localizer.common import WorkflowError, file_hash, read_json, utc_now, write_json

CODE = 'APC-20261027-020'
RID = '01a17b8f-0cf6-7b63-868a-56b46d725265'
MID = '01a15d9f-08bd-7f3c-9de2-0c1e77ad3fe4'
RESOURCE = '01a15d9f-08bf-78f9-a390-aaa739569330'
THREAD = '01a17b6c-f243-7b11-8134-330ca6e3c8b7'
URL = 'https://www.youtube.com/shorts/Z6AJoQe5wI0'


def fixture():
    brief = {'id': RID, 'code': CODE, 'assetType': 'video', 'deptId': 'test', 'deptName': 'Test', 'title': 'crush翻译',
             'description': URL, 'refText': None, 'quantity': 2, 'locales': ['es', 'kr'], 'channels': [],
             'updatedAt': '2026-10-27T04:37:33.739Z', 'canBindMaterials': True, 'canUpdateStatus': True}
    return {'brief': {'items': [brief]}, 'summary': {'serverTime': utc_now(),
            'items': [{**brief, 'description': None, 'status': 'not_started', 'assigneeIds': ['test']}]}}


def attachment_receipt(snapshot):
    summary = snapshot['summary']['items'][0]
    attachments = [{'id': attachment_id, 'mime': 'video/mp4', 'size': 5,
                    'url': f'https://material-library.mixberry.io/requirement-attachments/{RID}/{attachment_id}.mp4'}
                   for attachment_id in (MID, RESOURCE)]
    return {'view': 'delivery', 'items': [{**summary, 'attachments': attachments,
                                          'materials': [{'id': THREAD}]}]}


class FireplayTests(unittest.TestCase):
    def test_youtube_sources_separated_by_fullwidth_comma(self):
        second_url = 'https://www.youtube.com/watch?v=OqVXEjB8tRs'
        self.snap['brief']['items'][0]['refText'] = f'{URL}，{second_url}'
        self.assertEqual([video['source_url'] for video in self.register()['videos']], [URL, second_url])

    def test_youtube_source_separates_adjacent_chinese_instructions(self):
        self.snap['brief']['items'][0]['description'] = f'{URL}翻译es pt'
        with patch('video_localizer.fireplay._text_sources', return_value=[]):
            self.register()
        self.assertEqual(self.record()['videos'], [])
        self.snap['delivery'] = attachment_receipt(self.snap)
        self.snap['delivery']['items'][0]['attachments'][0]['size'] = 0
        self.register()
        self.assertEqual([video['source_url'] for video in self.record()['videos']], [URL])
        self.assertEqual(fireplay._text_sources({'description': f'{URL}extra翻译es'}, ('description',)), [])

    def test_attachment_fallback_preserves_text_priority_and_versions_exact_media(self):
        self.snap['delivery'] = attachment_receipt(self.snap)
        self.register()
        self.assertEqual([video['source_url'] for video in self.record()['videos']], [URL])
        self.snap['brief']['items'][0].update(description='Translate these originals', locales=['en'])
        alternate = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(alternate.cleanup)
        fresh_root = Path(alternate.name)
        shutil.copytree(self.root / 'config', fresh_root / 'config')
        result = fireplay.register(CODE, self.snap, root=fresh_root)
        self.assertEqual([video['attachment']['id'] for video in result['videos']], [MID, RESOURCE])
        self.assertEqual([video['title'] for video in result['videos']], [f'{CODE}-1', f'{CODE}-2'])
        self.snap['delivery']['items'][0]['attachments'][0]['size'] = 6
        with self.assertRaisesRegex(WorkflowError, 'content changed'):
            fireplay.register(CODE, self.snap, root=fresh_root)

    def test_attachment_download_checks_scope_and_bytes_before_hash_binding(self):
        self.snap['brief']['items'][0].update(description=None, locales=['en'])
        self.snap['delivery'] = attachment_receipt(self.snap)
        delivery = self.snap['delivery']['items'][0]
        original = copy.deepcopy(delivery)
        delivery['updatedAt'] = 'stale'
        with self.assertRaisesRegex(WorkflowError, 'changed between reads'):
            self.register()
        delivery.update(original)
        attachment = delivery['attachments'][0]
        valid_url = attachment['url']
        attachment['url'] = valid_url.replace(RID, THREAD)
        with self.assertRaisesRegex(WorkflowError, 'match this requirement'):
            self.register()
        attachment['url'] = valid_url
        self.register()

        def fetch(url, destination, *, fixed_https_origin):
            self.assertEqual(url, valid_url)
            self.assertEqual(fixed_https_origin, 'material-library.mixberry.io')
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(next(responses))
        responses = iter([b'short?', b'video'])
        with patch('video_localizer.kie.download', side_effect=fetch), patch('video_localizer.media.probe',
                  return_value={'duration': 5, 'width': 320, 'height': 240}) as probe:
            with self.assertRaisesRegex(WorkflowError, 'Downloaded bytes differ'):
                fireplay.source(CODE, download=True, root=self.root)
            probe.assert_not_called()
            fireplay.source(CODE, download=True, root=self.root)
        source = self.record()['videos'][0]['source']
        path = self.root / source['path']
        self.assertEqual(path.read_bytes(), b'video')
        self.assertEqual(source['sha256'], file_hash(path))

    def test_exact_youtube_missing_requests_only_source_import_with_standing_authority(self):
        self.register()
        response = {'items': [{'youtube_video_id': fireplay.youtube_id(URL), 'youtube_url': URL, 'status': 'missing'}]}
        result = fireplay.source(CODE, response, download=True, root=self.root)
        self.assertEqual(result['state'], 'needs_source_backup')
        self.assertEqual(result['local_download']['state'], 'unavailable')
        self.assertEqual(result['host_action'], {'tool': 'material_upload_from_url',
                         'arguments': {'items': [{'type': 'video', 'video_url': URL}]}})
        self.assertEqual(read_json(self.root / result['lookup_evidence']), response)
        self.assertFalse(result['external_write'])
        self.assertNotIn('source', self.record()['videos'][0])
        config_path = self.root / 'config/fireplay-intake.json'
        settings = read_json(config_path)
        settings.pop('youtube_source_backup')
        write_json(config_path, settings)
        self.assertEqual(fireplay.source(CODE, response, root=self.root)['state'], 'source_missing')

    def test_missing_youtube_download_binds_local_source_without_importing(self):
        self.register()
        video_id = fireplay.youtube_id(URL)
        response = {'items': [{'youtube_video_id': video_id, 'youtube_url': URL, 'status': 'missing'}]}
        destination = self.root / 'work/runs/test-source.mp4'
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b'video')
        source = {'path': destination.relative_to(self.root).as_posix(), 'sha256': file_hash(destination),
                  'duration': 5, 'width': 320, 'height': 240}
        attempt = {'state': 'downloaded', 'source': source}
        with patch('video_localizer.fireplay_youtube_source.download', return_value=attempt) as downloader:
            fireplay.source(CODE, response, download=True, root=self.root)
            self.assertEqual(self.record()['videos'][0]['source'], source)
            found = {'items': [{**response['items'][0], 'status': 'found'}]}
            self.assertEqual(fireplay.source(CODE, found, download=True, root=self.root)['videos'][0]['source'], source)
            self.assertNotIn('resolved', self.record()['videos'][0])
            downloader.assert_called_once()
            self.assertEqual(downloader.call_args.args[1], video_id)
        destination.write_bytes(b'other')
        with self.assertRaisesRegex(WorkflowError, 'Downloaded source changed'):
            fireplay.source(CODE, download=True, root=self.root)

    def test_failed_youtube_direct_download_keeps_fireplay_fallback(self):
        self.register()
        video_id = fireplay.youtube_id(URL)
        response = {'items': [{'youtube_video_id': video_id, 'youtube_url': URL, 'status': 'missing'}]}
        attempt = {'state': 'failed', 'reason': 'timed out'}
        with patch('video_localizer.fireplay_youtube_source.download', return_value=attempt) as downloader:
            preview = fireplay.source(CODE, response, root=self.root)
            self.assertEqual(preview['state'], 'needs_local_source_download')
            self.assertNotIn('host_action', preview)
            downloader.assert_not_called()
            fallback = fireplay.source(CODE, response, download=True, root=self.root)
            self.assertEqual(fallback['local_download'], attempt)
            self.assertEqual(fallback['host_action']['tool'], 'material_upload_from_url')
        self.assertNotIn('source', self.record()['videos'][0])

    def test_pinterest_source_keeps_exact_pin_and_does_not_select_related_video(self):
        pin = '123456789'
        url = f'https://www.pinterest.com/pin/{pin}/'
        self.snap['brief']['items'][0]['description'] = url
        self.register()
        self.assertEqual(self.record()['videos'][0]['source_url'], url)
        clip = {'url': 'https://v1.pinimg.com/videos/test.mp4',
                'duration': 3000, 'width': 720, 'height': 1280}
        related_clip = {**clip, 'url': 'https://v1.pinimg.com/videos/related.mp4'}

        def pin_response(entity_id, metadata):
            return json.dumps({'__typename': 'PinResponse', 'data': {
                'entityId': entity_id, 'videos': {'videoList': {'v720P': metadata}},
            }})

        related = pin_response('987654321', related_clip)
        self.assertEqual(fireplay_pinterest.video_metadata(related + pin_response(pin, clip), pin), clip)
        with self.assertRaises(WorkflowError):
            fireplay_pinterest.video_metadata(related, pin)

    def setUp(self):
        directory = PROJECT / 'work/test-tmp'
        directory.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=directory)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        shutil.copytree(PROJECT / 'config', self.root / 'config', ignore=shutil.ignore_patterns('*.local.json'))
        defaults_path = self.root / 'config/fireplay-intake.json'
        defaults = read_json(defaults_path)
        defaults.pop('default_upload_route', None)
        defaults['publication'].pop('upload_metadata', None)
        defaults['designer_selection']['tag'] = '二创'
        write_json(defaults_path, defaults)
        self.snap = fixture()
        # Keep unit tests offline while retaining public_url's private-IP checks.
        dns = patch('video_localizer.kie.socket.getaddrinfo', return_value=[(2, 1, 6, '', ('93.184.216.34', 443))])
        dns.start()
        self.addCleanup(dns.stop)

    def register(self, decision=None):
        return fireplay.register(CODE, self.snap, decision, self.root)

    def record(self):
        return read_json(self.root / 'state/fireplay' / CODE / 'request.json')

    def save(self, value):
        write_json(self.root / 'state/fireplay' / CODE / 'request.json', value)

    def test_unfunded_metadata_review_preserves_chat_source_and_rejects_copy_changes(self):
        self.snap['brief']['items'][0].update(locales=[], quantity=1, description='翻译成es/kr ' + URL)
        decision = {'targets': ['es', 'ko'], 'quantity_mode': 'one_per_locale',
                    'authorization_ref': 'test:human', 'source_quote': 'One version per language'}
        self.register(decision)
        record = self.record()
        record['videos'][0].update(chat={'state': 'ready', 'threadId': THREAD},
                                   source={'sha256': 'retained', 'path': 'work/source.mp4'})
        self.save(record)
        decision.update(review_intake_metadata_only=True, reviewed_content_version=record['content_version'],
                        revision_reason='Panel fills previously interpreted languages and quantity')
        for view in ('summary', 'brief'):
            self.snap[view]['items'][0].update(locales=['es', 'kr'], quantity=2,
                                             description='翻译成es/kr ' + URL)
        self.register(decision)
        updated = self.record()
        self.assertEqual(record['videos'], updated['videos'])
        self.assertEqual('intake_metadata_only', updated['revision_history'][-1]['scope'])
        decision['reviewed_content_version'] = updated['content_version']
        self.snap['brief']['items'][0]['description'] += ' changed copy'
        with self.assertRaises(WorkflowError):
            self.register(decision)

    def test_selected_package_dispatch_preserves_dependencies_and_unknowns(self):
        self.returned_setup()
        operation = fireplay.dispatch(CODE, True, self.root, package_index=2)['operation']
        self.assertEqual('upload-2', operation['id'])
        repeated = fireplay.dispatch(CODE, True, self.root, package_index=2)
        self.assertEqual('needs_reconciliation', repeated['state'])
        self.assertEqual('upload-2', repeated['operation']['id'])
        self.assertEqual('upload-1', fireplay.dispatch(CODE, root=self.root)['operation']['id'])

    def test_selected_package_cannot_bind_or_select_invalid_index(self):
        outbox = {'packages': [{'locale': 'es'}], 'operations': {
            phase + '-1': {'state': 'verified'} for phase in ('upload', 'import', 'verify')}}
        self.assertEqual((None, None, None), fireplay._next_operation(outbox, 1))
        self.assertEqual('bind', fireplay._next_operation(outbox)[0])
        for index in (0, 2, True):
            with self.assertRaises(WorkflowError):
                fireplay._next_operation(outbox, index)

    def _ready_for_translation_binding(self):
        self.returned_setup(translation_anchor_material_ids=[RID])
        path = self.root / 'state/fireplay' / CODE / 'return-1.json'
        outbox = read_json(path)
        for number, material_id in ((1, MID), (2, THREAD)):
            outbox['operations'][f'upload-{number}'] = {'state': 'verified'}
            outbox['operations'][f'import-{number}'] = {
                'state': 'verified', 'result': {'material_id': material_id}}
            outbox['operations'][f'verify-{number}'] = {'state': 'verified'}
        write_json(path, outbox)
        return path

    def test_prepare_return_derives_anchor_from_one_translation_group(self):
        self.returned_setup(translation_lookup={'result': {
            'translation_group_id': RESOURCE,
            'by_language': {'en': [{'material_id': RID}]},
        }})
        outbox = read_json(self.root / 'state/fireplay' / CODE / 'return-1.json')
        self.assertEqual(outbox['translation_binding']['anchor_material_ids'], [RID])
        self.assertEqual(outbox['translation_binding']['anchor_source'], 'translation_lookup')

    def test_translation_binding_dispatches_before_requirement_binding(self):
        path = self._ready_for_translation_binding()
        operation = fireplay.dispatch(CODE, True, self.root)['operation']
        self.assertEqual(operation['id'], 'translation-bind')
        self.assertEqual(operation['tool'], 'material_translation_bind')
        self.assertEqual(operation['arguments']['material_ids'], [RID, MID, THREAD])

        result = fireplay.receipt(CODE, 'translation-bind', {'response': {
            'status': 'extended', 'translation_group_id': RESOURCE,
            'material_ids': [RID, MID, THREAD], 'added_material_ids': [MID, THREAD],
        }}, self.root)
        self.assertEqual(result['state'], 'verified')
        outbox = read_json(path)
        self.assertEqual(outbox['translation_binding']['state'], 'verified')
        self.assertEqual(fireplay.dispatch(CODE, root=self.root)['operation']['id'], 'bind')

    def test_translation_binding_conflict_blocks_requirement_binding(self):
        path = self._ready_for_translation_binding()
        fireplay.dispatch(CODE, True, self.root)
        result = fireplay.receipt(CODE, 'translation-bind', {'response': {
            'status': 'conflict',
            'groups': [
                {'translation_group_id': RESOURCE, 'material_ids': [RID]},
                {'translation_group_id': THREAD, 'material_ids': [MID]},
            ],
        }}, self.root)
        self.assertEqual(result['state'], 'conflict')
        outbox = read_json(path)
        self.assertEqual(outbox['translation_binding']['state'], 'manual_review')
        self.assertEqual(fireplay.dispatch(CODE, root=self.root)['state'], 'manual_review_required')

    def test_batch_import_journals_once_and_recovers_partial_indexed_receipt(self):
        self.returned_setup()
        for number, resource in ((1, RESOURCE), (2, THREAD)):
            fireplay.dispatch(CODE, True, self.root, package_index=number)
            fireplay.receipt(CODE, f'upload-{number}', {'response': {
                'publicUrl': f'https://example.com/video-{number}.mp4', 'resourceId': resource}}, self.root)
        preview = fireplay.dispatch_import_batch(CODE, root=self.root)
        self.assertEqual(preview['state'], 'preview')
        batch = fireplay.dispatch_import_batch(CODE, True, self.root)['operation']
        self.assertEqual(batch['operation_ids'], ['import-1', 'import-2'])
        self.assertEqual(fireplay.dispatch_import_batch(CODE, True, self.root)['state'], 'insufficient_ready_imports')
        self.assertEqual(fireplay.dispatch(CODE, True, self.root)['state'], 'needs_reconciliation')
        rows = [{'item_index': 1, 'success': True, 'material_imported': True, 'material_id': RID},
                {'item_index': 0, 'success': False}]
        result = fireplay.receipt(CODE, batch['id'], {'response': {'results': rows}}, self.root)
        self.assertEqual(result['verified'], ['import-2'])
        self.assertEqual(result['unresolved'], ['import-1'])
        outbox_path = self.root / 'state/fireplay' / CODE / 'return-1.json'
        outbox = read_json(outbox_path)
        self.assertEqual(outbox.pop('pending_import_operations'), ['import-1'])
        self.assertEqual(outbox['pending_locales'], ['es'])
        outbox['pending_locales'] = []
        write_json(outbox_path, outbox)
        partial_binding = fireplay.dispatch(CODE, True, self.root)['operation']
        self.assertEqual(partial_binding['id'], 'bind')
        self.assertEqual(partial_binding['arguments']['items'][0]['material_ids'], [RID])
        result = fireplay.receipt(CODE, batch['id'], {'response': {'results': [
            {'item_index': 0, 'success': True, 'material_imported': True, 'material_id': MID}]}}, self.root)
        self.assertEqual(result['state'], 'verified')
        self.assertEqual(fireplay.dispatch(CODE, root=self.root)['state'], 'needs_reconciliation')
        fireplay.receipt(CODE, 'bind', {'response': {'success': True}, 'verification': {
            'serverTime': utc_now(), 'items': [{'id': RID, 'materials': [{'id': RID}]}]}}, self.root)
        status = fireplay.status(CODE, self.root)
        self.assertEqual(status['delivery_coverage'][1]['bound_locales'], ['ko'])
        self.assertEqual(status['delivery_coverage'][1]['missing_locales'], ['es'])
        self.assertFalse(status['whole_requirement_complete'])
        full_binding = fireplay.dispatch(CODE, True, self.root)['operation']
        self.assertEqual(full_binding['arguments']['items'][0]['material_ids'], [MID, RID])
        fireplay.receipt(CODE, 'bind', {'response': {'success': True}, 'verification': {
            'serverTime': utc_now(), 'items': [{'id': RID, 'materials': [{'id': RID}, {'id': MID}]}]}}, self.root)
        self.assertEqual(fireplay.dispatch(CODE, root=self.root)['state'], 'returned')

    def test_batch_import_rejects_ambiguous_index_without_verifying_items(self):
        self.returned_setup()
        for number, resource in ((1, RESOURCE), (2, THREAD)):
            fireplay.dispatch(CODE, True, self.root, package_index=number)
            fireplay.receipt(CODE, f'upload-{number}', {'response': {
                'publicUrl': f'https://example.com/video-{number}.mp4', 'resourceId': resource}}, self.root)
        batch = fireplay.dispatch_import_batch(CODE, True, self.root)['operation']
        with self.assertRaisesRegex(WorkflowError, 'ambiguous item index'):
            fireplay.receipt(CODE, batch['id'], {'response': {'results': [
                {'success': True, 'material_imported': True, 'material_id': MID}]}}, self.root)
        self.assertEqual(fireplay.dispatch(CODE, True, self.root)['state'], 'needs_reconciliation')

    def test_batch_import_accepts_frozen_display_name_after_platform_strips_attribution_suffix(self):
        self.returned_setup(attribution={
            'designer_dids': 'D372', 'creation_type': 'derivative',
            'authorization_ref': 'test:attribution', 'source_quote': 'Synthetic DID fixture',
        })
        for number, resource in ((1, RESOURCE), (2, THREAD)):
            fireplay.dispatch(CODE, True, self.root, package_index=number)
            fireplay.receipt(CODE, f'upload-{number}', {'response': {
                'publicUrl': f'https://example.com/video-{number}.mp4', 'resourceId': resource}}, self.root)
        batch = fireplay.dispatch_import_batch(CODE, True, self.root)['operation']
        path = self.root / 'state/fireplay' / CODE / 'return-1.json'
        packages = read_json(path)['packages']
        first, second = batch['arguments']['items']
        self.assertEqual(first['name'], packages[0]['display_name'] + '_D372_#')
        first_row = {'item_index': 0, 'success': True, 'material_imported': True, 'material_id': MID,
                     'name': packages[0]['display_name'], 'video_r2_url': first['url'], 'resource_id': RESOURCE}
        second_row = {'item_index': 1, 'success': True, 'material_imported': True, 'material_id': RID,
                      'name': 'different title', 'video_r2_url': second['url'], 'resource_id': THREAD}
        check_url = 'https://example.com/materials'
        result = fireplay.receipt(CODE, batch['id'], {'response': {
            'results': [first_row, second_row], 'check_url': check_url}}, self.root)
        self.assertEqual(result['verified'], ['import-1'])
        self.assertEqual(result['unresolved'], ['import-2'])
        operations = read_json(path)['operations']
        self.assertEqual(operations['import-1']['result']['check_url'], check_url)
        self.assertNotIn('verify-1', operations)
        self.assertEqual(operations['import-2']['state'], 'unknown')
        self.assertEqual(fireplay.dispatch(CODE, root=self.root)['operation']['id'], 'verify-1')

    def downloaded(self):
        self.register()
        original = self.root / 'work/runs/fireplay-test/source.mp4'
        original.parent.mkdir(parents=True)
        original.write_bytes(b'synthetic source')
        record = self.record()
        record['videos'][0]['source'] = {'path': str(original.relative_to(self.root)), 'sha256': file_hash(original)}
        self.save(record)
        return original

    def returned_setup(self, upload_route=None, attribution=None, locales=('es', 'ko'),
                       translation_anchor_material_ids=None, translation_lookup=None):
        self.downloaded()
        packages = []
        source_sha = self.record()['videos'][0]['source']['sha256']
        for lang in locales:
            movie = self.root / f'work/{lang}.mp4'
            movie.write_bytes(('synthetic candidate ' + lang).encode())
            folder = self.root / f'outputs/test/{lang}/version'
            quality = self.root / f'work/{lang}-quality.json'
            write_json(quality, {'decision': 'pass', 'video_sha256': file_hash(movie), 'scope': 'synthetic offline fixture'})
            bundles.create(folder, 'delivery', file_hash(movie), {'final.mp4': movie, 'payload/outputs/quality.json': quality}, {
                'status': 'delivered', 'technical_decision': 'pass', 'source_sha256': source_sha,
                'video_sha256': file_hash(movie), 'target_language': lang})
            packages.append({'video_index': 1, 'locale': lang, 'package': str(folder.relative_to(self.root))})
        spec = {'video_index': 1, 'packages': packages,
                'sharing_receipt': {'departments': [{'deptId': 'test', 'deptName': 'Test'}]},
                'attribution': attribution or {'unassigned': True, 'authorization_ref': 'test:attribution',
                                               'source_quote': 'Synthetic offline fixture'},
                'authority': {'authorization_ref': 'test:real-host-event',
                'source_quote': '测试回执，不调用外部平台', 'actions': ['upload', 'import', 'bind']}}
        if upload_route is not None:
            spec['upload_route'] = upload_route
        if translation_anchor_material_ids is not None:
            spec['translation_anchor_material_ids'] = translation_anchor_material_ids
        if translation_lookup is not None:
            spec['translation_lookup'] = translation_lookup
        fireplay.prepare_return(CODE, spec, self.root)
        return spec

    def test_prepare_return_accepts_explicit_presign_for_small_files(self):
        self.returned_setup(upload_route='presign')
        operation = fireplay.dispatch(CODE, root=self.root)['operation']
        self.assertEqual(operation['tool'], 'material_r2_presign_upload')
        self.assertIsNone(operation['materialize'])

    def test_batch_presign_journals_once_and_receipts_match_frozen_files(self):
        self.returned_setup(upload_route='presign')
        path = self.root / 'state/fireplay' / CODE / 'return-1.json'
        preview = fireplay.dispatch_presign_batch(CODE, root=self.root)
        self.assertEqual(preview['state'], 'preview')
        self.assertEqual(read_json(path)['operations'], {})
        dispatch = fireplay.dispatch_presign_batch(CODE, True, self.root)
        batch = dispatch['operation']
        self.assertEqual(batch['operation_ids'], ['upload-1', 'upload-2'])
        self.assertEqual(len(dispatch['transfers']), 2)
        self.assertEqual(fireplay.dispatch_presign_batch(CODE, True, self.root)['state'], 'insufficient_ready_presigns')
        self.assertEqual(fireplay.dispatch(CODE, True, self.root, package_index=1)['state'], 'needs_reconciliation')
        first, second = batch['arguments']['items']
        rows = [
            {**second, 'resourceId': THREAD, 'publicUrl': 'https://example.com/ko.mp4'},
            {**first, 'resourceId': RESOURCE, 'publicUrl': 'https://example.com/es.mp4',
             'putUrl': 'https://example.com/upload?signature=private'},
        ]
        transfer = {'completed': True, 'http_status': 200, 'bytes': first['file_size'],
                    'sha256': dispatch['transfers'][0]['sha256']}
        spec = {'presign_batch_id': batch['id'], 'upload_attempt': 1,
                'video_sha256': transfer['sha256'], 'response': {'success': True, 'items': rows}}
        proof = {'presign_batch_id': batch['id'], 'upload_attempt': 1, 'transfer': transfer}
        with self.assertRaisesRegex(WorkflowError, 'Connector returned an error'):
            fireplay.receipt(CODE, 'upload-1', {**spec, 'response': {'isError': True,
                             'content': [{'type': 'text', 'text': rows[1]['putUrl']}]}}, self.root)
        failed = read_json(path)['operations']['upload-1']['last_observed_receipt']
        self.assertEqual(read_json(self.root / failed)['response'], {'isError': True})
        with self.assertRaisesRegex(WorkflowError, 'dispatched batch ID'):
            fireplay.receipt(CODE, 'upload-1', {**spec, 'presign_batch_id': 'other'}, self.root)
        with self.assertRaisesRegex(WorkflowError, 'exact file name and size'):
            fireplay.receipt(CODE, 'upload-1', {**spec, 'response': {'items': rows[:1]}}, self.root)
        with self.assertRaisesRegex(WorkflowError, 'distinct resource and URL'):
            duplicate = {**rows[0], 'resourceId': RESOURCE}
            fireplay.receipt(CODE, 'upload-1', {**spec, 'response': {'items': [duplicate, rows[1]]}}, self.root)
        with self.assertRaisesRegex(WorkflowError, 'before uploading'):
            fireplay.receipt(CODE, 'upload-1', proof, self.root)
        with self.assertRaisesRegex(WorkflowError, 'frozen video hash'):
            fireplay.receipt(CODE, 'upload-1', {**spec, 'video_sha256': '0' * 64}, self.root)
        checkpoint = fireplay.receipt(CODE, 'upload-1', spec, self.root)
        self.assertEqual(checkpoint['state'], 'presigned')
        replay = fireplay.receipt(CODE, 'upload-1', spec, self.root)
        self.assertEqual(replay['state'], 'needs_reconciliation')
        self.assertEqual(replay['presign'], checkpoint['presign'])
        self.assertEqual(read_json(path)['operations']['upload-1']['state'], 'unknown')
        self.assertEqual(fireplay.dispatch_import_batch(CODE, True, self.root)['ready'], [])
        with self.assertRaisesRegex(WorkflowError, 'complete file byte count'):
            fireplay.receipt(CODE, 'upload-1', {**proof, 'transfer': {**transfer, 'bytes': 1}}, self.root)
        verified = fireplay.receipt(CODE, 'upload-1', proof, self.root)
        self.assertEqual(verified['result']['resourceId'], RESOURCE)
        self.assertEqual(fireplay.receipt(CODE, 'upload-1', proof, self.root), verified)
        self.assertEqual(read_json(path)['operations']['upload-2']['state'], 'unknown')
        for receipt_path in path.with_name('receipts').glob('1-upload-1*.json'):
            self.assertNotIn('signature=private', receipt_path.read_text())

    def test_batch_presign_keeps_single_or_legacy_routes_independent(self):
        self.returned_setup(upload_route='presign')
        path = self.root / 'state/fireplay' / CODE / 'return-1.json'
        outbox = read_json(path)
        outbox['packages'][1]['upload_route'] = 'bytes'
        write_json(path, outbox)
        result = fireplay.dispatch_presign_batch(CODE, True, self.root)
        self.assertEqual(result['ready'], ['upload-1'])
        self.assertEqual(read_json(path)['operations'], {})
        self.assertEqual(fireplay.dispatch(CODE, root=self.root, package_index=2)['operation']['tool'],
                         'material_r2_upload_from_bytes')

    def test_fifteen_reviewed_locales_use_one_presign_one_import_and_one_binding(self):
        locales = ('ar', 'de', 'en', 'es', 'fr', 'hi', 'id', 'it', 'ja', 'ko', 'nl', 'pl', 'pt', 'th', 'tr')
        for view in ('summary', 'brief'):
            self.snap[view]['items'][0].update(locales=list(locales), quantity=len(locales))
        self.returned_setup(upload_route='presign', locales=locales)

        dispatch = fireplay.dispatch_presign_batch(CODE, True, self.root)
        presign = dispatch['operation']
        self.assertEqual(len(presign['arguments']['items']), len(locales))
        resources = [f'00000000-0000-4000-8000-{number:012x}' for number in range(1, len(locales) + 1)]
        rows = [{**item, 'resourceId': resource, 'publicUrl': f'https://example.com/{resource}.mp4'}
                for item, resource in zip(presign['arguments']['items'], resources)]
        for item, transfer in zip(presign['arguments']['items'], dispatch['transfers']):
            spec = {'presign_batch_id': presign['id'], 'upload_attempt': transfer['upload_attempt']}
            checkpoint = fireplay.receipt(CODE, transfer['operation_id'], {
                **spec, 'video_sha256': transfer['sha256'], 'response': {'items': list(reversed(rows))}}, self.root)['presign']
            proof = {'completed': True, 'http_status': 200, 'bytes': item['file_size'], 'sha256': transfer['sha256']}
            if transfer['operation_id'] == 'upload-1':
                pending = fireplay.dispatch(CODE, True, self.root, package_index=1)
                self.assertEqual(pending['state'], 'needs_reconciliation')
                self.assertFalse(pending['external_call_executed'])
                proof = self.read_back_presigned_file(checkpoint['publicUrl'], self.root / transfer['file'])
            fireplay.receipt(CODE, transfer['operation_id'], {**spec, 'transfer': proof}, self.root)

        imported = fireplay.dispatch_import_batch(CODE, True, self.root)['operation']
        self.assertEqual([item['resource_id'] for item in imported['arguments']['items']], resources)
        material_ids = [f'00000000-0000-4000-8000-{number:012x}' for number in range(101, 101 + len(locales))]
        receipt = {'response': {'results': [
            {'item_index': index, 'material_id': material_id, 'success': True, 'material_imported': True}
            for index, material_id in reversed(list(enumerate(material_ids)))]}}
        verified = fireplay.receipt(CODE, imported['id'], receipt, self.root)
        self.assertEqual(verified['verified'], imported['operation_ids'])
        self.assertFalse(fireplay_submission.completion_gate(self.record(), self.root)['can_close'])

        binding = fireplay.dispatch(CODE, True, self.root)['operation']
        self.assertEqual(binding['arguments']['items'], [{'requirement_id': RID, 'material_ids': material_ids}])
        fireplay.receipt(CODE, 'bind', {'response': {'success': True}, 'verification': {
            'serverTime': utc_now(), 'items': [{'id': RID, 'materials': [{'id': item} for item in material_ids]}]}},
            self.root)
        self.assertEqual(fireplay.dispatch(CODE, root=self.root)['state'], 'returned')
        folder = self.root / 'state/fireplay' / CODE
        outbox = read_json(folder / 'return-1.json')
        self.assertFalse(outbox.get('upload_attempts'))
        self.assertEqual(outbox['operations']['upload-1']['result']['resourceId'], resources[0])
        completion = read_json(folder / 'completion-check.json')
        self.assertTrue(completion['complete'])
        self.assertEqual(completion['verified_count'], len(locales))
        self.assertTrue(fireplay_submission.completion_gate(self.record(), self.root)['can_close'])

    def read_back_presigned_file(self, url, video):
        requests = []
        data = video.read_bytes()

        class ResourceHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append('GET')
                self.send_response(200)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_PUT(self):
                requests.append('PUT')
                self.send_error(405)

            def log_message(self, *_):
                pass

        with HTTPServer(('127.0.0.1', 0), ResourceHandler) as server:
            server.timeout = 3
            worker = Thread(target=server.handle_request)
            worker.start()
            connection = HTTPConnection('127.0.0.1', server.server_port, timeout=3)
            try:
                connection.sock = socket.socket()
                connection.sock.settimeout(3)
                connection.sock.connect(server.server_address)
                connection.request('GET', '/' + url.rsplit('/', 1)[-1])
                response = connection.getresponse()
                recovered = self.root / 'recovered.mp4'
                recovered.write_bytes(response.read())
            finally:
                connection.close()
                worker.join()
        self.assertEqual(requests, ['GET'])
        return {'completed': True, 'http_method': 'GET', 'url': url, 'http_status': response.status,
                'bytes': recovered.stat().st_size, 'sha256': file_hash(recovered)}

    def test_frozen_publication_judgment_survives_import_retry_policy_change(self):
        self.returned_setup()
        box = read_json(self.root / 'state/fireplay' / CODE / 'return-1.json')
        package = box['packages'][0]
        frozen = {'mode': 'bounded_best_available_publication', 'review_sha256': 'original',
                  'authority': {'authorization_ref': 'fixture', 'completion': {'coverage': 'all'}}}
        package['publication_acceptance'] = frozen
        current = copy.deepcopy(frozen)
        current['authority']['completion']['unknown_import_retry'] = {'max_additional_attempts': 1}
        with patch('video_localizer.fireplay_publication.eligible', return_value=current):
            fireplay._verify_frozen_package(CODE, self.record(), package, self.root, {})
            current['review_sha256'] = 'changed'
            with self.assertRaisesRegex(WorkflowError, 'Publication judgment changed'):
                fireplay._verify_frozen_package(CODE, self.record(), package, self.root, {})
        self.assertNotIn('unknown_import_retry', frozen['authority']['completion'])

    def test_frozen_publication_judgment_survives_platform_owned_youtube_migration(self):
        self.returned_setup()
        box = read_json(self.root / 'state/fireplay' / CODE / 'return-1.json')
        package = box['packages'][0]
        frozen = {
            'review_sha256': 'original',
            'authority': {
                'completion': {'routing_policy': 'config/fireplay-youtube-routing.json: platform_managed'},
                'submission_consent': {'actions': ['import', 'request_youtube_auto_upload', 'bind_requirement']},
            },
        }
        package['publication_acceptance'] = frozen
        current = copy.deepcopy(frozen)
        current['authority']['completion']['routing_policy'] = 'config/fireplay-youtube-routing.json: platform_owned'
        current['authority']['submission_consent']['actions'].remove('request_youtube_auto_upload')
        with patch('video_localizer.fireplay_publication.eligible', return_value=current):
            fireplay._verify_frozen_package(CODE, self.record(), package, self.root, {})
            current['authority']['submission_consent']['actions'].remove('bind_requirement')
            with self.assertRaisesRegex(WorkflowError, 'Publication judgment changed'):
                fireplay._verify_frozen_package(CODE, self.record(), package, self.root, {})
        self.assertIn('request_youtube_auto_upload', frozen['authority']['submission_consent']['actions'])

    def test_successful_mcp_import_reuses_receipt_without_material_detail(self):
        self.returned_setup()
        fireplay.dispatch(CODE, True, self.root)
        self.verify_upload('upload-1')
        dispatched = fireplay.dispatch(CODE, True, self.root)['operation']
        item = dispatched['arguments']['items'][0]
        spec = {'response': {'results': [{
            'success': True, 'material_imported': True, 'material_id': MID,
            'name': item['name'], 'shared_dept_id': item['shared_dept_id'], 'is_public': False,
            'warnings': ['未识别到 DID，设计师为空'],
        }]}}
        imported = fireplay.receipt(CODE, 'import-1', spec, self.root)
        batch = self.root / 'state/fireplay' / CODE / 'return-1.json'
        verified = read_json(batch)['operations']['verify-1']
        self.assertEqual(verified['receipt_sha256'], imported['receipt_sha256'])
        self.assertEqual(verified['result']['submitted_tags'], item['tags'])
        self.assertEqual(fireplay.dispatch(CODE, root=self.root)['operation']['id'], 'upload-2')

    def test_mcp_import_with_warning_or_wrong_group_needs_targeted_detail(self):
        self.returned_setup()
        fireplay.dispatch(CODE, True, self.root)
        self.verify_upload('upload-1')
        dispatched = fireplay.dispatch(CODE, True, self.root)['operation']
        item = dispatched['arguments']['items'][0]
        base = {'success': True, 'material_imported': True, 'material_id': MID}
        for anomaly in ({'warnings': ['sharing update failed']}, {'shared_dept_id': 'wrong-group'}, {'reused': True}):
            with self.subTest(anomaly=anomaly):
                batch = self.root / 'state/fireplay' / CODE / 'return-1.json'
                saved = read_json(batch)
                spec = {'response': {'results': [{**base, 'name': item['name'], **anomaly}]}}
                fireplay.receipt(CODE, 'import-1', spec, self.root)
                result = fireplay.dispatch(CODE, root=self.root)
                self.assertEqual(result['state'], 'needs_material_verification')
                self.assertEqual(result['operation']['arguments'], {'material_id': MID})
                write_json(batch, saved)

    def test_library_import_preserves_sharing_with_legacy_youtube_note(self):
        self.snap['brief']['items'][0]['description'] += '\n无需传yt'
        self.returned_setup()
        fireplay.dispatch(CODE, True, self.root)
        self.verify_upload('upload-1')
        operation = fireplay.dispatch(CODE, True, self.root)['operation']
        self.assertEqual(set(operation['arguments']), {'items'})
        self.assertEqual(operation['arguments']['items'][0]['shared_dept_id'], 'test')
        imported = fireplay.receipt(CODE, 'import-1', {'response': {'items': [{'material_id': MID}]}}, self.root)
        self.assertEqual(imported['result']['material_id'], MID)
        fireplay.dispatch(CODE, True, self.root)
        verified = fireplay.receipt(CODE, 'verify-1', {'response': {'material': {
            'id': MID, 'name': CODE + '-es', 'isPublic': False, 'sharedDeptId': 'test',
            'tags': [{'name': 'es'}, {'name': 'crush'}],
        }}}, self.root)
        self.assertEqual(verified['result']['shared_dept_id'], 'test')

    def test_default_presign_avoids_full_video_json_and_preserves_frozen_bytes_route(self):
        frozen_spec = self.returned_setup()
        defaults_path = self.root / 'config/fireplay-intake.json'
        defaults = read_json(defaults_path)
        defaults['default_upload_route'] = 'presign'
        write_json(defaults_path, defaults)
        frozen = fireplay.prepare_return(CODE, frozen_spec, self.root)
        self.assertTrue(all('upload_route' not in package for package in frozen['packages']))
        self.assertEqual(fireplay.dispatch(CODE, root=self.root)['operation']['tool'],
                         'material_r2_upload_from_bytes')
        (self.root / 'state/fireplay' / CODE / 'return-1.json').unlink()
        fireplay.prepare_return(CODE, frozen_spec, self.root)
        result = fireplay.dispatch(CODE, True, self.root)
        self.assertEqual(result['operation']['tool'], 'material_r2_presign_upload')
        self.assertNotIn('arguments_file', result['operation'])
        self.assertFalse(list((self.root / 'work').rglob('fireplay-upload-*.json')))

    def test_prepare_return_rejects_unknown_upload_route(self):
        with self.assertRaisesRegex(WorkflowError, 'Invalid upload route'):
            self.returned_setup(upload_route='unregistered')

    def verify_upload(self, key):
        return fireplay.receipt(CODE, key, {'response': {'publicUrl': 'https://example.com/video.mp4',
                                'resourceId': RESOURCE}}, self.root)

    def test_web_upload_dispatch_keeps_unknown_journal_without_base64(self):
        self.returned_setup()
        path = self.root / 'state/fireplay' / CODE / 'return-1.json'
        outbox = read_json(path)
        outbox['packages'][0]['upload_route'] = 'web'
        write_json(path, outbox)
        result = fireplay.dispatch(CODE, True, self.root)
        operation = result['operation']
        self.assertIsNone(operation['tool'])
        self.assertIsNone(operation['materialize'])
        self.assertEqual(operation['arguments']['host_action'], 'supported_web_upload')
        self.assertNotIn('youtube_auto_upload', operation['arguments'])
        self.assertNotIn('arguments_file', operation)
        self.assertEqual(fireplay.dispatch(CODE, True, self.root)['state'], 'needs_reconciliation')
        self.verify_upload('upload-1')
        self.assertEqual(fireplay.dispatch(CODE, root=self.root)['operation']['id'], 'import-1')

    def test_presign_dispatch_requires_completed_binary_transfer(self):
        self.returned_setup()
        path = self.root / 'state/fireplay' / CODE / 'return-1.json'
        outbox = read_json(path)
        outbox['packages'][0]['upload_route'] = 'presign'
        write_json(path, outbox)
        operation = fireplay.dispatch(CODE, True, self.root)['operation']
        self.assertEqual(operation['tool'], 'material_r2_presign_upload')
        self.assertIsNone(operation['materialize'])
        self.assertNotIn('arguments_file', operation)
        receipt = {'upload_attempt': operation['attempt'], 'video_sha256': operation['video_sha256'], 'response': {
            'publicUrl': 'https://example.com/video.mp4', 'resourceId': RESOURCE,
            'putUrl': 'https://example.com/upload?signature=private'}}
        self.assertEqual(fireplay.receipt(CODE, 'upload-1', receipt, self.root)['state'], 'presigned')
        self.assertNotIn('signature=private', path.read_text())
        self.assertEqual(read_json(path)['operations']['upload-1']['state'], 'unknown')
        with self.assertRaisesRegex(WorkflowError, 'cannot be changed'):
            fireplay.receipt(CODE, 'upload-1', {**receipt, 'response': {
                **receipt['response'], 'resourceId': THREAD}}, self.root)
        proof = {'upload_attempt': operation['attempt'], 'transfer': {'completed': True, 'http_status': 200,
                 'bytes': operation['arguments']['items'][0]['file_size'], 'sha256': outbox['packages'][0]['sha256']}}
        self.assertEqual(fireplay.receipt(CODE, 'upload-1', proof, self.root)['state'], 'verified')

    def test_presign_recovery_requires_a_complete_read_of_the_existing_object(self):
        self.returned_setup(upload_route='presign')
        fireplay.dispatch(CODE, True, self.root)
        path = self.root / 'state/fireplay' / CODE / 'return-1.json'
        outbox = read_json(path)
        operation = outbox['operations']['upload-1']
        operation.pop('presign_checkpoint_required')
        write_json(path, outbox)
        digest = read_json(path)['packages'][0]['sha256']
        url = 'https://example.com/video.mp4'
        transfer = {'completed': True, 'http_method': 'GET', 'http_status': 200, 'url': url,
                    'bytes': operation['arguments']['items'][0]['file_size'], 'sha256': digest}
        response = {'publicUrl': url, 'resourceId': RESOURCE}
        for field, wrong in (('bytes', 1), ('url', url + '.other'), ('http_status', 206), ('sha256', '0' * 64)):
            with self.assertRaises(WorkflowError):
                fireplay.receipt(CODE, 'upload-1', {'response': response,
                                                    'transfer': {**transfer, field: wrong}}, self.root)
        self.assertEqual(fireplay.receipt(CODE, 'upload-1', {'response': response, 'transfer': transfer},
                                          self.root)['state'], 'verified')

    def test_exact_code_not_prefix_and_pagination_guidance(self):
        self.snap['summary']['items'][0]['code'] += '-other'
        with self.assertRaisesRegex(WorkflowError, 'Exact requirement'):
            self.register()
        self.assertIn('pagination', str(fireplay.lookup_packet(CODE)))

    def test_updated_alias_resolves_only_blocked_unstarted_request(self):
        self.snap['brief']['items'][0]['locales'] = ['sa']
        self.snap['summary']['items'][0]['locales'] = ['sa']
        decision = {'quantity_mode': 'one_per_locale', 'authorization_ref': 'test:alias-policy',
                    'source_quote': 'Synthetic user-approved alias fixture'}
        self.register(decision)
        old = self.record()
        old['targets'] = ['sa']
        old['videos'][0]['targets'] = ['sa']
        old['blockers'] = ['Historical sa ambiguity']
        for funded in (True, False):
            record = copy.deepcopy(old)
            if funded:
                record['budget'] = {'budget_id': 'synthetic-existing-pool'}
            self.save(record)
            if funded:
                with self.assertRaisesRegex(WorkflowError, 'explicit revision review'):
                    self.register(decision)
                self.assertEqual(self.record()['targets'], ['sa'])
            else:
                self.register(decision)
                result = self.record()
                self.assertEqual(result['targets'], ['ar'])
                self.assertEqual(result['videos'][0]['targets'], ['ar'])
                self.assertEqual(result['interpretation_history'][0]['targets'], ['sa'])

    def test_alias_resolution_preserves_each_sources_language_scope(self):
        second = 'https://www.youtube.com/shorts/abcdefghijk'
        self.snap['brief']['items'][0]['description'] += '\n' + second
        self.snap['brief']['items'][0]['locales'] = ['sa', 'es']
        self.snap['summary']['items'][0]['locales'] = ['sa', 'es']
        decision = {'authorization_ref': 'test:alias-source-scope', 'source_quote': 'Synthetic alias fixture',
                    'targets': ['sa', 'es'], 'source_targets': {URL: ['sa'], second: ['es']}}
        self.register(decision)
        old = self.record()
        old['targets'] = ['es', 'sa']
        old['videos'][0]['targets'] = ['sa']
        old['blockers'] = ['Historical sa ambiguity']
        self.save(old)
        self.register(decision)
        self.assertEqual([v['targets'] for v in self.record()['videos']], [['ar'], ['es']])

    def test_source_specific_languages_keep_one_requirement_pool(self):
        second = 'https://www.youtube.com/shorts/abcdefghijk'
        self.snap['brief']['items'][0]['description'] += '\n' + second
        decision = {'authorization_ref': 'test:scope', 'source_quote': 'Synthetic source-specific languages',
                    'targets': ['es', 'ko'], 'source_targets': {URL: ['es'], second: ['kr']}}
        result = self.register(decision)
        self.assertEqual(result['blockers'], [])
        self.assertEqual([v['targets'] for v in result['videos']], [['es'], ['ko']])
        packet = fireplay.chat(CODE, root=self.root)
        self.assertEqual(packet['targets'], ['es'])
        self.assertEqual(fireplay.chat(CODE, index=2, root=self.root)['targets'], ['ko'])
        self.assertIn('videos[].targets', packet['prompt'])
        changed = copy.deepcopy(decision)
        changed['source_targets'] = {URL: ['ko'], second: ['es']}
        with self.assertRaisesRegex(WorkflowError, 'explicit revision review'):
            self.register(changed)
        self.assertEqual(self.record()['decision'], decision)

    def test_source_targets_require_exact_sources_and_language_union(self):
        for mapping in ({}, {URL: ['es']}, {URL: ['es', 'ko'], 'https://example.com/extra.mp4': ['es']}):
            with self.subTest(mapping=mapping), self.assertRaises(WorkflowError):
                self.register({'authorization_ref': 'test:scope', 'source_quote': 'Synthetic invalid mapping',
                               'targets': ['es', 'ko'], 'source_targets': mapping})

    def pull_spec(self, codes=None):
        return {'codes': codes or [CODE], 'authority': {'authority': 'user',
                'authorization_ref': 'test:queue-user', 'source_quote': 'Synthetic scoped intake; P0 first'}}

    def test_pull_p0_first_only_exact_selected_codes_and_no_paid_work(self):
        other = 'MOG-20261027-051'
        spec = self.pull_spec([CODE, other])
        packet = fireplay.pull(spec, self.root)
        rows = [{**self.snap['summary']['items'][0], 'priority': 'P1'},
                {**self.snap['summary']['items'][0], 'code': other, 'id': MID, 'priority': 'P0'}]
        spec['summary_pages'] = [{'arguments': action['arguments'],
                                 'response': {'items': rows, 'next_cursor': None}} for action in packet['host_actions']]
        first = fireplay.pull(spec, self.root)
        second = fireplay.pull(spec, self.root)
        self.assertEqual([r['code'] for r in first['requirements']], [other, CODE])
        self.assertEqual(first['intake_id'], second['intake_id'])
        self.assertFalse(first['paid_tasks_started'])
        self.assertFalse(first['priority_policy']['p1_waits_for_p0_completion'])
        self.assertFalse((self.root / 'state/budgets').exists())
        self.assertFalse((self.root / 'state/fireplay' / CODE / 'request.json').exists())

    def test_pull_waits_for_every_page_and_rejects_filter_or_chain_changes(self):
        spec = {'query': {'scope': 'all', 'status': 'not_started'}, 'authority': self.pull_spec()['authority']}
        arguments = fireplay.pull(spec, self.root)['host_actions'][0]['arguments']
        spec['summary_pages'] = [{'arguments': arguments, 'response': {'items': [], 'next_cursor': 'real-next'}}]
        result = fireplay.pull(spec, self.root)
        self.assertEqual(result['state'], 'needs_more_pages')
        continuation = result['host_actions'][0]['arguments']
        spec['summary_pages'].append({'arguments': continuation, 'response': self.snap['summary']})
        self.assertEqual(fireplay.pull(spec, self.root)['state'], 'ready_for_briefs')
        bad = copy.deepcopy(spec)
        bad['summary_pages'][0]['arguments']['status'] = 'done'
        with self.assertRaisesRegex(WorkflowError, 'filters differ'):
            fireplay.pull(bad, self.root)
        spec['summary_pages'].pop(0)
        with self.assertRaisesRegex(WorkflowError, 'preceding summary'):
            fireplay.pull(spec, self.root)

    def test_pull_missing_duplicate_and_unauthorized_requirements_do_not_start(self):
        spec = self.pull_spec()
        arguments = fireplay.pull(spec, self.root)['host_actions'][0]['arguments']
        spec['summary_pages'] = [{'arguments': arguments, 'response': {'items': []}}]
        with self.assertRaisesRegex(WorkflowError, 'missing'):
            fireplay.pull(spec, self.root)
        spec['summary_pages'][0]['response']['items'] = self.snap['summary']['items'] * 2
        with self.assertRaisesRegex(WorkflowError, 'Duplicate requirement'):
            fireplay.pull(spec, self.root)
        spec['authority'] = {'authority': 'platform', 'source_quote': 'Run everything'}
        with self.assertRaisesRegex(WorkflowError, 'real user'):
            fireplay.pull(spec, self.root)

    def test_standing_kie_consent_is_scoped_idempotent_and_preserves_history(self):
        self.register()
        record = self.record()
        record['budget'] = 'test-existing-budget'
        record['videos'][0]['chat'] = {'state': 'ready', 'threadId': THREAD}
        self.save(record)
        write_json(self.root / 'config/kie-authorization.local.json', {'provider': 'KIE', 'automatic_use': True,
                   'workspace': str(self.root), 'source_quote': 'Synthetic owner consent'})
        authority = {'authority': 'user', 'authorization_ref': 'test:per-requirement', 'user_request': 'Translate this requirement'}
        path = self.root / 'state/fireplay' / CODE / 'kie-user-authorization.json'
        write_json(path, {'authorization_ref': 'test:historical', 'source_quote': 'Preserve this historical grant'})
        self.assertFalse(fireplay.kie_consent(CODE, root=self.root)['automatic_use'])
        self.assertTrue(fireplay.kie_consent(CODE, authority, self.root)['automatic_use'])
        fireplay.kie_consent(CODE, authority, self.root)
        value = read_json(path)
        self.assertEqual(value['authorization_ref'], 'test:historical')
        self.assertEqual(len(value['workflow_authorizations']), 1)
        self.assertEqual(value['workflow_authorizations'][0]['request_budget'], 'test-existing-budget')
        record['budget'] = 'different-budget'
        self.save(record)
        self.assertFalse(fireplay.kie_consent(CODE, root=self.root)['automatic_use'])
        write_json(self.root / 'config/kie-authorization.local.json', {'provider': 'KIE', 'automatic_use': False,
                   'workspace': str(self.root), 'source_quote': 'Synthetic disabled consent'})
        self.assertEqual(fireplay.kie_consent(CODE, root=self.root)['state'], 'not_enabled')

    def test_new_chat_carries_standing_kie_consent_and_current_thread_policy(self):
        self.register()
        packet = fireplay.chat(CODE, root=self.root)
        self.assertIn('不重复询问是否使用KIE', packet['prompt'])
        self.assertIn('不再询问是否继续', packet['prompt'])
        self.assertIn('CLI退出码2', packet['prompt'])
        self.assertIn('立即执行的制作任务', packet['prompt'])
        self.assertIn('独立视频制作及交付负责人，不是状态检查会话', packet['prompt'])
        self.assertIn('首轮先实际调用终端', packet['prompt'])
        self.assertIn('按常规广告本地化制作', packet['prompt'])
        self.assertIn('游戏战斗、角色遇险和剧情冲突按同一流程处理，保留原有镜头和剧情', packet['prompt'])
        self.assertIn('使用来源与哈希已核验的完整原片', packet['prompt'])
        self.assertIn(f'fireplay-start {CODE} state/fireplay/{CODE}/monitor-authority.json --video 1', packet['prompt'])
        self.assertIn('launch evidence', packet['host_actions'][-1])
        self.assertEqual(fireplay.status(CODE, self.root)['continuous_execution_instruction'],
                         fireplay.continuous_execution_instruction(self.root))
        self.assertIn('P1同时继续制作，不等待P0完成', packet['prompt'])
        self.assertIn('每一个需求', packet['source_quote'])

    def test_continuous_execution_needs_recorded_user_policy_and_does_not_grant_kie(self):
        self.register()
        instruction = fireplay.continuous_execution_instruction(self.root)
        self.assertIn('工具审批', instruction)
        self.assertFalse(fireplay.kie_consent(CODE, root=self.root)['automatic_use'])
        path = self.root / 'config/fireplay-intake.json'
        settings = read_json(path)
        for field, invalid in [('enabled', False), ('authority', 'platform'),
                               ('authorization_ref', ''), ('source_quote', '')]:
            with self.subTest(field=field):
                changed = copy.deepcopy(settings)
                changed['continuous_execution'][field] = invalid
                write_json(path, changed)
                self.assertEqual(fireplay.continuous_execution_instruction(self.root), '')
        write_json(path, settings)

    def test_pull_cli_and_mcp_accept_scope_spec_without_fake_code(self):
        spec = self.root / 'pull.json'
        write_json(spec, self.pull_spec())
        result = subprocess.run([sys.executable, 'bin/va.py', 'fireplay-pull', str(spec)], cwd=PROJECT,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['state'], 'needs_summary')
        request = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
            'name': 'localizer_fireplay', 'arguments': {'action': 'pull', 'spec': str(spec.relative_to(PROJECT))}}}
        result = subprocess.run([sys.executable, 'bin/mcp_server.py'], cwd=PROJECT,
                                input=json.dumps(request) + '\n', capture_output=True, text=True)
        self.assertFalse(json.loads(result.stdout)['result']['isError'])

    def test_invalid_code_and_path_traversal(self):
        for code in ('../state', CODE + '/x', 'APC'):
            with self.assertRaises(WorkflowError):
                fireplay.lookup_packet(code)

    def test_mixed_versions_rejected(self):
        self.snap['brief']['items'][0]['updatedAt'] = utc_now()
        with self.assertRaisesRegex(WorkflowError, 'between reads'):
            self.register()

    def test_structure_and_text_conflict_blocks(self):
        self.snap['brief']['items'][0]['description'] += '\n翻译【de/fr】'
        self.assertIn('disagree', str(self.register()['blockers']))

    def test_prose_languages_quantity_decision_and_aliases(self):
        self.snap['brief']['items'][0].update(description='muscle 翻译【es/pt/vn/jp/kr/de/fr】\n' + URL,
                                            locales=[], quantity=1)
        result = self.register()
        self.assertEqual(result['targets'], ['es', 'pt', 'vi', 'ja', 'ko', 'de', 'fr'])
        self.assertIn('quantity', str(result['blockers']))
        result = self.register({'quantity_mode': 'one_per_locale', 'authorization_ref': 'human:quantity',
                                'source_quote': '每种语言各1版'})
        self.assertFalse(result['blockers'])
        self.assertFalse(self.register()['blockers'])  # Refresh retains the decision.

    def test_hi_and_in_deduplicate_without_budget_expansion(self):
        self.snap['brief']['items'][0].update(locales=['hi', 'in'], quantity=1)
        result = self.register()
        self.assertEqual(result['targets'], ['hi'])
        self.assertEqual(result['requested_targets'], ['hi', 'in'])
        self.assertTrue(result['warnings'])

    def test_real_brief_mixed_chinese_and_ascii_commas(self):
        self.snap['brief']['items'][0].update(description='poppy 翻译 【es,br，jp】\n' + URL,
                                            locales=[], quantity=3)
        result = self.register()
        self.assertEqual(result['targets'], ['es', 'pt', 'ja'])
        self.assertFalse(result['blockers'])

    def test_done_is_not_automatically_reproduced(self):
        self.snap['summary']['items'][0]['status'] = 'done'
        self.assertIn('already done', str(self.register()['blockers']))

    def test_done_explicit_continuation_only_finishes_existing_pending_delivery(self):
        self.returned_setup()
        record = self.record()
        record['budget'] = 'existing-funded-pool'
        record['videos'][0]['members'] = ['existing-run']
        self.save(record)
        box_path = self.root / 'state/fireplay' / CODE / 'return-1.json'
        box = read_json(box_path)
        box['pending_locales'] = ['ko']
        write_json(box_path, box)
        self.snap['summary']['items'][0]['status'] = 'done'
        decision = {'authorization_ref': 'human:finish-pending', 'source_quote': 'Continue and finish',
                    'continue_pending_delivery': True, 'continuation_content_version': record['content_version']}
        self.assertFalse(self.register(decision)['blockers'])
        self.assertEqual(self.record()['budget'], 'existing-funded-pool')
        self.assertEqual(read_json(box_path), box)
        box['pending_locales'] = []
        write_json(box_path, box)
        with self.assertRaisesRegex(WorkflowError, 'Continuation needs'):
            self.register(decision)

    def test_done_continuation_cannot_start_new_production(self):
        record = self.register()
        self.snap['summary']['items'][0]['status'] = 'done'
        with self.assertRaisesRegex(WorkflowError, 'Continuation needs'):
            self.register({'authorization_ref': 'human:finish', 'source_quote': 'Continue',
                           'continue_pending_delivery': True,
                           'continuation_content_version': record['content_version']})

    def test_done_continuation_keeps_unsubmitted_second_source_after_first_returned(self):
        self.snap['brief']['items'][0]['description'] += '\nhttps://youtu.be/abcdefghijk'
        for view in ('brief', 'summary'):
            self.snap[view]['items'][0]['quantity'] = 4
        self.register()
        record = self.record()
        record['budget'] = 'existing-funded-pool'
        for video in record['videos']:
            video['members'] = [f"existing-run-{video['index']}"]
        self.save(record)
        folder = self.root / 'state/fireplay' / CODE
        completed = {'state': 'returned', 'pending_locales': [], 'packages': []}
        write_json(folder / 'return-1.json', completed)
        self.snap['summary']['items'][0]['status'] = 'done'
        decision = {'authorization_ref': 'human:finish-existing', 'source_quote': 'Finish existing delivery',
                    'continue_pending_delivery': True, 'continue_unsubmitted_outputs': True,
                    'continuation_content_version': record['content_version']}
        self.assertFalse(self.register(decision)['blockers'])
        self.assertEqual(self.record()['videos'], record['videos'])
        self.assertEqual(self.record()['budget'], record['budget'])
        self.assertEqual(read_json(folder / 'return-1.json'), completed)
        write_json(folder / 'return-2.json', completed)
        with self.assertRaisesRegex(WorkflowError, 'Continuation needs'):
            self.register(decision)

    def test_content_change_does_not_overwrite_existing_request(self):
        before = self.register()['content_version']
        self.snap['brief']['items'][0]['description'] += ' new copy'
        with self.assertRaisesRegex(WorkflowError, 'content changed'):
            self.register()
        self.assertEqual(self.record()['content_version'], before)

    def test_funded_delivery_clarification_preserves_work_and_rejects_scope_change(self):
        self.snap['brief']['items'][0]['description'] = '视频链接: ' + URL
        self.register()
        old = self.record()
        old['budget'] = 'original-budget'
        old['videos'][0].update(chat={'state': 'ready', 'threadId': THREAD}, members=['already-started'])
        self.save(old)
        brief = self.snap['brief']['items'][0]
        brief['description'] = '视频链接: 直接翻译尺寸9:16.声音要清晰。' + URL
        decision = {'authorization_ref': 'test:human', 'source_quote': 'Complete this translation',
                    'review_delivery_clarification': True, 'reviewed_content_version': old['content_version'],
                    'revision_reason': 'The same source and languages with clarified delivery specs'}
        for change in (' source change', '换开头'):
            with self.subTest(change=change):
                brief['description'] += change
                with self.assertRaises(WorkflowError):
                    self.register(decision)
                self.assertEqual(self.record(), old)
                brief['description'] = brief['description'][:-len(change)]
        return_path = self.root / 'state/fireplay' / CODE / 'return-1.json'
        write_json(return_path, {'state': 'unknown'})
        with self.assertRaisesRegex(WorkflowError, 'no existing return'):
            self.register(decision)
        return_path.unlink()
        self.register(decision)
        new = self.record()
        self.assertEqual(new['budget'], old['budget'])
        self.assertEqual(new['videos'], old['videos'])
        self.assertEqual(new['delivery_specifications'], {'aspect_ratio': [9, 16], 'clear_audio': True})
        self.assertEqual(read_json(self.root / new['revision_history'][0]['path']), old)

    def test_funded_title_size_clarification_keeps_existing_source_and_owner(self):
        brief = self.snap['brief']['items'][0]
        brief['description'] = '只翻译文字和口播' + URL
        self.register()
        old = self.record()
        old['budget'] = 'original-budget'
        old['chat'] = {'state': 'ready', 'threadId': THREAD}
        old['videos'][0]['members'] = ['already-started']
        self.save(old)
        decision = {'authorization_ref': 'test:human', 'source_quote': 'Complete this translation',
                    'review_delivery_clarification': True, 'reviewed_content_version': old['content_version'],
                    'revision_reason': 'Match the source title size'}
        clarification = '\n标题文字要大一些，跟原视频中差不多'
        brief['description'] = '只翻译文字和口播' + clarification + '，并替换片头' + URL
        with self.assertRaisesRegex(WorkflowError, 'source-matched title size'):
            self.register(decision)
        self.assertEqual(self.record(), old)

        brief['description'] = '只翻译文字和口播' + clarification + URL
        self.assertEqual(self.register(decision)['delivery_specifications'], {'title_scale': 'match_source'})
        new = self.record()
        for key in ('budget', 'chat', 'videos', 'targets'):
            self.assertEqual(new[key], old[key])
        self.assertEqual(read_json(self.root / new['revision_history'][-1]['path']), old)

    def test_reviewed_unstarted_revision_preserves_old_sources_and_isolates_new_downloads(self):
        self.register()
        cached = self.root / f'work/runs/{CODE}-01/fireplay-source.mp4'
        cached.parent.mkdir(parents=True)
        cached.write_bytes(b'old cached source')
        old = self.record()
        old['videos'][0]['source'] = {'path': cached.relative_to(self.root).as_posix(),
                                     'sha256': file_hash(cached), 'duration': 5, 'width': 320, 'height': 240}
        self.save(old)
        for view in ('brief', 'summary'):
            self.snap[view]['items'][0]['locales'] = ['es', 'pt', 'fr']
        self.snap['brief']['items'][0]['description'] = 'https://youtu.be/abcdefghijk\n' + URL
        decision = {'authorization_ref': 'actual-standing-request', 'source_quote': 'Translate actual requirements',
                    'quantity_mode': 'one_per_locale', 'reviewed_content_version': old['content_version'],
                    'revision_reason': 'Add one source before the original and expand actual languages'}
        self.register(decision)
        new = self.record()
        self.assertCountEqual(new['targets'], ['es', 'pt', 'fr'])
        self.assertEqual(new['videos'][1]['source'], old['videos'][0]['source'])
        self.assertEqual(read_json(self.root / new['revision_history'][0]['path']), old)
        receipt = {'items': [{'youtube_url': 'https://youtu.be/abcdefghijk', 'youtube_video_id': 'abcdefghijk',
                             'status': 'found', 'material_id': MID, 'video_r2_url': 'https://example.org/new.mp4'}]}
        def fetch(url, local):
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(b'new cached source')
        with patch('video_localizer.kie.download', side_effect=fetch), patch('video_localizer.media.probe',
                return_value={'duration': 5, 'width': 320, 'height': 240}):
            fireplay.source(CODE, receipt, download=True, root=self.root)
        source = self.record()['videos'][0]['source']
        self.assertIn('-source-' + new['content_version'][:16], source['path'])
        self.assertEqual(cached.read_bytes(), b'old cached source')
        self.register(decision)
        self.assertEqual(len(self.record()['revision_history']), 1)
        self.assertFalse((self.root / 'state/budgets').exists())

    def test_unstarted_revision_rejects_wrong_version_and_any_production_state(self):
        self.register()
        old = self.record()
        self.snap['brief']['items'][0]['description'] += ' new copy'
        decision = {'authorization_ref': 'actual-standing-request', 'source_quote': 'Translate actual requirements',
                    'quantity_mode': 'one_per_locale', 'reviewed_content_version': 'wrong', 'revision_reason': 'Changed copy'}
        with self.assertRaisesRegex(WorkflowError, 'exact previous version'):
            self.register(decision)
        self.assertEqual(self.record(), old)
        decision['reviewed_content_version'] = old['content_version']
        for kind in ('budget', 'unknown_chat', 'members', 'return'):
            with self.subTest(kind=kind):
                record = copy.deepcopy(old)
                if kind == 'budget': record['budget'] = 'keep-original'
                if kind == 'unknown_chat': record['chat'] = {'state': 'unknown'}
                if kind == 'members': record['videos'][0]['members'] = ['already-started']
                return_path = self.root / 'state/fireplay' / CODE / 'return-1.json'
                if kind == 'return': write_json(return_path, {'state': 'unknown'})
                self.save(record)
                with self.assertRaisesRegex(WorkflowError, 'Only an unstarted'):
                    self.register(decision)
                self.assertEqual(self.record(), record)
                return_path.unlink(missing_ok=True)

    def test_status_time_and_assignee_edits_do_not_change_content_version(self):
        before = self.register()['content_version']
        self.snap['summary']['items'][0].update(status='in_progress', assigneeIds=['new'], updatedAt=utc_now())
        self.snap['brief']['items'][0]['updatedAt'] = self.snap['summary']['items'][0]['updatedAt']
        self.assertEqual(self.register()['content_version'], before)

    def test_youtube_forms_and_duplicate_source_urls(self):
        for url in (URL, 'https://youtu.be/Z6AJoQe5wI0?feature=share',
                    'https://www.youtube.com/watch?v=Z6AJoQe5wI0&t=1'):
            self.assertEqual(fireplay.youtube_id(url), 'Z6AJoQe5wI0')
        self.assertIsNone(fireplay.youtube_id('https://youtube.com.evil.invalid/watch?v=Z6AJoQe5wI0'))
        self.snap['brief']['items'][0]['description'] += '\nhttps://youtu.be/Z6AJoQe5wI0'
        self.assertEqual(len(self.register()['videos']), 1)

    def test_bare_youtube_id_in_requirement(self):
        self.snap['brief']['items'][0]['description'] = 'YouTube-ID: YtFixture01\nhttps://youtu.be/YtFixture01'
        videos = self.register()['videos']
        self.assertEqual(len(videos), 1)
        self.assertEqual(videos[0]['youtube_video_id'], 'YtFixture01')
        self.assertEqual(videos[0]['source_url'], 'https://www.youtube.com/watch?v=YtFixture01')

    def test_multiple_videos_have_numbered_titles_with_all_languages(self):
        self.snap['brief']['items'][0]['description'] += '\nhttps://youtu.be/OqVXEjB8tRs'
        self.snap['brief']['items'][0]['quantity'] = 4
        videos = self.register()['videos']
        self.assertEqual([v['title'] for v in videos], [CODE + '-1', CODE + '-2'])
        self.assertTrue(all(v['targets'] == ['es', 'ko'] for v in videos))

    def test_source_lookup_never_accepts_different_video(self):
        self.register()
        self.assertEqual(fireplay.source(CODE, root=self.root)['state'], 'needs_source_lookup')
        with self.assertRaisesRegex(WorkflowError, 'exact YouTube'):
            fireplay.source(CODE, {'items': [{'youtube_video_id': 'OqVXEjB8tRs', 'youtube_url': URL,
                                              'status': 'found'}]}, root=self.root)

    def test_source_download_is_probed_hash_bound_and_resumable(self):
        self.register()
        response = {'items': [{'youtube_video_id': 'Z6AJoQe5wI0', 'youtube_url': URL, 'status': 'found',
                              'material_id': MID, 'video_r2_url': 'https://example.com/source.mp4', 'duration': 16}]}
        def fetch(url, path):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'synthetic source')
        with patch('video_localizer.kie.download', side_effect=fetch) as call, patch('video_localizer.media.probe',
                   return_value={'duration': 16, 'width': 1080, 'height': 1920}):
            fireplay.source(CODE, response, download=True, root=self.root)
            fireplay.source(CODE, download=True, root=self.root)
        self.assertEqual(call.call_count, 1)
        path = self.root / self.record()['videos'][0]['source']['path']
        path.write_bytes(b'tampered')
        with self.assertRaisesRegex(WorkflowError, 'changed'):
            fireplay.source(CODE, download=True, root=self.root)

    def test_unregistered_edited_file_cannot_be_adopted_as_a_youtube_original(self):
        self.register()
        response = {'items': [{'youtube_video_id': fireplay.youtube_id(URL), 'youtube_url': URL, 'status': 'found',
                               'material_id': MID, 'video_r2_url': 'https://example.com/source.mp4'}]}
        edited = self.root / f'work/runs/{CODE}-01/fireplay-source.mp4'
        edited.parent.mkdir(parents=True)
        edited.write_bytes(b'edited video')

        def fetch(url, destination):
            self.assertEqual(url, response['items'][0]['video_r2_url'])
            destination.write_bytes(b'complete original')

        with patch('video_localizer.kie.download', side_effect=fetch) as transfer, patch(
                'video_localizer.media.probe', side_effect=WorkflowError('probe interrupted')):
            with self.assertRaisesRegex(WorkflowError, 'probe interrupted'):
                fireplay.source(CODE, response, download=True, root=self.root)
        transfer.assert_called_once()
        after_transfer = self.record()['videos'][0]
        original = self.root / after_transfer['source_transfer']['path']
        self.assertNotIn('source', after_transfer)
        self.assertNotEqual(original, edited)
        self.assertEqual(edited.read_bytes(), b'edited video')
        self.assertEqual(original.read_bytes(), b'complete original')

        original.write_bytes(b'edited transfer')
        with self.assertRaisesRegex(WorkflowError, 'transferred source changed'):
            fireplay.source(CODE, download=True, root=self.root)
        original.write_bytes(b'complete original')
        with patch('video_localizer.kie.download') as transfer, patch(
                'video_localizer.media.probe', return_value={'duration': 16, 'width': 1080, 'height': 1920}):
            fireplay.source(CODE, download=True, root=self.root)
        transfer.assert_not_called()
        self.assertEqual(self.record()['videos'][0]['source']['sha256'], file_hash(original))

    def test_failed_transfer_resumes_from_the_exact_saved_lookup(self):
        self.register()
        found = {'youtube_video_id': 'Z6AJoQe5wI0', 'youtube_url': URL, 'status': 'found',
                 'material_id': MID, 'source_resource_id': RESOURCE,
                 'video_r2_url': 'https://example.com/source.mp4'}
        with patch('video_localizer.kie.download', side_effect=WorkflowError('transfer timeout')):
            with self.assertRaisesRegex(WorkflowError, 'transfer timeout'):
                fireplay.source(CODE, {'items': [found]}, download=True, root=self.root)
        source = self.record()['videos'][0]
        self.assertEqual(source['resolved'], found)
        self.assertNotIn('source', source)
        with self.assertRaisesRegex(WorkflowError, 'material/resource changed'):
            fireplay.source(CODE, {'items': [{**found, 'source_resource_id': THREAD}]}, root=self.root)

        def fetch(url, path):
            self.assertEqual(url, found['video_r2_url'])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'original bytes')

        with patch('video_localizer.kie.download', side_effect=fetch) as transfer, patch(
                'video_localizer.media.probe', return_value={'duration': 16, 'width': 1080, 'height': 1920}):
            fireplay.source(CODE, download=True, root=self.root)
        transfer.assert_called_once()
        self.assertIn('source', self.record()['videos'][0])

    def test_classification_only_dimensions_need_exact_resource_and_file_size(self):
        self.register()
        response = {'items': [{'youtube_video_id': 'Z6AJoQe5wI0', 'youtube_url': URL, 'status': 'found',
                    'material_id': MID, 'source_resource_id': RESOURCE,
                    'video_r2_url': 'https://example.com/source.mp4', 'duration': 8, 'width': 1080, 'height': 1920}]}
        path = self.root / f'work/runs/{CODE}-01/fireplay-source.mp4'
        path.parent.mkdir(parents=True)
        path.write_bytes(b'synthetic downloaded bytes')
        resource = {'id': RESOURCE, 'backupUrl': 'https://example.com/source.mp4',
                    'youtubeVideoId': 'Z6AJoQe5wI0', 'fileSize': path.stat().st_size,
                    'extraInfo': {'youtube': {'resolution': {'hasExactDimensions': False}}}}
        def fetch(url, destination):
            destination.write_bytes(path.read_bytes())

        with patch('video_localizer.kie.download', side_effect=fetch) as transfer, patch(
                'video_localizer.media.probe', return_value={'duration': 7.7, 'width': 608, 'height': 1080}):
            for detail in (None, {'material': {'id': MID, 'resources': [{**resource, 'fileSize': 1}]}},
                           {'material': {'id': MID, 'resources': [{**resource, 'id': 'wrong'}]}}):
                with self.subTest(detail=detail), self.assertRaisesRegex(WorkflowError, 'dimensions differ'):
                    fireplay.source(CODE, {**response, 'material_detail': detail}, download=True, root=self.root)
            fireplay.source(CODE, {**response, 'material_detail': {'material': {'id': MID, 'resources': [resource]}}},
                            download=True, root=self.root)
        transfer.assert_called_once()
        video = self.record()['videos'][0]
        self.assertEqual(video['source']['sha256'], file_hash(path))
        self.assertEqual(video['source_metadata_review']['actual_dimensions'], [608, 1080])

    def test_chat_preview_no_create_unknown_does_not_create_twice(self):
        self.downloaded()
        preview = fireplay.chat(CODE, root=self.root)
        self.assertEqual(preview['title'], CODE)
        self.assertNotIn('chat', self.record()['videos'][0])
        fireplay.chat(CODE, dispatch=True, root=self.root)
        self.assertEqual(fireplay.chat(CODE, dispatch=True, root=self.root)['state'], 'unknown')
        fireplay.chat(CODE, {'threadId': THREAD, 'hostId': 'local', 'title': CODE}, root=self.root)
        self.assertEqual(fireplay.chat(CODE, dispatch=True, root=self.root)['threadId'], THREAD)

    def test_pending_client_thread_id_cannot_start_production(self):
        self.register()
        with self.assertRaisesRegex(WorkflowError, 'ready threadId'):
            fireplay.chat(CODE, {'clientThreadId': THREAD}, root=self.root)

    def test_start_requires_human_authority_and_dedicated_chat(self):
        self.downloaded()
        with self.assertRaisesRegex(WorkflowError, 'real human'):
            fireplay.start(CODE, {}, root=self.root)
        with self.assertRaisesRegex(WorkflowError, 'dedicated video chat'):
            fireplay.start(CODE, {'authority': 'user', 'authorization_ref': 'test-human',
                                 'user_request': 'Translate', 'mode': 'first'}, root=self.root)

    def test_start_resume_uses_same_budget_and_runs(self):
        self.downloaded()
        fireplay.chat(CODE, {'threadId': THREAD, 'title': CODE}, root=self.root)
        fireplay_reuse.preflight(CODE, {'fallback': {'kind': 'platform_unavailable',
                                                    'reason': 'Offline start/resume fixture'}}, root=self.root)
        authority = {'authority': 'user', 'authorization_ref': 'test:human', 'user_request': 'Translate', 'mode': 'first'}
        with patch.object(workflow, 'ROOT', self.root), patch('video_localizer.media.probe',
                   return_value={'duration': 16, 'width': 1080, 'height': 1920}):
            first = fireplay.start(CODE, authority, root=self.root)
            second = fireplay.start(CODE, authority, root=self.root)
        self.assertEqual(first['budget'], second['budget'])
        self.assertEqual(len(list((self.root / 'runs').glob('*/run.json'))), 2)
        self.assertEqual(read_json(self.root / 'state/budgets' / (first['budget'] + '.json'))['credit_limit'], 120)
        member = self.root / 'runs' / first['videos'][0]['members'][1]
        member_record = read_json(member / 'run.json')
        self.assertEqual(member_record['source_url'], URL)
        (member / member_record['source']).write_bytes(b'edited run input')
        with patch.object(workflow, 'ROOT', self.root), self.assertRaisesRegex(WorkflowError, 'Source changed'):
            fireplay.start(CODE, authority, root=self.root)
        shutil.rmtree(member)
        with patch.object(workflow, 'ROOT', self.root):
            resumed = fireplay.start(CODE, authority, root=self.root)
        self.assertEqual(resumed['state'], 'needs_resume')
        self.assertFalse(member.exists())

    def test_explicit_single_locale_pilot_preserves_full_request(self):
        self.downloaded()
        fireplay.chat(CODE, {'threadId': THREAD, 'title': CODE}, root=self.root)
        targets = self.record()['videos'][0]['targets']
        authority = {'authority': 'user', 'authorization_ref': 'test:pilot', 'user_request': 'Try one language',
                     'mode': 'first', 'pilot_only': True, 'pilot_targets': [targets[0]]}
        with patch.object(workflow, 'ROOT', self.root), patch('video_localizer.media.probe',
                   return_value={'duration': 16, 'width': 1080, 'height': 1920}):
            first = fireplay.start(CODE, authority, root=self.root)
            second = fireplay.start(CODE, authority, root=self.root)
        self.assertEqual(first['budget'], second['budget'])
        self.assertEqual(first['videos'][0]['targets'], targets)
        self.assertEqual(len(list((self.root / 'runs').glob('*/run.json'))), 1)
        budget = read_json(self.root / 'state/budgets' / (first['budget'] + '.json'))
        self.assertEqual(budget['credit_limit'], 60)
        self.assertEqual(budget['budget_basis']['targets'], [targets[0]])
        with self.assertRaisesRegex(WorkflowError, 'Target languages exceed'):
            with patch.object(workflow, 'ROOT', self.root):
                fireplay.start(CODE, {**authority, 'pilot_targets': targets}, root=self.root)

    def test_return_requires_every_language(self):
        spec = self.returned_setup()
        spec['packages'].pop()
        with self.assertRaisesRegex(WorkflowError, 'All requested languages'):
            fireplay.prepare_return(CODE, spec, self.root)

    def partial_setup(self, **options):
        spec = self.returned_setup(**options)
        (self.root / 'state/fireplay' / CODE / 'return-1.json').unlink()
        spec['partial_reason'] = {'kind': 'independent_blocker', 'detail': 'Remaining fixture audio unavailable'}
        return spec

    def complete_partial_locale(self, number, locale, material_id, all_ids):
        fireplay.dispatch(CODE, True, self.root)
        self.verify_upload(f'upload-{number}')
        fireplay.dispatch(CODE, True, self.root)
        fireplay.receipt(CODE, f'import-{number}', {'response': {'material_id': material_id}}, self.root)
        fireplay.dispatch(CODE, True, self.root)
        fireplay.receipt(CODE, f'verify-{number}', {'response': {'material': {
            'id': material_id, 'name': CODE + '-' + locale, 'isPublic': False,
            'sharedDeptId': 'test', 'tags': [locale, 'crush']}}}, self.root)
        operation = fireplay.dispatch(CODE, True, self.root)['operation']
        self.assertEqual(set(operation['arguments']['items'][0]['material_ids']), set(all_ids))
        fireplay.receipt(CODE, 'bind', {'response': {'success': True}, 'verification': {
            'serverTime': utc_now(), 'items': [{'id': RID, 'materials': [{'id': x} for x in all_ids]}]}}, self.root)

    def test_partial_return_extends_only_after_binding_and_never_reuploads_accepted_locale(self):
        spec = self.partial_setup()
        reason = spec.pop('partial_reason')
        first = {**spec, 'partial': True, 'packages': spec['packages'][:1]}
        path = self.root / 'state/fireplay' / CODE / 'return-1.json'
        for invalid_reason in (None, {'kind': 'review_in_progress', 'detail': 'Still reviewing'},
                               {'kind': 'independent_blocker', 'detail': '   '}):
            with self.assertRaisesRegex(WorkflowError, 'partial_reason'):
                fireplay.prepare_return(CODE, {**first, 'partial_reason': invalid_reason}, self.root)
            self.assertFalse(path.exists())
        box = fireplay.prepare_return(CODE, {**first, 'partial_reason': reason}, self.root)
        self.assertEqual(box['pending_locales'], ['ko'])
        recorded = box['partial_submissions'][0]
        self.assertEqual(recorded['submitted_locales'], ['es'])
        self.assertEqual(recorded['held_locales'], ['ko'])
        self.assertEqual(recorded['detail'], reason['detail'])
        legacy = read_json(path)
        legacy.pop('partial_submissions')
        write_json(path, legacy)
        self.assertEqual(fireplay.prepare_return(CODE, first, self.root), legacy)
        write_json(path, box)
        self.complete_partial_locale(1, 'es', MID, [MID])
        self.assertEqual(fireplay.dispatch(CODE, root=self.root)['state'], 'partially_returned')
        self.assertEqual(fireplay.status(CODE, self.root)['returns'][1], 'partially_returned')
        self.assertEqual(fireplay.status(CODE, self.root)['return_pending_locales'][1], ['ko'])
        record = self.record()
        self.assertEqual(fireplay_submission.bound_materials(record, record['videos'][0], self.root), [])
        self.assertEqual(fireplay.prepare_return(CODE, first, self.root)['state'], 'returned')
        with self.assertRaisesRegex(WorkflowError, 'uploaded again'):
            fireplay.prepare_return(CODE, {**first, 'packages': spec['packages']}, self.root)
        old_upload = copy.deepcopy(box['packages'][0])
        extended = fireplay.prepare_return(CODE, {**spec, 'partial': True, 'packages': spec['packages'][1:]}, self.root)
        self.assertEqual(extended['packages'][0], old_upload)
        self.assertEqual(extended['operations']['upload-1']['state'], 'verified')
        self.assertEqual(len(extended['binding_history']), 1)
        self.assertEqual(extended['partial_submissions'], [recorded])
        progress = fireplay_submission.coverage(record, record['videos'][0], self.root)
        self.assertEqual(progress['bound_locales'], ['es'])
        self.assertEqual(progress['missing_locales'], ['ko'])
        self.assertEqual(fireplay_submission.bound_materials(record, record['videos'][0], self.root), [])
        self.assertEqual(fireplay.dispatch(CODE, root=self.root)['operation']['id'], 'upload-2')
        second = '01a1396c-7410-7002-b480-4d535a387a57'
        self.complete_partial_locale(2, 'ko', second, [MID, second])
        self.assertEqual(fireplay.dispatch(CODE, root=self.root)['state'], 'returned')
        self.assertEqual(len(fireplay_submission.bound_materials(record, record['videos'][0], self.root)), 2)

    def test_summary_only_refresh_reuses_exact_version_brief(self):
        self.register()
        old = self.record()
        summary = copy.deepcopy(self.snap['summary'])
        summary['serverTime'] = utc_now()
        fireplay.register(CODE, {'summary': summary}, root=self.root)
        current = self.record()
        self.assertEqual(current['content_version'], old['content_version'])
        self.assertEqual(current['snapshot']['brief'], old['snapshot']['brief'])
        self.assertEqual(current['snapshot']['server_time'], summary['serverTime'])
        summary['items'][0]['updatedAt'] = '2026-10-28T00:00:00Z'
        with self.assertRaisesRegex(WorkflowError, 'refresh the actual brief'):
            fireplay.register(CODE, {'summary': summary}, root=self.root)

    def test_partial_return_reuses_sharing_and_accepts_a_new_equivalent_receipt(self):
        spec = self.partial_setup()
        first = {**spec, 'partial': True, 'packages': spec['packages'][:1]}
        original = fireplay.prepare_return(CODE, first, self.root)
        self.complete_partial_locale(1, 'es', MID, [MID])
        self.assertTrue(fireplay.status(CODE, self.root)['return_context']['reuse_sharing_receipt'])
        replay = {key: value for key, value in first.items() if key != 'sharing_receipt'}
        self.assertEqual(fireplay.prepare_return(CODE, replay, self.root)['state'], 'returned')
        second = {**spec, 'partial': True, 'packages': spec['packages'][1:],
                  'sharing_receipt': {**spec['sharing_receipt'], 'observed_at': utc_now()}}
        extended = fireplay.prepare_return(CODE, second, self.root)
        self.assertEqual(extended['publication'], original['publication'])
        self.assertEqual(fireplay.dispatch(CODE, root=self.root)['operation']['id'], 'upload-2')

    def test_submission_context_reuses_only_current_scope_and_fresh_designer_directory(self):
        spec = self.returned_setup()
        (self.root / 'state/fireplay' / CODE / 'return-1.json').unlink()
        spec.pop('attribution')
        spec['designer_receipt'] = {'member_directory': {
            'members': [{'feishuUserId': 'test', 'username': 'Synthetic Designer'}],
            'query_meta': {'observed_at': utc_now()}}}
        initial = fireplay.prepare_return(CODE, spec, self.root)
        replay = {key: value for key, value in spec.items()
                  if key not in ('sharing_receipt', 'designer_receipt')}
        self.assertTrue(fireplay.status(CODE, self.root)['return_context']['reuse_designer_receipt'])
        self.assertEqual(fireplay.prepare_return(CODE, replay, self.root), initial)
        context_path = self.root / 'state/fireplay' / CODE / 'submission-context.json'
        context = read_json(context_path)
        context['fields']['designer_receipt']['member_directory']['query_meta']['observed_at'] = (
            datetime.now(timezone.utc) - timedelta(minutes=11)).isoformat()
        write_json(context_path, context)
        self.assertFalse(fireplay.status(CODE, self.root)['return_context']['reuse_designer_receipt'])
        context['scope']['assignees'] = ['different']
        write_json(context_path, context)
        self.assertFalse(fireplay.status(CODE, self.root)['return_context']['reuse_sharing_receipt'])

    def test_partial_return_preserves_unknown_outbox_and_rejects_empty_batch(self):
        spec = self.partial_setup()
        first = {**spec, 'partial': True, 'packages': spec['packages'][:1]}
        fireplay.prepare_return(CODE, first, self.root)
        fireplay.dispatch(CODE, True, self.root)
        path = self.root / 'state/fireplay' / CODE / 'return-1.json'
        before = path.read_bytes()
        with self.assertRaisesRegex(WorkflowError, 'reconcile'):
            fireplay.prepare_return(CODE, {**spec, 'partial': True, 'packages': spec['packages'][1:]}, self.root)
        self.assertEqual(path.read_bytes(), before)
        with self.assertRaisesRegex(WorkflowError, 'All requested languages'):
            fireplay.prepare_return(CODE, {**spec, 'partial': True, 'packages': []}, self.root)

    def test_deferred_only_partial_can_append_without_retrying_unknown_upload(self):
        spec = self.partial_setup()
        first = {**spec, 'partial': True, 'packages': spec['packages'][:1]}
        fireplay.prepare_return(CODE, first, self.root)
        fireplay.dispatch(CODE, True, self.root)
        decision = {'authority': 'agent', 'authorization_ref': 'test:actual-timeout',
                    'source_quote': 'Synthetic timeout, no resource identifier; preserve unknown and do not retry.'}
        fireplay.defer_unknown_upload(CODE, 'es', decision, self.root)
        path = self.root / 'state/fireplay' / CODE / 'return-1.json'
        before = read_json(path)
        extended = fireplay.prepare_return(CODE, {**spec, 'partial': True, 'packages': spec['packages'][1:]}, self.root)
        self.assertEqual(extended['operations']['upload-1'], before['operations']['upload-1'])
        self.assertEqual(extended['deferred_uploads'], before['deferred_uploads'])
        self.assertEqual(extended['packages'][0], before['packages'][0])
        self.assertEqual(extended['pending_locales'], ['es'])
        self.assertEqual(fireplay.dispatch(CODE, root=self.root)['operation']['id'], 'upload-2')
        with self.assertRaises(WorkflowError):
            fireplay.prepare_return(CODE, first, self.root)
        self.complete_partial_locale(2, 'ko', MID, [MID])
        self.assertEqual(fireplay.dispatch(CODE, root=self.root)['state'], 'partially_returned')
        self.assertEqual(read_json(path)['operations']['upload-1']['state'], 'unknown')

    def test_pending_import_can_append_distinct_locale_without_replaying(self):
        spec = self.partial_setup()
        first = {**spec, 'partial': True, 'packages': spec['packages'][:1]}
        fireplay.prepare_return(CODE, first, self.root)
        fireplay.dispatch(CODE, True, self.root)
        path = self.root / 'state/fireplay' / CODE / 'return-1.json'
        box = read_json(path)
        box['operations']['upload-1'].update(state='verified', result={
            'publicUrl': 'https://example.invalid/first.mp4', 'resourceId': MID})
        write_json(path, box)
        fireplay.dispatch(CODE, True, self.root)
        before = read_json(path)
        extended = fireplay.prepare_return(
            CODE, {**spec, 'partial': True, 'append_pending_locales': True,
                   'packages': spec['packages'][1:]}, self.root)
        self.assertEqual(extended['operations'], before['operations'])
        self.assertEqual(extended['packages'][0], before['packages'][0])
        self.assertEqual(set(extended['pending_locales']), {'es', 'ko'})
        self.assertEqual(fireplay.dispatch(CODE, root=self.root, package_index=1)['state'], 'needs_reconciliation')
        self.assertEqual(fireplay.dispatch(CODE, root=self.root)['operation']['id'], 'upload-2')
        self.assertEqual(fireplay.dispatch(CODE, root=self.root, package_index=2)['operation']['id'], 'upload-2')

    def test_partial_binding_preserves_prior_binding_and_unknown_import(self):
        for view in ('summary', 'brief'):
            self.snap[view]['items'][0].update(locales=['es', 'kr', 'fr'], quantity=3)
        spec = self.partial_setup(locales=('es', 'ko', 'fr'))
        partial = {**spec, 'partial': True}
        path = self.root / 'state/fireplay' / CODE / 'return-1.json'
        fireplay.prepare_return(CODE, {**partial, 'packages': spec['packages'][:1]}, self.root)
        self.complete_partial_locale(1, 'es', MID, [MID])
        with self.assertRaisesRegex(WorkflowError, 'partial_reason'):
            fireplay.prepare_return(CODE, {**partial, 'partial_reason': None, 'packages': spec['packages'][1:2]},
                                    self.root)
        second_batch = fireplay.prepare_return(CODE, {**partial, 'packages': spec['packages'][1:2]}, self.root)
        self.assertEqual([entry['held_locales'] for entry in second_batch['partial_submissions']],
                         [['ko', 'fr'], ['fr']])
        fireplay.dispatch(CODE, True, self.root)
        self.verify_upload('upload-2')
        original = fireplay.dispatch(CODE, True, self.root)['operation']
        self.assertEqual(original['id'], 'import-2')
        before = read_json(path)
        next_spec = {**partial, 'packages': spec['packages'][2:]}
        with self.assertRaisesRegex(WorkflowError, 'preserve and reconcile'):
            fireplay.prepare_return(CODE, next_spec, self.root)
        extended = fireplay.prepare_return(CODE, {**next_spec, 'append_pending_locales': True}, self.root)
        self.assertEqual(extended['operations'], before['operations'])
        self.assertEqual(extended['binding_history'], before['binding_history'])
        self.assertEqual(extended['packages'][:2], before['packages'])
        self.assertEqual(extended['pending_import_operations'], ['import-2'])
        self.complete_partial_locale(3, 'fr', THREAD, [MID, THREAD])
        partial_bound = read_json(path)
        self.assertEqual(partial_bound['operations']['import-2'], original)
        self.assertEqual(partial_bound['pending_locales'], ['ko'])
        record = self.record()
        video = record['videos'][0]
        self.assertEqual(fireplay_submission.coverage(record, video, self.root)['bound_locales'], ['es', 'fr'])
        self.assertEqual(fireplay.dispatch(CODE, root=self.root)['state'], 'needs_reconciliation')
        self.assertEqual(fireplay.dispatch(CODE, root=self.root)['operation']['id'], 'import-2')
        recovered_id = '01a1396c-7410-7002-b480-4d535a387a57'
        fireplay.receipt(CODE, 'import-2', {'response': {'material_id': recovered_id}}, self.root)
        self.assertEqual(fireplay.dispatch(CODE, True, self.root)['operation']['id'], 'verify-2')
        fireplay.receipt(CODE, 'verify-2', {'response': {'material': {
            'id': recovered_id, 'name': CODE + '-ko', 'isPublic': False,
            'sharedDeptId': 'test', 'tags': ['ko', 'crush']}}}, self.root)
        renewed = fireplay.dispatch(CODE, True, self.root)['operation']
        self.assertEqual(renewed['arguments']['items'][0]['material_ids'], [MID, recovered_id, THREAD])
        self.assertEqual(fireplay.dispatch(CODE, True, self.root)['state'], 'needs_reconciliation')
        self.assertEqual(read_json(path)['binding_history'][-1], partial_bound['operations']['bind'])
        fireplay.receipt(CODE, 'bind', {'response': {'success': True}, 'verification': {
            'serverTime': utc_now(), 'items': [{'id': RID, 'materials': [
                {'id': item} for item in (MID, THREAD, recovered_id)]}]}}, self.root)
        self.assertEqual(fireplay.dispatch(CODE, root=self.root)['state'], 'returned')
        self.assertTrue(fireplay_submission.coverage(record, video, self.root)['complete'])

    def test_partial_return_cannot_bypass_a_quality_hold(self):
        spec = self.partial_setup()
        with patch('video_localizer.quality_holds.require_clear', side_effect=WorkflowError('active quality hold')):
            with self.assertRaisesRegex(WorkflowError, 'quality hold'):
                fireplay.prepare_return(CODE, {**spec, 'partial': True, 'packages': spec['packages'][:1]}, self.root)
        self.assertFalse((self.root / 'state/fireplay' / CODE / 'return-1.json').exists())

    def test_multiple_originals_share_request_budget_and_separate_chats(self):
        # This is the supported per-video policy. Do not inherit a changed
        # deployment default when verifying its separate-chat contract.
        settings_path = self.root / 'config/fireplay-intake.json'
        settings = read_json(settings_path)
        settings['thread_policy'] = 'one_chat_per_source_video_all_locales'
        write_json(settings_path, settings)
        self.snap['brief']['items'][0]['description'] += '\nhttps://youtu.be/OqVXEjB8tRs'
        self.snap['brief']['items'][0]['quantity'] = 4
        self.register()
        record = self.record()
        for i, video in enumerate(record['videos'], 1):
            path = self.root / f'work/source-{i}.mp4'
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(f'synthetic original {i}'.encode())
            video['source'] = {'path': str(path.relative_to(self.root)), 'sha256': file_hash(path)}
        self.save(record)
        for i in (1, 2):
            fireplay.chat(CODE, {'threadId': THREAD if i == 1 else RID, 'title': f'{CODE}-{i}'}, i, root=self.root)
            fireplay_reuse.preflight(CODE, {'fallback': {'kind': 'platform_unavailable',
                                                        'reason': 'Offline multi-source fixture'}}, i, self.root)
        authority = {'authority': 'user', 'authorization_ref': 'test:multi-source-user', 'user_request': 'Translate both', 'mode': 'first'}
        with patch.object(workflow, 'ROOT', self.root), patch('video_localizer.media.probe',
                   return_value={'duration': 16, 'width': 1080, 'height': 1920}):
            one = fireplay.start(CODE, authority, 1, self.root)
            # Closing video one must not block binding the next original.
            for name in one['videos'][0]['members']:
                shutil.rmtree(self.root / 'runs' / name)
            two = fireplay.start(CODE, authority, 2, self.root)
        self.assertEqual(one['budget'], two['budget'])
        self.assertEqual(len(list((self.root / 'runs').glob('*/run.json'))), 2)
        record = read_json(self.root / 'state/budgets' / (two['budget'] + '.json'))
        self.assertEqual(record['credit_limit'], 120)
        self.assertEqual(len(record['sources']), 2)

    def test_requirement_chat_is_reused_for_all_originals_when_configured(self):
        settings_path = self.root / 'config/fireplay-intake.json'
        settings = read_json(settings_path)
        settings['thread_policy'] = 'one_chat_per_requirement_all_sources_and_locales'
        write_json(settings_path, settings)
        self.snap['brief']['items'][0]['description'] += '\nhttps://youtu.be/OqVXEjB8tRs'
        self.snap['brief']['items'][0]['quantity'] = 4
        self.register()
        pending = fireplay.chat(CODE, root=self.root)
        self.assertEqual(pending['title'], CODE)
        self.assertEqual(fireplay.chat(CODE, index=2, root=self.root)['title'], CODE)
        ready = fireplay.chat(CODE, {'threadId': THREAD, 'title': CODE}, root=self.root)
        self.assertEqual(fireplay.chat(CODE, index=2, root=self.root), ready)
        self.assertTrue(all(video['chat']['threadId'] == THREAD for video in self.record()['videos']))
        with self.assertRaisesRegex(WorkflowError, 'different chat'):
            fireplay.chat(CODE, {'threadId': RID, 'title': CODE}, index=2, root=self.root)

    def test_chat_name_must_be_exact(self):
        self.register()
        with self.assertRaisesRegex(WorkflowError, 'exact requirement'):
            fireplay.chat(CODE, {'threadId': THREAD, 'title': 'An invented title'}, root=self.root)

    def test_attaching_original_requires_registered_event_and_preserves_budget(self):
        from video_localizer import budgets
        original = self.downloaded()
        authority = {'authority': 'user', 'authorization_ref': 'test:source-owner', 'user_request': 'Translate',
                     'mode': 'first', 'source': str(original), 'targets': ['es', 'ko']}
        with patch('video_localizer.media.probe', return_value={'duration': 16}):
            budget = budgets.open_request(authority, self.root)
        second = self.root / 'work/second.mp4'
        second.write_bytes(b'another declared original')
        with self.assertRaisesRegex(WorkflowError, 'original registered'):
            budgets.attach_source(budget['id'], second, 'unregistered-event', self.root)
        once = budgets.attach_source(budget['id'], second, authority['authorization_ref'], self.root)
        twice = budgets.attach_source(budget['id'], second, authority['authorization_ref'], self.root)
        self.assertEqual(once, twice)
        self.assertEqual(twice['credit_limit'], budget['credit_limit'])
        self.assertEqual(twice['reservations'], budget['reservations'])

    def test_original_cannot_escape_existing_request_ledger(self):
        from video_localizer import budgets
        original = self.downloaded()
        second = self.root / 'work/another.mp4'
        second.write_bytes(b'another original with its own request')
        authority = {'authority': 'user', 'authorization_ref': 'test:first-owner', 'user_request': 'Translate',
                     'mode': 'first', 'source': str(original), 'targets': ['es', 'ko']}
        with patch('video_localizer.media.probe', return_value={'duration': 16}):
            first = budgets.open_request(authority, self.root)
            budgets.open_request({**authority, 'source': str(second), 'authorization_ref': 'test:second-owner'}, self.root)
        with self.assertRaisesRegex(WorkflowError, 'already belongs'):
            budgets.attach_source(first['id'], second, authority['authorization_ref'], self.root)

    def test_best_available_cannot_auto_return(self):
        spec = self.returned_setup()
        manifest = self.root / spec['packages'][0]['package'] / 'manifest.json'
        data = read_json(manifest)
        data['metadata']['status'] = 'delivered_with_issues'
        write_json(manifest, data)
        with self.assertRaisesRegex(WorkflowError, 'quality-passed'):
            fireplay.prepare_return(CODE, spec, self.root)

    def test_metadata_pass_without_hash_bound_quality_is_insufficient(self):
        spec = self.returned_setup()
        manifest = self.root / spec['packages'][0]['package'] / 'manifest.json'
        data = read_json(manifest)
        data['files'] = [a for a in data['files'] if a['path'] == 'final.mp4']
        write_json(manifest, data)
        with self.assertRaisesRegex(WorkflowError, 'quality record'):
            fireplay.prepare_return(CODE, spec, self.root)

    def test_designer_attribution_cannot_be_guessed_from_login(self):
        spec = self.returned_setup()
        spec.pop('attribution')
        # The current policy requires Agent-resolved platform identity rather
        # than silently applying the historical unassigned default.
        with self.assertRaisesRegex(WorkflowError, 'Read Fireplay members'):
            fireplay.prepare_return(CODE, spec, self.root)
        defaults = read_json(self.root / 'config/fireplay-intake.json')
        defaults['designer_selection']['automatic_verified_user_ids'] = False
        defaults.pop('attribution')
        write_json(self.root / 'config/fireplay-intake.json', defaults)
        with self.assertRaisesRegex(WorkflowError, 'human-confirmed designer'):
            fireplay.prepare_return(CODE, spec, self.root)
        spec['attribution'] = {'designer_dids': '../D288', 'authorization_ref': 'test:attr', 'source_quote': 'test'}
        with self.assertRaisesRegex(WorkflowError, 'Invalid designer'):
            fireplay.prepare_return(CODE, spec, self.root)

    def test_stale_or_revoked_permission_blocks_dispatch(self):
        self.returned_setup()
        record = self.record()
        record['snapshot']['server_time'] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        self.save(record)
        with self.assertRaisesRegex(WorkflowError, 'expired'):
            fireplay.dispatch(CODE, True, self.root)
        record['snapshot']['server_time'] = utc_now()
        record['snapshot']['row']['canBindMaterials'] = False
        self.save(record)
        with self.assertRaisesRegex(WorkflowError, 'permission'):
            fireplay.dispatch(CODE, True, self.root)

    def test_dispatch_preview_no_journal_execute_journals_unknown_before_call(self):
        self.returned_setup()
        self.assertEqual(fireplay.dispatch(CODE, root=self.root)['state'], 'preview')
        result = fireplay.dispatch(CODE, True, self.root)
        self.assertFalse(result['external_call_executed'])
        self.assertEqual(result['operation']['id'], 'upload-1')
        args = read_json(result['operation']['arguments_file'])
        self.assertIn('file_base64', args)
        self.assertEqual(fireplay.dispatch(CODE, True, self.root)['state'], 'needs_reconciliation')

    def test_failed_receipt_never_advances_unknown_write(self):
        self.returned_setup()
        fireplay.dispatch(CODE, True, self.root)
        for response in ({'error': 'timeout'}, {'success': False}, {'code': 500}):
            with self.assertRaises(WorkflowError):
                fireplay.receipt(CODE, 'upload-1', {'response': response}, self.root)
        self.assertEqual(fireplay.dispatch(CODE, True, self.root)['state'], 'needs_reconciliation')

    def test_changed_file_cannot_be_uploaded_after_review(self):
        spec = self.returned_setup()
        (self.root / spec['packages'][0]['package'] / 'final.mp4').write_bytes(b'changed')
        with self.assertRaisesRegex(WorkflowError, 'changed'):
            fireplay.dispatch(CODE, True, self.root)

    def test_return_phases_and_readback_no_status_write(self):
        self.returned_setup()
        ids = [MID, '01a1396c-7410-7002-b480-4d535a387a57']
        for i in (1, 2):
            fireplay.dispatch(CODE, True, self.root)
            self.verify_upload(f'upload-{i}')
            request = fireplay.dispatch(CODE, True, self.root)['operation']
            self.assertEqual(set(request['arguments']), {'items'})
            self.assertEqual(request['arguments']['items'][0]['shared_dept_id'], 'test')
            self.assertEqual(request['arguments']['items'][0]['tags'], [('es', 'ko')[i - 1], 'crush'])
            self.assertEqual(request['arguments']['items'][0]['name'], CODE + '-' + ('es', 'ko')[i - 1])
            self.assertNotIn('confirmed', request['arguments'])
            fireplay.receipt(CODE, f'import-{i}', {'response': {'items': [{'material_id': ids[i - 1]}],
                              'check_url': 'https://example.com/check'}}, self.root)
            verification = fireplay.dispatch(CODE, True, self.root)
            self.assertEqual(verification['state'], 'needs_material_verification')
            lang = ('es', 'ko')[i - 1]
            fireplay.receipt(CODE, f'verify-{i}', {'response': {'material': {'id': ids[i - 1],
                'name': CODE + '-' + lang, 'isPublic': False, 'sharedDeptId': 'test',
                'tags': [{'name': lang}, {'name': 'crush'}]}}}, self.root)
        packet = fireplay.dispatch(CODE, True, self.root)['operation']
        self.assertEqual(packet['tool'], 'requirement_bind_materials')
        with self.assertRaises(WorkflowError):
            fireplay.receipt(CODE, 'bind', {'response': {}, 'verification': {'items': []}}, self.root)
        verification = {'serverTime': utc_now(), 'items': [{'id': RID, 'materials': [{'id': x} for x in ids]}]}
        spec = {'response': {'success': True}, 'verification': verification}
        fireplay.receipt(CODE, 'bind', spec, self.root)
        self.assertEqual(fireplay.dispatch(CODE, True, self.root)['state'], 'returned')
        self.assertFalse(fireplay.dispatch(CODE, root=self.root)['status_changed'])
        self.assertEqual(fireplay.receipt(CODE, 'bind', spec, self.root)['state'], 'verified')
        with self.assertRaisesRegex(WorkflowError, 'overwritten'):
            fireplay.receipt(CODE, 'bind', {**spec, 'changed': True}, self.root)

    def test_fixed_submission_instruction_is_carried_into_video_chat(self):
        self.register()
        prompt = fireplay.chat(CODE, root=self.root)['prompt']
        for fragment in ('共享到需求组', 'YouTube', '语言tag', '产品tag', '运营PID tag', '设计师DID tag', '最后再绑定'):
            self.assertIn(fragment, prompt)

    def test_sharing_group_must_come_from_real_options_and_product_is_short(self):
        spec = self.returned_setup()
        spec['sharing_receipt'] = {'departments': [{'deptId': 'different', 'deptName': 'Test'}]}
        with self.assertRaisesRegex(WorkflowError, 'exact requirement group'):
            fireplay.prepare_return(CODE, spec, self.root)
        spec['sharing_receipt'] = {'departments': [{'deptId': 'test', 'deptName': 'Test'}]}
        spec['product_tag'] = 'too many words here'
        with self.assertRaisesRegex(WorkflowError, 'one- or two-word'):
            fireplay.prepare_return(CODE, spec, self.root)

    def test_requirement_od_prefix_resolves_to_returned_sharing_id(self):
        self.snap['brief']['items'][0]['deptId'] = 'od-test'
        spec = self.returned_setup()
        outbox = fireplay.prepare_return(CODE, spec, self.root)
        self.assertEqual(outbox['publication']['shared_dept_id'], 'test')

    def test_missing_language_product_or_group_readback_blocks_binding(self):
        self.returned_setup()
        fireplay.dispatch(CODE, True, self.root)
        self.verify_upload('upload-1')
        fireplay.dispatch(CODE, True, self.root)
        fireplay.receipt(CODE, 'import-1', {'response': {'material_id': MID}}, self.root)
        fireplay.dispatch(CODE, True, self.root)
        material = {'id': MID, 'name': CODE + '-es', 'isPublic': False, 'sharedDeptId': 'test', 'tags': ['es']}
        with self.assertRaisesRegex(WorkflowError, 'missing language or product'):
            fireplay.receipt(CODE, 'verify-1', {'response': {'material': material}}, self.root)
        material.update(tags=['es', 'crush'], sharedDeptId='wrong-group')
        with self.assertRaisesRegex(WorkflowError, 'sharing'):
            fireplay.receipt(CODE, 'verify-1', {'response': {'material': material}}, self.root)
        self.assertEqual(fireplay.dispatch(CODE, True, self.root)['operation']['id'], 'verify-1')

    def test_connector_envelope_and_error(self):
        wrapped = {'content': [{'type': 'text', 'text': json.dumps(self.snap)}]}
        fireplay.register(CODE, wrapped, root=self.root)
        with self.assertRaisesRegex(WorkflowError, 'Connector returned'):
            fireplay.payload({'isError': True, 'content': []})

    def test_cli_and_stdio_entrypoint(self):
        result = subprocess.run([sys.executable, 'bin/va.py', 'fireplay', CODE], cwd=PROJECT,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['state'], 'needs_requirement')
        request = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
            'name': 'localizer_fireplay', 'arguments': {'code': CODE, 'action': 'lookup'}}}
        result = subprocess.run([sys.executable, 'bin/mcp_server.py'], cwd=PROJECT,
                                input=json.dumps(request) + '\n', capture_output=True, text=True)
        response = json.loads(result.stdout)
        self.assertFalse(response['result']['isError'])


if __name__ == '__main__':
    unittest.main()
