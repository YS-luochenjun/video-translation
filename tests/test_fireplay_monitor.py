import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / 'src'))
from video_localizer import budgets, fireplay_monitor as monitor, workflow
from video_localizer.common import WorkflowError, read_json, write_json, utc_now
from test_fireplay import attachment_receipt, fixture, CODE, RID, MID, THREAD


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=PROJECT / 'work/test-tmp')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        shutil.copytree(PROJECT / 'config', self.root / 'config', ignore=shutil.ignore_patterns('*.local.json'))
        self.config = read_json(self.root / 'config/fireplay-monitor.json')
        # Broad-scope cases select their own policy; strict filtering is tested separately.
        self.config['assignee_mode'] = 'hint_only'
        self.config['query'].pop('assignee_ids', None)
        self.config['activated_at'] = (datetime.now(timezone.utc)-timedelta(minutes=10)).isoformat()
        write_json(self.root / 'config/fireplay-monitor.json', self.config)
        intake_path = self.root / 'config/fireplay-intake.json'
        write_json(intake_path, {**read_json(intake_path), 'status_update': False})
        self.snap = fixture()
        for view in ['summary', 'brief']:
            self.snap[view]['items'][0].update(createdAt=(datetime.now(timezone.utc)-timedelta(minutes=2)).isoformat(),
                                             priority='P1', status='not_started', aiMode='video_translate',
                                             assigneeIds=[self.config['assignees'][0]['id']])
        self.snap['summary']['serverTime'] = utc_now()

    def pages(self, rows=None, mode='full', ids=None):
        return {'scan_mode': mode, **({'requirement_ids': ids} if ids is not None else {}),
                'summary_pages': [{'arguments': monitor._query(self.config, mode, ids),
                 'response': {'items': rows if rows is not None else self.snap['summary']['items'],
                              'serverTime': utc_now(), 'next_cursor': None}}]}

    def state(self):
        return read_json(self.root / 'state/fireplay/monitor/state.json')

    def decision(self, yes=True):
        return {'snapshot': self.snap, 'decision': {'is_translation': yes,
                 'reason': 'Observed actual fixture title and declared locales', 'evidence': ['brief.title', 'brief.locales']}}

    def test_user_confirmed_rd_alias_preserves_platform_identity(self):
        from video_localizer import fireplay
        code = 'RD-20261207-001'
        platform_code, requirement_id = fireplay.REQUIREMENT_CODE_ALIASES[code]
        for view in ('summary', 'brief'):
            self.snap[view]['items'][0].update(code=platform_code, id=requirement_id)
        monitor.scan(self.pages(), self.root)
        self.assertEqual(monitor.assess(code, self.decision(), self.root)['state'], 'admitted')
        record = read_json(self.root / 'state/fireplay' / code / 'request.json')
        self.assertEqual(record['requirement_id'], requirement_id)
        self.assertEqual(record['snapshot']['row']['platform_code'], platform_code)
        self.assertEqual(record['snapshot']['raw']['summary']['items'][0]['code'], platform_code)
        self.assertEqual(fireplay.lookup_packet(code)['host_actions'][0]['arguments']['keyword'], platform_code)
        with self.assertRaisesRegex(WorkflowError, 'alias UUID mismatch'):
            fireplay.local_requirement_row({'code': platform_code, 'id': RID})

    def test_assess_resolves_previously_missing_sources_with_exact_attachment_readback(self):
        self.snap['brief']['items'][0].update(description=None, locales=['en'])
        monitor.scan(self.pages(), self.root)
        self.assertEqual(monitor.assess(CODE, self.decision(), self.root)['state'], 'needs_information')
        request_path = self.root / 'state/fireplay' / CODE / 'request.json'
        previous = read_json(request_path)
        self.snap['delivery'] = attachment_receipt(self.snap)
        self.assertEqual(monitor.assess(CODE, self.decision(), self.root)['state'], 'admitted')
        record = read_json(request_path)
        self.assertEqual(len(record['videos']), 2)
        self.assertEqual(record['targets'], ['en'])
        self.assertEqual(read_json(self.root / record['revision_history'][0]['path']), previous)
        self.assertNotIn('budget', record)

    def test_baseline_all_groups_excludes_old_and_survives_repeat(self):
        old = copy.deepcopy(self.snap['summary']['items'][0])
        old.update(createdAt='2025-01-01T00:00:00Z', deptName='KEY')
        result = monitor.scan(self.pages([old]), self.root)
        self.assertEqual(result['needs_review'], [])
        self.assertEqual(result['visible_count'], 1)
        monitor.scan(self.pages([old]), self.root)
        self.assertEqual(self.state()['requirements'][RID]['state'], 'baseline')
        self.assertFalse((self.root / 'state/budgets').exists())

    def test_no_group_allowlist_new_she_and_p0_first_without_p1_barrier(self):
        monitor.scan(self.pages([]), self.root)
        p1 = self.snap['summary']['items'][0]
        p0 = {**p1, 'id': MID, 'code': 'SHE-20261027-999', 'deptName': 'SHE', 'priority': 'P0'}
        result = monitor.scan(self.pages([p1, p0]), self.root)
        self.assertEqual([r['code'] for r in result['needs_review']], ['SHE-20261027-999', CODE])
        self.assertFalse(result['p1_waits_for_p0'])
        self.assertEqual(result['scope'], 'translation_intent_in_all_visible_groups')

    def test_other_assignees_excluded_even_when_they_request_translation(self):
        self.config['assignee_mode'] = 'strict'
        self.config['query']['assignee_ids'] = [p['id'] for p in self.config['assignees']]
        write_json(self.root / 'config/fireplay-monitor.json', self.config)
        other = {**self.snap['summary']['items'][0], 'assigneeIds':['someone-else'], 'title':'翻译'}
        with self.assertRaisesRegex(WorkflowError, 'outside the selected assignees'):
            monitor.scan(self.pages([other]), self.root)

    def test_withdrawn_owner_is_excluded_even_with_a_saved_watch_entry(self):
        from video_localizer import fireplay
        monitor.scan(self.pages(), self.root)
        monitor.assess(CODE, self.decision(), self.root)
        fireplay.chat(CODE, receipt={'threadId': THREAD, 'hostId': 'local', 'title': CODE}, root=self.root)
        manifest = self.root / self.config['completion_watch']['manifest']
        write_json(manifest, {'status': 'ACTIVE', 'requirements': [
            {'code': CODE, 'requirement_id': RID, 'threadId': THREAD}]})
        before_withdrawal = monitor.status(self.root)
        self.assertIn(CODE, [item['code'] for item in before_withdrawal['publication_followups']])
        self.assertEqual(before_withdrawal['source_capacity']['active_source_count'], 1)

        self.config['excluded_requirements'] = [
            {'code': CODE, 'requirement_id': RID, 'reason': 'Handled externally'}]
        write_json(self.root / 'config/fireplay-monitor.json', self.config)
        result = monitor.scan(self.pages(mode='active'), self.root)
        self.assertEqual(self.state()['requirements'][RID]['state'], 'excluded')
        self.assertEqual(result['publication_followups'], [])
        self.assertEqual(result['completion_watch']['pending'], [])
        self.assertEqual(result['source_capacity']['active_source_count'], 0)
        self.assertEqual(fireplay._record(CODE, self.root)['chat']['threadId'], THREAD)
        with self.assertRaisesRegex(WorkflowError, 'User withdrew'):
            monitor.assess(CODE, self.decision(), self.root)

    def test_all_priorities_are_admitted_and_remain_queued_with_p0_first(self):
        from video_localizer import fireplay
        snapshots = []
        for i, priority in enumerate(['P0', 'P1', 'P2', 'P3', None]):
            snap = copy.deepcopy(self.snap)
            for view in ['summary', 'brief']:
                snap[view]['items'][0].update(id=f'00000000-0000-4000-8000-{i:012d}',
                                              code=f'APC-20261027-90{i}', priority=priority)
            snapshots.append(snap)
        monitor.scan(self.pages([s['summary']['items'][0] for s in snapshots]), self.root)
        for snap in snapshots:
            code = snap['summary']['items'][0]['code']
            result = monitor.assess(code, {**self.decision(), 'snapshot': snap}, self.root)
            self.assertEqual(result['state'], 'admitted', code)
        result = monitor.status(self.root)
        queued = [r['code'] for r in result['ready_to_dispatch']]
        self.assertEqual(len(queued), 5)
        self.assertEqual(queued[0], 'APC-20261027-900')
        self.assertIn('APC-20261027-902', queued)
        self.assertTrue(all(row['queue_scope'] == 'intake_candidate' for row in result['ready_to_dispatch']))
        self.assertFalse(result['priority_policy']['exclude_by_priority'])
        self.assertIn('所有优先级', fireplay.chat('APC-20261027-902', root=self.root)['prompt'])
        self.assertFalse((self.root / 'state/budgets').exists())

    def test_queue_only_counts_remaining_sources_of_locally_owned_in_progress_requirement(self):
        self.snap['brief']['items'][0].update(description=None, locales=['en'])
        self.snap['delivery'] = attachment_receipt(self.snap)
        monitor.scan(self.pages(), self.root)
        self.assertEqual(monitor.assess(CODE, self.decision(), self.root)['state'], 'admitted')
        request_path = self.root / 'state/fireplay' / CODE / 'request.json'
        record = read_json(request_path)
        self.assertEqual(monitor.dispatch_queue(self.root)[0]['queue_scope'], 'intake_candidate')
        record['snapshot']['row'].update(status='in_progress', updatedAt=utc_now())
        write_json(request_path, record)
        self.assertEqual(monitor.dispatch_queue(self.root)[0]['queue_scope'], 'intake_candidate')
        record['thread_policy'] = 'one_chat_per_source_video_all_locales'
        record['videos'][0]['chat'] = {'state': 'ready', 'threadId': THREAD, 'hostId': 'local'}
        write_json(request_path, record)
        state = self.state()
        state['requirements'][RID]['row']['updatedAt'] = '2020-01-01T00:00:00Z'
        item = monitor.dispatch_queue(self.root, state=state)[0]
        self.assertEqual(item['queue_scope'], 'owned')
        self.assertEqual([source['video_index'] for source in item['sources']], [2])
        state['requirements'][RID]['row'].update(status='not_started', updatedAt='2030-01-01T00:00:00Z')
        self.assertEqual(monitor.dispatch_queue(self.root, state=state)[0]['queue_scope'], 'intake_candidate')

    def test_partial_failed_or_changed_pagination_never_advances_checkpoint(self):
        spec = self.pages()
        spec['summary_pages'][0]['response']['next_cursor'] = 'next'
        self.assertEqual(monitor.scan(spec, self.root)['state'], 'needs_more_pages')
        self.assertFalse((self.root / 'state/fireplay/monitor/state.json').exists())
        continuation = {'arguments': {**spec['summary_pages'][0]['arguments'], 'cursor': 'next'},
                        'response': {'items': [], 'serverTime': utc_now()}}
        spec['summary_pages'].append(continuation)
        self.assertEqual(monitor.scan(spec, self.root)['visible_count'], 1)
        previous = self.state()
        broken = copy.deepcopy(spec)
        broken['summary_pages'][1]['arguments']['dept_id'] = 'different-group'
        with self.assertRaisesRegex(WorkflowError, 'exact monitor filters'):
            monitor.scan(broken, self.root)
        self.assertEqual(self.state(), previous)
        broken = copy.deepcopy(spec)
        broken['summary_pages'][1]['response'] = {'isError': True}
        with self.assertRaises(WorkflowError):
            monitor.scan(broken, self.root)
        self.assertEqual(self.state(), previous)

    def test_invalid_historical_code_is_quarantined_not_a_path(self):
        row = {**self.snap['summary']['items'][0], 'code': '../outside'}
        monitor.scan(self.pages([row]), self.root)
        self.assertEqual(self.state()['requirements'][RID]['state'], 'unsupported_code')

    def test_old_new_visibility_is_not_a_fresh_user_request(self):
        monitor.scan(self.pages([]), self.root)
        row = {**self.snap['summary']['items'][0], 'createdAt': '2025-01-01T00:00:00Z'}
        monitor.scan(self.pages([row]), self.root)
        self.assertEqual(self.state()['requirements'][RID]['state'], 'newly_visible_old')
        with self.assertRaisesRegex(WorkflowError, 'backlog'):
            monitor.assess(CODE, self.decision(), self.root)

    def test_real_assessment_registers_without_spending_and_preserves_authority(self):
        monitor.scan(self.pages(), self.root)
        result = monitor.assess(CODE, self.decision(), self.root)
        self.assertEqual(result['state'], 'admitted')
        authority = read_json(self.root / result['authority_path'])
        self.assertEqual(authority['scope_requirement'], CODE)
        self.assertIn(RID, authority['authorization_ref'])
        self.assertEqual(authority['standing_authorization_ref'], self.config['authority']['authorization_ref'])
        self.assertFalse((self.root / 'state/budgets').exists())
        self.assertEqual(len(monitor.status(self.root)['ready_to_dispatch']), 1)
        monitor.assess(CODE, self.decision(), self.root)
        self.assertEqual(len(monitor.status(self.root)['ready_to_dispatch']), 1)

    def test_explicit_in_progress_translation_admits_once_without_resetting_owner_or_budget(self):
        for view in ('brief', 'summary'):
            self.snap[view]['items'][0]['status'] = 'in_progress'
        self.assertEqual(monitor.scan(self.pages(), self.root)['ready_to_dispatch'], [])
        self.assertEqual(monitor.assess(CODE, {**self.decision(), 'authority': self.explicit_authority()}, self.root)['state'],
                         'admitted')
        request_path = self.root / 'state/fireplay' / CODE / 'request.json'
        record = read_json(request_path)
        record['chat'] = {'state': 'ready', 'threadId': THREAD, 'hostId': 'local'}
        record['budget'] = {'batch_id': 'existing-budget'}
        write_json(request_path, record)
        monitor.scan(self.pages(), self.root)
        monitor.assess(CODE, self.decision(), self.root)
        saved = read_json(request_path)
        self.assertEqual(saved['chat'], record['chat'])
        self.assertEqual(saved['budget'], record['budget'])
        self.assertFalse((self.root / 'state/budgets').exists())

    def test_active_and_tracking_checkpoints_never_claim_full_coverage(self):
        monitor.scan(self.pages(), self.root)
        baseline = self.state()
        monitor.scan(self.pages(mode='active'), self.root)
        current = self.state()
        self.assertEqual(current['last_success_at'], baseline['last_success_at'])
        self.assertEqual(current['last_full_scan_id'], baseline['last_full_scan_id'])
        self.assertEqual(current['visible_count'], 1)
        self.assertIn('last_active_success_at', current)
        monitor.scan(self.pages([], mode='tracked', ids=[RID]), self.root)
        current = self.state()
        self.assertEqual(current['last_full_scan_id'], baseline['last_full_scan_id'])
        self.assertIn(RID, current['requirements'])
        self.assertIn(RID, current['tracking_gaps'])
        self.assertEqual(current['requirements'][RID]['state'], 'needs_review')
        pending = {**self.snap['summary']['items'][0], 'status': 'pending_upload'}
        monitor.scan(self.pages([pending], mode='tracked', ids=[RID]), self.root)
        self.assertNotIn(RID, self.state()['tracking_gaps'])
        self.assertEqual(self.state()['requirements'][RID]['row']['status'], 'pending_upload')

    def test_polling_plan_filters_status_and_mode_only_for_discovery(self):
        initial = monitor.scan(root=self.root)
        self.assertTrue(initial['polling']['full_reconciliation_due'])
        self.assertEqual(initial['host_actions'][0]['arguments']['status'], ['not_started'])
        self.assertEqual(initial['host_actions'][0]['arguments']['ai_mode'], 'video_translate')
        self.assertEqual(initial['host_actions'][0]['arguments']['limit'], 40)
        monitor.scan(self.pages(mode='active'), self.root)
        self.assertIsNone(monitor.status(self.root)['last_success_at'])
        monitor.scan(self.pages(), self.root)
        plan = monitor.status(self.root)['polling']
        self.assertFalse(plan['full_reconciliation_due'])
        self.assertNotIn('status', plan['full_reconciliation']['arguments'])
        self.assertNotIn('status', plan['tracking'][0]['arguments'])
        self.assertNotIn('ai_mode', plan['full_reconciliation']['arguments'])
        self.assertNotIn('ai_mode', plan['tracking'][0]['arguments'])
        self.assertEqual(plan['tracking'][0]['arguments']['requirement_ids'], [RID])
        for action in [plan['discovery'], plan['full_reconciliation'], *plan['tracking']]:
            self.assertNotIn('date_from', action['arguments'])
            self.assertNotIn('keyword', action['arguments'])
        state = self.state()
        state['last_full_success_at'] = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        write_json(self.root / 'state/fireplay/monitor/state.json', state)
        self.assertTrue(monitor.status(self.root)['polling']['full_reconciliation_due'])

    def test_partial_active_scan_and_repeated_cursor_do_not_advance_any_checkpoint(self):
        monitor.scan(self.pages(), self.root)
        original = self.state()
        spec = self.pages(mode='active')
        spec['summary_pages'][0]['response']['next_cursor'] = 'again'
        result = monitor.scan(spec, self.root)
        self.assertFalse(result['checkpoint_advanced'])
        self.assertEqual(result['host_actions'][0]['arguments']['status'], ['not_started'])
        self.assertEqual(self.state(), original)
        spec['summary_pages'].append({'arguments': {**self.config['query'], 'cursor': 'again'},
                                      'response': {'items': [], 'serverTime': utc_now(), 'next_cursor': 'again'}})
        with self.assertRaisesRegex(WorkflowError, 'Repeated or invalid'):
            monitor.scan(spec, self.root)
        self.assertEqual(self.state(), original)

    def test_tracked_unknown_ids_and_active_done_rows_are_rejected(self):
        with self.assertRaisesRegex(WorkflowError, 'known locally'):
            monitor.scan(self.pages(mode='tracked', ids=[RID]), self.root)
        done = {**self.snap['summary']['items'][0], 'status': 'done'}
        with self.assertRaisesRegex(WorkflowError, 'active statuses'):
            monitor.scan(self.pages([done], mode='active'), self.root)

    def test_stale_or_truncated_summary_cannot_advance_checkpoint(self):
        monitor.scan(self.pages(), self.root)
        previous = self.state()
        for invalid in ({'serverTime': '2020-01-01T00:00:00Z'}, {'returned': 2},
                        {'query_meta': {'source_limit_reached': True}}, {'next_offset': 40},
                        {'total': 2, 'query_meta': {'total_exact': True}}):
            spec = self.pages(mode='active')
            spec['summary_pages'][0]['response'].update(invalid)
            with self.assertRaises(WorkflowError):
                monitor.scan(spec, self.root)
            self.assertEqual(self.state(), previous)

    def test_row_joins_discovery_when_marked_unstarted_video_translation(self):
        for view in ('brief', 'summary'):
            self.snap[view]['items'][0]['status'] = 'in_progress'
        monitor.scan(self.pages(), self.root)
        for view in ('brief', 'summary'):
            self.snap[view]['items'][0]['status'] = 'not_started'
        result = monitor.scan(self.pages(mode='active'), self.root)
        self.assertEqual(result['needs_review'][0]['code'], CODE)
        monitor.assess(CODE, self.decision(False), self.root)
        self.assertEqual(monitor.scan(self.pages(mode='active'), self.root)['needs_review'], [])

    def test_in_progress_and_wrong_mode_do_not_enter_automatic_discovery(self):
        monitor.scan(self.pages(), self.root)
        monitor.assess(CODE, self.decision(False), self.root)
        self.assertEqual(monitor.scan(self.pages(mode='active'), self.root)['needs_review'], [])
        for changes in ({'status': 'in_progress'}, {'aiMode': 'video_generate'}):
            row = {**self.snap['summary']['items'][0], **changes}
            with self.assertRaises(WorkflowError):
                monitor.scan(self.pages([row], mode='active'), self.root)
            self.assertEqual(monitor.scan(self.pages([row]), self.root)['needs_review'], [])

    def test_brief_recheck_retains_hard_assignee_and_video_filters(self):
        self.config['assignee_mode'] = 'strict'
        self.config['query']['assignee_ids'] = ['b2fbcgab']
        write_json(self.root / 'config/fireplay-monitor.json', self.config)
        result = monitor.scan(self.pages(mode='active'), self.root)
        args = result['needs_review'][0]['host_action']['arguments']
        self.assertEqual(args['assignee_ids'], ['b2fbcgab'])
        self.assertEqual(args['asset_type'], 'video')

    def test_nontranslation_done_and_no_permission_do_not_start(self):
        for case in ('not_translation', 'done', 'no_permission'):
            with self.subTest(case=case):
                for view in ['summary', 'brief']:
                    self.snap[view]['items'][0].update(status='done' if case == 'done' else 'not_started',
                                                     canBindMaterials=case != 'no_permission')
                # Reset only this disposable discovery record between cases.
                state = self.root / 'state/fireplay/monitor/state.json'
                state.unlink(missing_ok=True)
                result = monitor.scan(self.pages(), self.root)
                if case == 'done':
                    self.assertEqual(result['needs_review'], [])
                    self.assertEqual(self.state()['requirements'][RID]['state'], 'not_eligible')
                    continue
                result = monitor.assess(CODE, self.decision(case != 'not_translation'), self.root)
                self.assertIn(result['state'], ('ignored', 'not_eligible'))
                self.assertFalse((self.root / 'state/fireplay' / CODE / 'request.json').exists())

    def test_metadata_change_does_not_restart_historical_work_but_new_title_does(self):
        old = {**self.snap['summary']['items'][0], 'createdAt': '2025-01-01T00:00:00Z', 'updatedAt': '2025-01-01T00:00:00Z'}
        monitor.scan(self.pages([old]), self.root)
        monitor.scan(self.pages(), self.root)
        self.assertEqual(monitor.assess(CODE, self.decision(), self.root)['state'], 'historical_translation_pending')
        self.assertTrue(self.state()['requirements'][RID]['decision']['is_translation'])
        self.assertEqual(monitor.status(self.root)['historical_translation_candidates'][0]['code'], CODE)
        self.assertFalse((self.root / 'state/fireplay' / CODE / 'request.json').exists())
        for view in ['summary', 'brief']:
            self.snap[view]['items'][0]['title'] = 'new product 翻译'
        monitor.scan(self.pages(), self.root)
        self.assertEqual(monitor.assess(CODE, self.decision(), self.root)['state'], 'admitted')

    def test_targeted_baseline_recheck_keeps_real_translation_pending_without_starting_it(self):
        old = {**self.snap['summary']['items'][0], 'createdAt': '2025-01-01T00:00:00Z'}
        monitor.scan(self.pages([old]), self.root)
        result = monitor.assess(CODE, {**self.decision(), 'recheck': True}, self.root)
        self.assertEqual(result['state'], 'historical_translation_pending')
        self.assertEqual(monitor.status(self.root)['ready_to_dispatch'], [])
        self.assertFalse((self.root / 'state/budgets').exists())

    def test_refresh_registered_requirement_preserves_direct_user_interpretation_and_authority(self):
        from video_localizer import fireplay
        for view in ['summary', 'brief']:
            self.snap[view]['items'][0]['locales'] = ['kr', 'es']
        monitor.scan(self.pages(), self.root)
        interpretation = {'authorization_ref': 'actual-user-direct-request', 'source_quote': 'offline direct fixture',
                          'quantity_mode': 'one_per_locale', 'targets': ['ko', 'es']}
        fireplay.register(CODE, self.snap, interpretation, self.root)
        authority_path = self.root / 'state/fireplay' / CODE / 'monitor-authority.json'
        original = {'authority': 'user', 'authorization_ref': 'actual-user-direct-request', 'source_quote': 'offline fixture'}
        write_json(authority_path, original)
        self.assertEqual(monitor.assess(CODE, self.decision(), self.root)['state'], 'admitted')
        self.assertEqual(read_json(authority_path), original)
        self.assertEqual(read_json(authority_path.parent / 'request.json')['decision'], interpretation)

    def explicit_authority(self):
        return {'authority': 'user', 'authorization_ref': 'actual-user-selection:' + CODE,
                'source_quote': 'Start these explicitly selected requirements separately',
                'source_thread_id': THREAD, 'user_request': 'Start ' + CODE,
                'scope_requirement': CODE, 'requirement_id': RID, 'mode': 'first'}

    def configure_conditional_intake(self):
        person = self.config['assignees'][0]['id']
        self.config['conditional_intakes'] = [{'code': CODE, 'requirement_id': RID,
                                             'assignee_id': person, 'authority': self.explicit_authority()}]
        write_json(self.root / 'config/fireplay-monitor.json', self.config)
        return person

    def test_conditional_assignment_releases_history_even_without_timestamp_change(self):
        person = self.configure_conditional_intake()
        for view in ('brief', 'summary'):
            self.snap[view]['items'][0].update(assigneeIds=['other-person'], createdAt='2025-01-01T00:00:00Z')
        initial = monitor.scan(self.pages(), self.root)
        self.assertEqual(initial['needs_review'][0]['code'], CODE)
        self.assertEqual(monitor.assess(CODE, self.decision(), self.root)['state'], 'waiting_for_assignment')
        s = monitor.status(self.root)
        self.assertEqual(s['historical_review_required'], [])
        self.assertEqual(s['waiting_for_assignment'][0]['assignee_id'], person)
        self.assertFalse((self.root / 'state/fireplay' / CODE / 'request.json').exists())
        for view in ('brief', 'summary'):
            self.snap[view]['items'][0]['assigneeIds'] = ['other-person', person]
        # Same title, body, status and updatedAt; the assignment itself is material.
        self.assertEqual(monitor.scan(self.pages(), self.root)['needs_review'][0]['code'], CODE)
        r = monitor.assess(CODE, self.decision(), self.root)
        self.assertEqual(r['state'], 'admitted')
        self.assertEqual(read_json(self.root / r['authority_path']), self.explicit_authority())
        self.assertFalse((self.root / 'state/budgets').exists())
        self.assertEqual(len(monitor.status(self.root)['ready_to_dispatch']), 1)
        monitor.assess(CODE, self.decision(), self.root)
        self.assertEqual(len(monitor.status(self.root)['ready_to_dispatch']), 1)

    def test_conditional_assignment_still_requires_eligibility(self):
        self.configure_conditional_intake()
        for status, permission in [('done', True), ('pending_upload', True), ('not_started', False), ('in_progress', False)]:
            with self.subTest(status=status, permission=permission):
                for view in ('brief', 'summary'):
                    self.snap[view]['items'][0].update(status=status, canBindMaterials=permission)
                monitor.scan(self.pages(), self.root)
                self.assertEqual(monitor.assess(CODE, self.decision(), self.root)['state'], 'not_eligible')
        self.assertFalse((self.root / 'state/fireplay' / CODE / 'request.json').exists())

    def test_conditional_rule_does_not_become_global_assignee_filter(self):
        self.configure_conditional_intake()
        other = copy.deepcopy(self.snap)
        other_code = 'MOG-20261027-999'
        for view in ('brief', 'summary'):
            other[view]['items'][0].update(id=MID, code=other_code, assigneeIds=['other-person'])
        monitor.scan(self.pages(other['summary']['items']), self.root)
        spec = {**self.decision(), 'snapshot': other}
        self.assertEqual(monitor.assess(other_code, spec, self.root)['state'], 'admitted')

    def test_explicit_selection_releases_pending_without_spending_or_reopening_budget(self):
        old = {**self.snap['summary']['items'][0], 'createdAt': '2025-01-01T00:00:00Z'}
        monitor.scan(self.pages([old]), self.root)
        monitor.assess(CODE, {**self.decision(), 'recheck': True}, self.root)
        pending = monitor.status(self.root)['historical_review_required'][0]
        self.assertEqual(pending['code'], CODE)
        self.assertIn('ask the owner once', pending['next_action'])
        authority = self.explicit_authority()
        spec = {**self.decision(), 'authority': authority}
        result = monitor.assess(CODE, spec, self.root)
        self.assertEqual(result['state'], 'admitted')
        self.assertEqual(read_json(self.root / result['authority_path']), authority)
        self.assertEqual(monitor.status(self.root)['historical_review_required'], [])
        p = self.root / 'state/fireplay' / CODE / 'request.json'
        record = read_json(p)
        record.update(budget='keep-original', chat={'state': 'ready', 'threadId': THREAD})
        write_json(p, record)
        monitor.assess(CODE, spec, self.root)
        self.assertEqual(read_json(p)['budget'], 'keep-original')
        self.assertEqual(read_json(p)['chat']['threadId'], THREAD)
        self.assertFalse((self.root / 'state/budgets').exists())

    def test_wrong_or_incomplete_explicit_authority_cannot_release_history(self):
        old = {**self.snap['summary']['items'][0], 'createdAt': '2025-01-01T00:00:00Z'}
        monitor.scan(self.pages([old]), self.root)
        for field, value in [('scope_requirement', 'MOG-20261027-999'),
                             ('requirement_id', MID), ('source_quote', '')]:
            with self.subTest(field=field):
                authority = {**self.explicit_authority(), field: value}
                with self.assertRaises(WorkflowError):
                    monitor.assess(CODE, {**self.decision(), 'authority': authority}, self.root)
        self.assertFalse((self.root / 'state/fireplay' / CODE / 'request.json').exists())

    def test_explicit_history_does_not_bypass_done_permission_or_content_revision(self):
        for status, allowed in [('done', True), ('pending_upload', True), ('not_started', False), ('in_progress', False)]:
            for view in ('brief', 'summary'):
                self.snap[view]['items'][0].update(status=status, canBindMaterials=allowed)
            monitor.scan(self.pages(), self.root)
            r = monitor.assess(CODE, {**self.decision(), 'authority': self.explicit_authority()}, self.root)
            self.assertEqual(r['state'], 'not_eligible')
        self.assertFalse((self.root / 'state/fireplay' / CODE / 'request.json').exists())

    def test_historical_completed_is_not_a_pending_question_and_real_body_revision_admits(self):
        old = {**self.snap['summary']['items'][0], 'createdAt': '2025-01-01T00:00:00Z'}
        monitor.scan(self.pages([old]), self.root)
        for view in ('brief', 'summary'):
            self.snap[view]['items'][0]['status'] = 'done'
        self.assertEqual(monitor.assess(CODE, {**self.decision(), 'recheck': True}, self.root)['state'], 'not_eligible')
        self.assertEqual(monitor.status(self.root)['historical_review_required'], [])
        for view in ('brief', 'summary'):
            self.snap[view]['items'][0].update(status='not_started', updatedAt=utc_now())
        self.snap['brief']['items'][0]['description'] += '\nNew actual content revision'
        monitor.scan(self.pages(), self.root)
        self.assertEqual(monitor.assess(CODE, self.decision(), self.root)['state'], 'admitted')

    def test_existing_content_revision_preserves_chat_and_budget(self):
        monitor.scan(self.pages(), self.root)
        monitor.assess(CODE, self.decision(), self.root)
        p = self.root / 'state/fireplay' / CODE / 'request.json'
        record = read_json(p)
        record.update(budget='original-budget', chat={'state': 'ready', 'threadId': THREAD})
        write_json(p, record)
        for view in ['summary', 'brief']:
            self.snap[view]['items'][0].update(title='another product 翻译', updatedAt=utc_now())
        monitor.scan(self.pages(), self.root)
        result = monitor.assess(CODE, {**self.decision(), 'authority': self.explicit_authority()}, self.root)
        self.assertEqual(result['state'], 'needs_revision_review')
        self.assertEqual(read_json(p)['budget'], 'original-budget')
        self.assertEqual(read_json(p)['chat']['threadId'], THREAD)

    def test_reviewed_queue_revision_accepts_new_scope_without_creating_budget(self):
        monitor.scan(self.pages(), self.root)
        monitor.assess(CODE, self.decision(), self.root)
        p = self.root / 'state/fireplay' / CODE / 'request.json'
        old = read_json(p)
        self.snap['brief']['items'][0]['description'] += '\nUpdated actual copy'
        self.assertEqual(monitor.assess(CODE, self.decision(), self.root)['state'], 'needs_revision_review')
        spec = self.decision()
        spec['decision'].update(reviewed_content_version=old['content_version'], targets=['es', 'pt', 'fr'])
        spec['decision']['source_targets'] = {old['videos'][0]['source_url']: ['es', 'pt', 'fr']}
        self.assertEqual(monitor.assess(CODE, spec, self.root)['state'], 'admitted')
        new = read_json(p)
        self.assertCountEqual(new['targets'], ['es', 'pt', 'fr'])
        self.assertCountEqual(new['videos'][0]['targets'], ['es', 'pt', 'fr'])
        self.assertEqual(new['decision']['source_targets'], spec['decision']['source_targets'])
        self.assertEqual(read_json(self.root / new['revision_history'][0]['path']), old)
        self.assertFalse((self.root / 'state/budgets').exists())

    def test_agent_resolves_unparsed_multilingual_brief_before_production(self):
        for view in ('brief', 'summary'):
            self.snap[view]['items'][0]['title'] = ''
            self.snap[view]['items'][0]['locales'] = []
        self.snap['brief']['items'][0]['description'] = 'family time [es/pt] https://www.youtube.com/watch?v=abcdefghijk'
        monitor.scan(self.pages(), self.root)
        spec = {'snapshot': self.snap, 'decision': {'is_translation': True,
                'reason': 'Actual multilingual source video', 'evidence': ['brief.description']}}
        self.assertEqual(monitor.assess(CODE, spec, self.root)['state'], 'needs_information')
        spec['decision']['targets'] = ['es', 'pt']
        self.assertEqual(monitor.assess(CODE, spec, self.root)['state'], 'admitted')
        record = read_json(self.root / 'state/fireplay' / CODE / 'request.json')
        self.assertEqual(record['targets'], ['es', 'pt'])
        self.assertEqual(record['videos'][0]['targets'], ['es', 'pt'])
        self.assertEqual(record['interpretation_history'][0]['targets'], [])
        self.assertFalse((self.root / 'state/budgets').exists())

    def test_missing_language_resolution_does_not_touch_funded_or_dispatched_record(self):
        from video_localizer import fireplay
        for view in ('brief', 'summary'):
            self.snap[view]['items'][0].update(title='', locales=[])
        self.snap['brief']['items'][0]['description'] = 'family time [es/pt] https://www.youtube.com/watch?v=abcdefghijk'
        decision = {'authorization_ref': 'actual-human-scope', 'source_quote': 'Actual request',
                    'quantity_mode': 'one_per_locale'}
        fireplay.register(CODE, self.snap, decision, self.root)
        path = self.root / 'state/fireplay' / CODE / 'request.json'
        pristine = read_json(path)
        for field, value in [('budget', 'original-budget'), ('chat', {'state': 'unknown'})]:
            with self.subTest(field=field):
                old = {**pristine, field: value}
                write_json(path, old)
                with self.assertRaisesRegex(WorkflowError, 'revision review'):
                    fireplay.register(CODE, self.snap, {**decision, 'targets': ['es', 'pt']}, self.root)
                self.assertEqual(read_json(path), old)

    def test_independent_requirement_budgets_even_for_identical_source_bytes(self):
        original = self.root / 'source.mp4'
        original.write_bytes(b'synthetic identical original')
        records = []
        with patch('video_localizer.media.probe', return_value={'duration': 8}):
            for code in [CODE, 'MOG-20261027-999']:
                authority = {'authority': 'user', 'authorization_ref': 'test-standing:' + code,
                             'scope_requirement': code, 'mode': 'first', 'user_request': 'Explicit per-requirement fixture',
                             'source': str(original), 'targets': ['es', 'pt']}
                record = budgets.open_request(authority, self.root)
                self.assertEqual(budgets.open_request(authority, self.root)['id'], record['id'])
                run = self.root / 'runs' / (code+'-01')
                run.mkdir(parents=True)
                shutil.copyfile(original, run / 'source.mp4')
                from video_localizer.common import file_hash
                write_json(run / 'run.json', {'source': 'source.mp4', 'source_sha256': file_hash(original)})
                write_json(run / 'inputs/request.json', {'target_language': 'es'})
                write_json(run / 'inputs/fireplay.json', {'code': code})
                self.assertEqual(budgets.bind(run)['id'], record['id'])
                records.append(record)
        self.assertNotEqual(records[0]['id'], records[1]['id'])
        self.assertEqual([r['credit_limit'] for r in records], [120, 120])

    def test_publication_followup_deduplicates_unknown_and_real_receipts(self):
        from video_localizer import fireplay
        monitor.scan(self.pages(), self.root)
        monitor.assess(CODE, self.decision(), self.root)
        fireplay.chat(CODE, {'title': CODE, 'threadId': THREAD}, root=self.root)
        record_path = self.root / 'state/fireplay' / CODE / 'request.json'
        record = read_json(record_path)
        self.assertEqual(monitor.followups(self.root)[0]['production_initialization'], 'not_initialized')
        record['videos'][0].update(members=['fixture-es','fixture-ko'], source={'sha256':'a'*64})
        write_json(record_path, record)
        entries = [{'origin_run_id':'fixture-'+lang,'target_language':lang,'source_sha256':'a'*64,
                    'status':'delivered','technical_decision':'pass'} for lang in ['es','ko']]
        write_json(self.root / 'outputs/index.json', {'entries':entries})
        task = monitor.followups(self.root)[0]
        self.assertEqual(task['production_initialization'], 'initialized')
        first = monitor.signal({'key':task['key']}, self.root)
        self.assertEqual(first['state'], 'unknown')
        prompt = first['host_action']['arguments']['prompt']
        self.assertIn(f'fireplay-status {CODE}', prompt)
        self.assertIn("将已就绪语种 ['es', 'ko'] 纳入", prompt)
        self.assertIn('整批就绪或符合部分回传条件时执行 fireplay-return', prompt)
        self.assertIn('agent/workflows/fireplay-execution.md', prompt)
        self.assertNotIn(fireplay.continuous_execution_instruction(self.root), prompt)
        self.assertEqual(monitor.signal({'key':task['key']}, self.root), first)
        with self.assertRaisesRegex(WorkflowError, 'another chat'):
            monitor.signal({'key':task['key'],'response':{'threadId':RID}}, self.root)
        self.assertEqual(monitor.signal({'key':task['key'],'response':{'threadId':THREAD}}, self.root)['state'], 'sent')
        entries[0].update(status='delivered_with_issues',technical_decision='revise')
        write_json(self.root / 'outputs/index.json', {'entries':entries})
        pending = monitor.followups(self.root)[0]
        self.assertEqual(pending['action'], 'auto_return')
        self.assertEqual(pending['review_locales'], ['es'])
        self.assertEqual(pending['ready_locales'], ['ko'])
        write_json(self.root/'state/fireplay'/CODE/'user-approved-return-1.json', {'state':'returned_user_approved'})
        self.assertTrue(monitor.followups(self.root))
        write_json(self.root/'state/fireplay'/CODE/'user-approved-return-1.json', {
                   'state':'returned_user_approved', 'requirement_id':RID,
                   'items':[{'locale':lang,'material_id':MID,'bound_verified':True} for lang in ['es','ko']]})
        self.assertEqual(monitor.followups(self.root)[0]['action'], 'verify_completion')

    def test_production_followup_prompts_for_first_actual_production_action(self):
        from video_localizer import fireplay
        monitor.scan(self.pages(), self.root)
        monitor.assess(CODE, self.decision(), self.root)
        fireplay.chat(CODE, {'title': CODE, 'threadId': THREAD}, root=self.root)
        task = monitor.followups(self.root)[0]
        prompt = monitor.signal({'key': task['key']}, self.root)['host_action']['arguments']['prompt']
        self.assertIn(f'fireplay-start {CODE} AUTHORITY --video 1', prompt)
        path = self.root / 'state/fireplay' / CODE / 'request.json'
        record = read_json(path)
        record['videos'][0]['members'] = ['fixture-es', 'fixture-ko']
        write_json(path, record)
        with patch.object(monitor, 'followups', return_value=[{**monitor.followups(self.root)[0], 'key': 'initialized'}]):
            prompt = monitor.signal({'key': 'initialized'}, self.root)['host_action']['arguments']['prompt']
        self.assertIn('fast-register', prompt)
        self.assertNotIn('fireplay-start', prompt)

    def test_cli_and_mcp_monitor_status(self):
        r = subprocess.run([sys.executable, 'bin/va.py', 'fireplay-monitor', 'scan'],cwd=PROJECT,capture_output=True,text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)['state'], 'needs_summary')
        request = {'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'localizer_fireplay_monitor','arguments':{'action':'scan'}}}
        r = subprocess.run([sys.executable,'bin/mcp_server.py'],cwd=PROJECT,input=json.dumps(request)+'\n',capture_output=True,text=True)
        self.assertFalse(json.loads(r.stdout)['result']['isError'])

    def test_partial_return_monitors_only_remaining_locale_without_reopening_accepted_media(self):
        from video_localizer import fireplay
        monitor.scan(self.pages(), self.root)
        monitor.assess(CODE, self.decision(), self.root)
        fireplay.chat(CODE, {'title': CODE, 'threadId': THREAD}, root=self.root)
        folder = self.root / 'state/fireplay' / CODE
        record = read_json(folder / 'request.json')
        record['videos'][0].update(members=['fixture-es', 'fixture-ko'], source={'sha256': 'a'*64})
        write_json(folder / 'request.json', record)
        write_json(folder / 'return-1.json', {'state': 'returned', 'pending_locales': ['ko'],
                   'packages': [{'locale': 'es', 'sha256': 'b'*64}], 'operations': {
                       'bind': {'state': 'verified'}, 'import-1': {'state':'verified','result': {'material_id': MID}},
                       'verify-1': {'state':'verified'}}})
        entries = [{'origin_run_id': 'fixture-'+lang, 'target_language': lang, 'source_sha256': 'a'*64,
                    'status': 'delivered', 'video_sha256': ('b' if lang == 'es' else 'c')*64}
                   for lang in ['es', 'ko']]
        write_json(self.root / 'outputs/index.json', {'entries': entries})
        first = monitor.followups(self.root)[0]
        # A changed already-bound Spanish candidate must not change the pending
        # Korean task identity or cause the accepted Spanish file to be resent.
        entries[0]['video_sha256'] = 'd'*64
        write_json(self.root / 'outputs/index.json', {'entries': entries})
        self.assertEqual(monitor.followups(self.root)[0]['key'], first['key'])
        entries[1]['status'] = 'delivered_with_issues'
        write_json(self.root / 'outputs/index.json', {'entries': entries})
        write_json(folder / 'publication-reviews' / ('c'*64 + '.json'), {'decision': 'blocked'})
        self.assertEqual(monitor.followups(self.root)[0]['action'], 'resolve_delivery_blockers')
        write_json(self.root / 'state/storage-closed/fixture-ko.json',
                   {'run': 'fixture-ko', 'video_sha256': 'c'*64})
        paused = monitor.followups(self.root)[0]
        self.assertEqual(paused['action'], 'await_manual_repair')
        self.assertEqual(paused['signal_state'], 'paused')
        with self.assertRaisesRegex(WorkflowError, 'paused'):
            monitor.signal({'key': paused['key']}, self.root)
        from video_localizer.fireplay_parallel import active_sources
        self.assertNotIn((record['requirement_id'], 1), active_sources(self.root))
        (self.root / 'state/storage-closed/fixture-ko.json').unlink()
        self.assertEqual(monitor.followups(self.root)[0]['action'], 'resolve_delivery_blockers')
        self.assertIn((record['requirement_id'], 1), active_sources(self.root))


if __name__ == '__main__':
    unittest.main()
