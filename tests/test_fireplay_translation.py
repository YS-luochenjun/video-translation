import unittest

from video_localizer import fireplay_reuse, fireplay_translation
from video_localizer.common import WorkflowError


SOURCE = '00000000-0000-4000-8000-000000000001'
SPANISH = '00000000-0000-4000-8000-000000000002'
JAPANESE = '00000000-0000-4000-8000-000000000003'
GROUP = '00000000-0000-4000-8000-000000000010'
OTHER_GROUP = '00000000-0000-4000-8000-000000000011'


class FireplayTranslationTests(unittest.TestCase):
    def test_lookup_prefers_exact_source_material_id(self):
        request = fireplay_translation.lookup_request({
            'resolved': {'material_id': SOURCE},
            'youtube_video_id': 'dQw4w9WgXcQ',
        })
        self.assertEqual(request, {
            'tool': 'material_translation_lookup',
            'arguments': {'material_id': SOURCE},
        })

    def test_lookup_falls_back_to_full_youtube_url(self):
        request = fireplay_translation.lookup_request({'youtube_video_id': 'dQw4w9WgXcQ'})
        self.assertEqual(request['arguments'], {'youtube_url': 'https://youtu.be/dQw4w9WgXcQ'})

    def test_lookup_anchor_uses_the_only_verified_group(self):
        result = fireplay_translation.lookup_anchor({
            'groups': [{
                'translation_group_id': GROUP,
                'by_language': {'en': [{'material_id': SOURCE, 'name': 'English'}]},
            }],
        })
        self.assertEqual(result['material_ids'], [SOURCE])
        self.assertEqual(result['translation_group_id'], GROUP)

    def test_lookup_anchor_does_not_guess_between_groups(self):
        with self.assertRaisesRegex(WorkflowError, 'Multiple translation groups'):
            fireplay_translation.lookup_anchor({
                'groups': [
                    {'translation_group_id': GROUP,
                     'by_language': {'en': [{'material_id': SOURCE}]}},
                    {'translation_group_id': OTHER_GROUP,
                     'by_language': {'es': [{'material_id': SPANISH}]}},
                ],
            })

    def test_resolve_anchor_accepts_exact_material_usage(self):
        result = fireplay_translation.resolve_anchor({
            'material_usage': {
                'items': [{
                    'youtube_video_id': 'dQw4w9WgXcQ',
                    'materialCount': 1,
                    'materialRecords': [{'materialId': SOURCE}],
                }],
            },
        }, {'youtube_video_id': 'dQw4w9WgXcQ'})
        self.assertEqual(result['material_ids'], [SOURCE])
        self.assertEqual(result['source'], 'material_usage')

    def test_lookup_returns_all_target_language_candidates_across_groups(self):
        response = {
            'groups': [
                {'translation_group_id': GROUP, 'by_language': {
                    'es': [{'material_id': SPANISH, 'name': 'Spanish', 'tags': ['es']}],
                    'en': [{'material_id': SOURCE, 'name': 'English', 'tags': ['en']}],
                }},
                {'translation_group_id': OTHER_GROUP, 'by_language': {
                    'ja': [{'material_id': JAPANESE, 'name': 'Japanese', 'tags': ['ja']}],
                }},
            ]
        }
        result = fireplay_translation.lookup_receipt(response, ['es', 'ja'])
        self.assertEqual(result['groups_checked'], 2)
        self.assertEqual({item['material_id'] for item in result['target_candidates']},
                         {SPANISH, JAPANESE})

    def test_lookup_accepts_platform_result_wrapper(self):
        result = fireplay_translation.lookup_receipt({
            'result': {
                'translation_group_id': GROUP,
                'by_language': {'es': [{'material_id': SPANISH}]},
            },
        }, ['es'])
        self.assertEqual(result['groups_checked'], 1)
        self.assertEqual(result['target_candidates'][0]['material_id'], SPANISH)

    def test_material_list_candidate_requires_language_tag_and_deduplicates_results(self):
        video = {'targets': ['es', 'ja'], 'youtube_video_id': 'dQw4w9WgXcQ'}
        searches = [
            {'arguments': {'languages': ['es']}, 'response': {
                'items': [
                    {'id': SPANISH, 'name': 'Spanish', 'tagNames': ['es']},
                    {'id': SPANISH, 'name': 'Spanish', 'tagNames': ['es']},
                ]}},
            {'arguments': {'languages': ['ja']}, 'response': {
                'items': [{'id': JAPANESE, 'name': 'Japanese', 'tagNames': ['ja']}]}}
        ]
        candidates = fireplay_reuse._translation_material_candidates(video, searches, None)
        self.assertEqual(
            {(item['material_id'], item['locales_from_tags'][0]) for item in candidates},
            {(SPANISH, 'es'), (JAPANESE, 'ja')})

    def test_material_list_errors_remain_incomplete(self):
        video = {'targets': ['es', 'ja'], 'youtube_video_id': 'dQw4w9WgXcQ'}
        expected = fireplay_reuse._translation_material_search_queries(video)
        errors = fireplay_reuse._translation_material_search_errors(video, [
            {**expected[0], 'error': 'timeout'},
            {**expected[1], 'response': {'items': []}},
        ])
        self.assertEqual(errors, ['translation_material_search_1_error'])

    def test_binding_accepts_idempotent_success_states(self):
        request = fireplay_translation.bind_request(SOURCE, [SPANISH])
        self.assertEqual(request['arguments']['material_ids'], [SOURCE, SPANISH])
        result = fireplay_translation.bind_receipt({
            'status': 'unchanged',
            'translation_group_id': GROUP,
            'material_ids': [SOURCE, SPANISH],
            'added_material_ids': [],
        }, [SOURCE, SPANISH])
        self.assertEqual(result['state'], 'verified')
        self.assertEqual(result['translation_group_id'], GROUP)

    def test_binding_conflict_stops_without_claiming_success(self):
        result = fireplay_translation.bind_receipt({
            'status': 'conflict',
            'groups': [
                {'translation_group_id': GROUP, 'material_ids': [SOURCE]},
                {'translation_group_id': OTHER_GROUP, 'material_ids': [SPANISH]},
            ],
        }, [SOURCE, SPANISH])
        self.assertEqual(result['state'], 'manual_review')
        self.assertFalse(result['success'])
        with self.assertRaisesRegex(WorkflowError, 'successful status'):
            fireplay_translation.bind_receipt({
                'status': 'failed',
            }, [SOURCE, SPANISH])

