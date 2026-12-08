"""Demand grain, evidence, recovery, ETA cohorts and concurrent ownership."""
import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'workbench'))
from collector import Collector, event_files
from store import Store
from video_localizer.ledger import Conflict, Ledger, digest, seconds


def sha(value):
    return hashlib.sha256(value).hexdigest()


class LedgerTests(unittest.TestCase):
    def setUp(self):
        folder = Path(__file__).resolve().parents[1] / 'work/test-tmp'
        folder.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix='ledger-', dir=folder)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root)
        self.collector = Collector(self.root, self.store)
        self.ledger = self.collector.ledger
        self.put('AGENTS.md', b'fixture')
        self.entries = []

    def put(self, path, data):
        path = self.root/path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data,bytes) else json.dumps(data).encode())

    def test_event_file_scan_detects_changes_without_following_links(self):
        self.put('state/timing/run/record.json', {'id': 'old'})
        self.put('state/ledger/inbox/event.json', {'id': 'event'})
        original = dict(event_files(self.store, 'state/timing', True))
        self.assertEqual(set(original), {'state/timing/run/record.json'})
        self.put('state/timing/run/record.json', {'id': 'new longer value'})
        self.assertNotEqual(dict(event_files(self.store, 'state/timing', True)), original)
        (self.root / 'state/ledger/inbox/linked.json').symlink_to(self.root / 'state/timing/run/record.json')
        self.assertEqual(set(dict(event_files(self.store, 'state/ledger/inbox', False))),
                         {'state/ledger/inbox/event.json'})

    def fixture(self):
        videos = []
        for index in [1,2]:
            source = sha(('source'+str(index)).encode())
            members = [f'ACM-20261027-001-{index}-{i:02}' for i in [1,2,3]]
            for name,locale in zip(members,['es','fr','ja']):
                base='runs/'+name
                self.put(base+'/run.json', {'id':name,'source_sha256':source,'created_at':'2026-10-27T08:01:00Z'})
                self.put(base+'/inputs/request.json', {'target_language':locale})
            batch={'id':f'ACM-20261027-001-{index}','source_sha256':source,'request_budget':'budget','members':members,'targets':['es','fr','ja']}
            self.put('state/batches/'+batch['id']+'.json',batch)
            videos.append({'index':index,'title':batch['id'],'source':{'sha256':source},'targets':['es','fr','ja'],'members':members})
        self.put('state/budgets/budget.json', {'id':'budget','created_at':'2026-10-27T08:00:00Z','authorization_ref':'human-uuid','runs':{n:v['source']['sha256'] for v in videos for n in v['members']}})
        self.fireplay={'code':'ACM-20261027-001','requirement_id':'req1','content_version':'v1','targets':['es','fr','ja'],
                       'created_at':'2026-10-27T07:59:00Z','budget':'budget','videos':videos,'blockers':[],
                       'snapshot':{'row':{'createdAt':'2026-10-27T07:00:00Z'},'brief':{}}}
        self.put('state/fireplay/ACM-20261027-001/request.json', self.fireplay)

    def delivery(self, index, locale, status='delivered_with_issues', audio=None):
        v=self.fireplay['videos'][index-1]
        n=v['members'][['es','fr','ja'].index(locale)]
        folder=f'outputs/test/{n}'
        video=b'encoded '+n.encode()
        metadata={'origin_run_id':n,'source_sha256':v['source']['sha256'],'target_language':locale,
                  'video_sha256':sha(video),'status':status,'technical_decision':'pass' if status=='delivered' else 'revise'}
        self.put(folder+'/final.mp4',video)
        self.put(folder+'/manifest.json',{'kind':'delivery','metadata':metadata})
        self.put(folder+'/payload/inputs/request.json',{'target_language':locale,'require_target_audio':bool(audio)})
        self.put(folder+'/payload/analysis/inventory.json',{'audio':{'has_speech':bool(audio)}})
        self.put(folder+'/payload/outputs/completion.json',{'speech_mode':audio or 'none','completed_at':'2026-10-27T09:00:00Z'})
        self.entries.append({**metadata,'package':folder,'manifest_sha256':self.store.sha(folder+'/manifest.json'),'archived_at':'2026-10-27T09:01:00Z'})
        self.put('outputs/index.json', {'entries':self.entries})

    def req(self):
        return next(r for r in self.ledger.view()['requirements'] if r['id']=='fireplay:req1')

    def action(self,action,**kwargs):
        return self.ledger.action(action,{'requirement_id':'fireplay:req1',**kwargs},'op-'+__import__('uuid').uuid4().hex)

    def test_upload_progress_requires_current_receipts_and_flags_only_publication_blocks(self):
        self.fixture()
        self.delivery(1, 'es')
        self.delivery(1, 'fr')
        request_path = 'state/fireplay/ACM-20261027-001/request.json'
        review_folder = 'state/fireplay/ACM-20261027-001/publication-reviews'
        for entry, decision in zip(self.entries, ('bounded_best_available_acceptable', 'blocked_major_or_incomplete')):
            self.put(f'{review_folder}/{entry["video_sha256"]}.json', {'decision': decision})
        check_path = 'state/fireplay/ACM-20261027-001/completion-check.json'
        check = {'requirement_id': 'req1', 'code': self.fireplay['code'], 'content_version': 'v1',
                 'request_sha256': self.store.sha(request_path), 'complete': False,
                 'expected_count': 6, 'verified_count': 1, 'verified': [{'video_index': 1, 'locale': 'es'}]}
        self.put(check_path, check)
        self.collector.sync()

        row = self.req()
        self.assertEqual(row['output_count'], 2)
        self.assertEqual(row['issue_count'], 2)
        self.assertEqual(row['platform']['verified'], 1)
        self.assertEqual(row['publication_blocked_count'], 1)
        self.assertEqual(row['progress_state'], 'blocked')
        tasks = self.ledger.detail(row['id'])['tasks']
        self.assertEqual([(task['video_id'], task['locale']) for task in tasks if task.get('publication_blocked')],
                         [('video:1', 'fr')])
        self.assertIsNone(row['complete_at'])

        self.put(request_path, {**self.fireplay, 'content_version': 'v2'})
        self.collector.sync()
        self.assertEqual(self.req()['platform']['state'], 'stale')
        self.assertIsNone(self.req()['platform']['verified'])

    def test_project_cohort_and_abnormal_duration_keep_original_records(self):
        self.fixture()
        for index in (1, 2):
            for locale in ('es', 'fr', 'ja'):
                self.delivery(index, locale)
        self.collector.sync()
        incident = dict(self.req(), id='fireplay:incident', code='ACM-20261027-002')
        current = dict(self.req(), id='fireplay:current', code='ACM-20261027-003',
                       received_at='2026-10-27T08:00:00Z')
        for row in (incident, current):
            row.update(first_scope_output_at=row['first_complete_at'])
        self.ledger.reconcile([self.req(), incident, current], [], {})
        self.put('config/ledger.json', {'cohort': {'started_at': '2026-10-27T08:00:00Z'}})
        self.put('state/ledger/cohort-overrides.json', {
            'time_exclusions': {incident['id']: {'reason': 'provider incident', 'source': 'fixture'}}
        })

        self.ledger.update_benchmark()
        self.assertEqual({row['id'] for row in self.ledger.view(current_only=True)['requirements']},
                         {incident['id'], current['id']})
        self.assertEqual(self.ledger.detail('fireplay:req1')['requirement']['code'], self.fireplay['code'])
        self.assertEqual(self.ledger.detail(incident['id'])['requirement']['first_complete_at'],
                         incident['first_complete_at'])
        metrics = self.ledger.metrics(at='2026-10-27T12:00:00Z', days=1)
        self.assertEqual(metrics['completed_in_period'], 2)
        self.assertEqual(metrics['cycle_samples'], 1)
        self.assertEqual(metrics['cycle_median_seconds'], 3600)
        timing = self.ledger.historical_timing(self.ledger.view(current_only=True)['requirements'], metrics,
                                              at='2026-10-27T12:00:00Z')
        self.assertEqual([row['id'] for row in timing['requests']], [current['id']])
        self.assertIsNone(timing['requests'][0]['seconds_per_language'])
        benchmark = self.ledger.benchmark()
        self.assertEqual(benchmark['completed_samples'], 2)
        self.assertEqual(benchmark['comparable_samples'], 1)
        self.assertEqual(benchmark['cohorts'][0]['median_first_cycle_seconds'], 3600)
        cases = {sample['requirement_id']: sample for sample in benchmark['samples']}
        self.assertEqual(cases[incident['id']]['time_exclusion']['reason'], 'provider incident')
        self.assertEqual(cases[incident['id']]['timing']['received_to_first_output_seconds'], 3660)

    def test_benchmark_source_profiles_do_not_repeat_duration_and_keep_conflicts(self):
        self.fixture()
        self.put('config/content-features.json', {'aliases': {'multi_speaker': 'multi_character_dialogue'}})
        for video in self.fireplay['videos']:
            for run in video['members']:
                self.put('runs/'+run+'/analysis/media.json', {'duration': 25})
                self.put('runs/'+run+'/analysis/inventory.json', {'content_features': ['multi_speaker']})
        self.collector.sync()
        profiles = self.req()['benchmark_sources']
        self.assertEqual(len(profiles), 2)
        self.assertEqual(sum(v['duration_seconds'] for v in profiles), 50)
        self.assertEqual(profiles[0]['content_features'], ['multi_character_dialogue'])
        one = self.fireplay['videos'][0]['members'][0]
        self.put('runs/'+one+'/analysis/media.json', {'duration': 35})
        self.collector.sync()
        self.assertIsNone(self.req()['benchmark_sources'][0]['duration_seconds'])
        self.assertEqual(self.req()['benchmark_sources'][1]['duration_seconds'], 25)

    def test_managed_lean_index_retired_runs_and_expired_history(self):
        import shutil
        self.fixture()
        for index in [1, 2]:
            for locale in ['es', 'fr', 'ja']:
                self.delivery(index, locale)
        # Migrate entries to the real managed layout, retaining JSON but no source.
        self.collector.sync()
        for entry in self.entries:
            old = entry['package']
            entry['package'] = 'outputs/.packages/ACM/' + entry['target_language'] + '/' + entry['origin_run_id']
            target = self.root/entry['package']
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(self.root/old, target)
        self.put('state/delivery-index.json', {'entries': self.entries})
        (self.root/'outputs/index.json').unlink()
        shutil.rmtree(self.root/'runs')
        self.collector.sync()
        self.assertEqual(self.req()['output_count'], 6)
        self.assertEqual(self.req()['state'], 'complete')
        first = self.req()['first_complete_at']
        for entry in self.entries:
            shutil.rmtree(self.root/entry['package'])
            entry['expired_at'] = '2026-11-01T00:00:00Z'
        self.put('state/delivery-index.json', {'entries': self.entries})
        self.collector.sync()
        self.assertEqual(self.req()['first_complete_at'], first)
        self.assertEqual(self.req()['output_count'], 0)
        self.assertEqual(self.req()['state'], 'expired')
        metrics = self.ledger.metrics(at='2026-10-27T12:00:00Z', days=1)
        timing = self.ledger.historical_timing([self.req()], metrics, at='2026-10-27T12:00:00Z')
        sample, = timing['requests']
        self.assertEqual(sample['language_groups'], [{'video_count': 2, 'language_count': 3}])
        self.assertIsNone(sample['seconds_per_language'])
        self.assertEqual(self.ledger.metrics()['open'], 0)
        self.assertTrue(all(not t['output_available'] for t in self.store.snapshot()['tasks']))

    def test_execution_adds_production_and_upload_without_queue_or_reminder_gaps(self):
        self.fixture()
        self.collector.sync()
        row = self.req()
        locales = ['ar', 'en', 'es', 'fr', 'id', 'ja', 'ko', 'vi']
        scope = [{'video_id': f'video:{index}', 'source_sha256': str(index), 'targets': locales}
                 for index in range(1, 4)]
        row.update(scope=scope, scope_id=digest(scope), task_count=24,
                   first_started_at='2026-10-27T08:00:00Z', first_scope_output_at='2026-10-27T09:00:00Z',
                   platform={'state': 'verified', 'verified': 24, 'platform_read_at': '2026-10-27T11:10:00Z'})
        self.ledger.reconcile([row], [], {})
        with self.ledger.connection(True) as db:
            for kind, minute in [('block', 15), ('block', 17), ('resume', 25)]:
                self.ledger.event(db, f'{kind}-{minute}', kind, {'scope_id': row['scope_id']},
                                  row['id'], occurred=f'2026-10-27T08:{minute:02}:00Z')
            self.ledger.event(db, 'previous-scope', 'block', {'scope_id': 'previous'},
                              row['id'], occurred='2026-10-27T08:30:00Z')

        def stamp(time):
            return seconds(f'2026-10-27T{time}:00Z')

        turns = [(stamp('07:50'), stamp('09:00'), [(stamp('08:20'), stamp('08:30'))]),
                 (stamp('08:40'), stamp('08:50'), []),
                 (stamp('11:05'), stamp('11:18'), [])]
        clock = '2026-10-27T12:00:00Z'
        metrics = self.ledger.metrics(at=clock, days=1)
        video_turns = {'video:1': turns[:1], 'video:2': turns[1:2], 'video:3': turns[2:]}
        timing = self.ledger.historical_timing([self.req()], metrics, at=clock,
                                               execution_windows=lambda row, cutoff: (turns, video_turns))
        sample, = timing['requests']
        self.assertEqual(sample['language_groups'], [{'video_count': 3, 'language_count': 8}])
        self.assertEqual((sample['execution_seconds'], sample['seconds_per_language']), (3000, 56.25))
        self.assertEqual(timing['execution_median_seconds'], 3000)
        pending = {**self.req(), 'scope_id': 'different-scope', 'platform': {'state': 'partial', 'verified': 23}}
        timing = self.ledger.historical_timing([pending], metrics, at=clock,
                                               execution_windows=lambda row, cutoff: self.fail('Incomplete delivery must not read chats'))
        self.assertIsNone(timing['requests'][0]['seconds_per_language'])

    def test_completed_efficiency_is_sampled_once_even_with_new_verification_or_missing_logs(self):
        self.fixture()
        self.collector.sync()
        base = {**self.req(), 'scope_first_started_at': '2026-10-27T08:00:00Z',
                'scope_first_complete_at': '2026-10-27T09:00:00Z', 'task_count': 2,
                'scope': [{'video_id': 'video:1', 'targets': ['es', 'fr']}]}
        early = seconds('2026-10-27T09:10:00Z')
        late = seconds('2026-10-27T11:00:00Z')
        start = seconds(base['scope_first_started_at'])
        platform = {'state': 'closed', 'verified': 2, 'first_verified_at': '2026-10-27T09:10:00Z',
                    'platform_read_at': '2026-10-27T11:00:00Z'}
        row = {**base, 'scope_id': 'closed-scope', 'platform': platform}
        no_log = {**row, 'id': 'fireplay:unavailable'}
        clock = '2026-10-27T12:00:00Z'
        metrics = self.ledger.metrics(at=clock, days=1)
        calls = []

        def windows(requirement, cutoff):
            calls.append((requirement['id'], cutoff))
            return ([], {}) if requirement is no_log else ([(start, early, []), (early + 60, late, [])], {})

        first = self.ledger.historical_timing([row, no_log], metrics, at=clock, execution_windows=windows)
        self.assertEqual(calls, [(row['id'], early), (no_log['id'], early)])
        self.assertEqual([item['execution_seconds'] for item in first['requests']], [4200, None])
        self.assertEqual([item['seconds_per_language'] for item in first['requests']], [2100, None])
        fresh_ledger = Ledger(self.root)
        changed = {**row, 'platform': {'state': 'partial', 'verified': 1}, 'threads': [{'threadId': 'new'}]}
        second = fresh_ledger.historical_timing([changed, no_log], metrics, at=clock,
                                                execution_windows=lambda row, cutoff: self.fail('Frozen chat was re-read'))
        self.assertEqual(first, second)

    def test_two_hour_stop_counts_only_the_two_ten_minute_execution_segments(self):
        self.fixture()
        self.collector.sync()
        clock = '2026-10-27T12:00:00Z'
        row = {**self.req(), 'origin': 'local', 'scope_first_started_at': '2026-10-27T08:00:00Z',
               'scope_first_complete_at': '2026-10-27T10:20:00Z',
               'scope': [{'video_id': 'video:1', 'targets': ['es', 'fr', 'ja', 'en', 'vi', 'ar']}]}
        start = seconds(row['scope_first_started_at'])
        turns = [(start, start + 600, []), (start + 7800, start + 8400, [])]
        metrics = self.ledger.metrics(at=clock, days=1)
        timing = self.ledger.historical_timing([row], metrics, at=clock,
                                               execution_windows=lambda row, cutoff: (turns, {}))
        sample, = timing['requests']
        self.assertEqual((sample['execution_seconds'], sample['seconds_per_language']), (1200, 200))

    def test_efficiency_cutoff_uses_demand_date_and_trims_mean_and_median(self):
        self.fixture()
        self.collector.sync()
        self.put('config/ledger.json', {'efficiency_start_date': '2026-11-27', 'efficiency_timezone': 'Asia/Shanghai'})
        start, zone = self.ledger.efficiency_settings()
        clock = '2026-11-30T04:00:00Z'
        anchor = '2026-11-27T01:00:00Z'
        base = {**self.req(), 'origin': 'local', 'scope_first_started_at': anchor,
                'scope_first_complete_at': '2026-11-27T02:00:00Z',
                'scope': [{'video_id': 'video:1', 'targets': ['es', 'fr']}]}
        rows = [{**base, 'code': f'ACM-20261127-{index:03}', 'id': str(index)} for index in range(1, 21)]
        old = {**base, 'code': 'ACM-20261126-001', 'id': '99'}
        fallback = {**base, 'code': 'MANUAL', 'platform_created_at': '2026-11-26T16:00:00Z', 'id': 'manual'}
        self.assertEqual(self.ledger.efficiency_scope([old, fallback, *rows], start, zone), [fallback, *rows])
        metrics = self.ledger.metrics(at=clock, days=4, zone=zone.key)
        active_start = seconds(anchor)
        result = self.ledger.historical_timing(rows, metrics, at=clock, execution_windows=lambda row, cutoff: (
            [(active_start, active_start + int(row['id']) ** 2, [])], {}))
        retained = [index ** 2 for index in range(2, 19)]
        self.assertEqual(result['execution_average'], {'seconds': sum(retained) / 17, 'count': 17, 'total': 20})
        self.assertEqual(result['execution_median_seconds'], 100)
        self.assertEqual(result['language_average'], {'seconds': sum(retained) / 34, 'count': 17, 'total': 20})

    def test_daily_production_counts_reuse_and_distinct_rework_versions(self):
        self.fixture()
        self.collector.sync()
        self.put('config/ledger.json', {'efficiency_start_date': '2026-11-27', 'efficiency_timezone': 'Asia/Shanghai'})
        start, zone = self.ledger.efficiency_settings()
        current = {**self.req(), 'code': 'ACM-20261127-001', 'platform_created_at': '2026-11-26T16:00:00Z',
                   'reuses': [{'video_id': 'video:1', 'locale': 'ja',
                               'completed_at': '2026-11-28T02:00:00Z', 'sha256': 'reused'}]}
        old = {**current, 'code': 'ACM-20261126-001', 'id': 'old'}
        tasks = self.ledger.task_rows()
        for task in tasks:
            task['created_at'] = '2026-11-26T16:05:00Z'
            if task['video_id'] == 'video:1':
                task['first_complete_at'] = {'es': '2026-11-27T03:00:00Z', 'fr': '2026-11-28T01:00:00Z',
                                             'ja': None}[task['locale']]
                if task['first_complete_at']:
                    task['versions'] = [{'sha256': task['locale'], 'at': task['first_complete_at']}]
        old_task = {**tasks[0], 'id': 'old-task', 'requirement_id': old['id'], 'first_complete_at': '2026-11-28T01:00:00Z'}
        self.ledger.reconcile([current, old], [*tasks, old_task], {})
        finished = next(task for task in tasks if task['video_id'] == 'video:1' and task['locale'] == 'es')
        revised = {**finished, 'first_complete_at': '2026-11-29T01:00:00Z',
                   'versions': [{'sha256': 'reworked-es', 'at': '2026-11-29T01:00:00Z'},
                                {'sha256': 'reworked-es', 'at': '2026-11-29T02:00:00Z'}]}
        self.ledger.reconcile([current, old], [revised], {})
        self.ledger.reconcile([current, old], [{**revised, 'versions': [], 'first_complete_at': None}], {})
        selected = self.ledger.efficiency_scope([current, old], start, zone)
        result = self.ledger.daily_production(selected, '2026-11-29T04:00:00Z', start, zone)
        self.assertEqual(result['days'], [{'date': '2026-11-29', 'count': 1}, {'date': '2026-11-28', 'count': 2},
                                          {'date': '2026-11-27', 'count': 1}])

    def test_multivideo_scope_dedup_partial_outputs_and_restart(self):
        self.fixture()
        for video,locale in [(1,'es'),(1,'fr'),(1,'ja'),(2,'es')]: self.delivery(video,locale)
        self.collector.sync()
        req=self.req()
        self.assertEqual((req['video_count'],req['task_count'],req['output_count']),(2,6,4))
        self.assertIsNone(req['complete_at'])
        self.assertEqual(len(self.ledger.view()['requirements']),1)
        self.assertEqual(req['quality_count'],0)
        with self.ledger.connection() as db: before=db.execute('SELECT COUNT(*) FROM events').fetchone()[0]
        self.collector.sync()
        self.assertEqual(self.req()['first_seen_at'], req['first_seen_at'])
        with self.ledger.connection() as db: self.assertEqual(db.execute('SELECT COUNT(*) FROM events').fetchone()[0],before)
        self.assertEqual(Ledger(self.root).detail('fireplay:req1')['requirement']['output_count'],4)

    def test_all_output_quality_hold_and_required_audio(self):
        self.fixture()
        for i in [1,2]:
            for locale in ['es','fr','ja']: self.delivery(i,locale)
        self.collector.sync()
        self.assertEqual(self.req()['state'],'complete')
        entry=self.entries[0]
        self.put('knowledge/local/quality-holds/'+entry['source_sha256']+'/'+entry['video_sha256']+'/index.json',{'entries':[]})
        self.collector.sync()
        self.assertEqual(self.req()['output_count'],6)
        self.assertTrue(any(t['quality']=='hold' for t in self.ledger.detail('fireplay:req1')['tasks']))
        self.put(entry['package']+'/payload/inputs/request.json',{'require_target_audio':True})
        self.put(entry['package']+'/payload/analysis/inventory.json',{'audio':{'has_speech':True}})
        self.put(entry['package']+'/payload/outputs/completion.json',{'speech_mode':'subtitled','completed_at':'2026-10-27T09:00:00Z'})
        self.collector.sync()
        self.assertEqual(self.req()['output_count'],5)

    def test_hash_tampering_does_not_count_output(self):
        self.fixture();self.delivery(1,'es')
        self.put(self.entries[0]['package']+'/final.mp4',b'changed')
        self.collector.sync()
        self.assertEqual(self.req()['output_count'],0)

    def test_scope_revision_keeps_old_estimate_and_completion(self):
        self.fixture()
        for i in [1,2]:
            for locale in ['es','fr','ja']: self.delivery(i,locale)
        self.collector.sync();old=self.req()
        self.action('eta',lower_at='2030-01-01T08:00:00Z',upper_at='2030-01-01T09:00:00Z',reason='rule estimate')
        self.fireplay['videos'][0]['targets'].append('de')
        self.fireplay['content_version']='v2'
        self.put('state/fireplay/ACM-20261027-001/request.json',self.fireplay)
        self.collector.sync();new=self.req()
        self.assertNotEqual(new['scope_id'],old['scope_id'])
        self.assertIsNone(new['first_eta'])
        self.assertIsNone(new['complete_at'])
        detail=self.ledger.detail('fireplay:req1')
        self.assertEqual(len(detail['estimates']),1)
        self.assertEqual(len(detail['scopes']),2)

    def test_claim_atomicity_per_video_idempotency_and_expiry(self):
        self.fixture();self.collector.sync()
        def claim(i):
            try: return self.action('claim',video_id='video:1',owner='agent',session=str(i))
            except Conflict: return None
        with ThreadPoolExecutor(max_workers=2) as pool: results=list(pool.map(claim,[1,2]))
        self.assertEqual(sum(bool(r) for r in results),1)
        self.action('claim',video_id='video:2',owner='other',session='other')
        self.assertEqual(len(self.req()['claims']),2)
        spec={'requirement_id':'fireplay:req1','reason':'waiting for model','kind':'model'}
        first=self.ledger.action('block',spec,'stable-operation')
        self.assertEqual(self.ledger.action('block',spec,'stable-operation'),first)
        with self.assertRaises(Conflict):self.ledger.action('block',{**spec,'reason':'changed'},'stable-operation')
        stale=self.ledger.view('2030-01-01T00:00:00Z')['requirements'][0]
        self.assertEqual(stale['agent_health'],'unconfirmed')
        self.collector.sync()
        self.assertEqual(self.req()['state'],'blocked')

    def test_eta_matured_cohort_includes_unfinished_and_coverage(self):
        self.fixture();self.collector.sync()
        with patch('video_localizer.ledger.now', return_value='2026-10-27T08:00:00+00:00'):
            self.action('eta',lower_at='2026-10-27T09:00:00Z',upper_at='2026-10-27T10:00:00Z',reason='first')
            self.action('eta',lower_at='2026-10-27T11:00:00Z',upper_at='2026-10-27T12:00:00Z',reason='queue changed')
        view=self.ledger.view('2026-10-27T11:00:00Z');r=view['requirements'][0]
        self.assertFalse(r['overdue'])
        m=self.ledger.metrics(view['requirements'],at='2026-10-27T11:00:00Z')
        self.assertEqual((m['eta_due'],m['eta_ontime'],m['eta_covered']),(1,0,1))
        self.assertEqual(r['first_eta']['data']['reason'],'first')
        self.assertEqual(r['latest_eta']['data']['reason'],'queue changed')
        self.assertIsNone(m['cycle_median_seconds'])

    def test_corrupt_input_is_partial_without_erasing_history(self):
        self.fixture();self.collector.sync()
        self.put('state/fireplay/ACM-20261027-001/request.json',b'{')
        self.collector.sync()
        self.assertFalse(self.ledger.view()['sync']['complete'])
        self.assertTrue(any(r['id']=='fireplay:req1' for r in self.ledger.view()['requirements']))

    def test_incremental_timing_and_backup_restore(self):
        self.fixture()
        name=self.fireplay['videos'][0]['members'][0]
        self.put('state/timing/'+name+'/event.json',{'id':'timing1','run':name,'stage':'render','parent_id':None,
                  'started_at':'2026-10-27T08:00:00Z','ended_at':'2026-10-27T08:01:00Z','seconds':60,'status':'completed'})
        self.collector.sync();self.collector.sync()
        events=self.ledger.detail('fireplay:req1')['events']
        self.assertEqual(sum(e['kind']=='stage_recorded' for e in events),1)
        self.action('eta',lower_at='2030-01-01T08:00:00Z',upper_at='2030-01-01T09:00:00Z',reason='restore evidence')
        destination=self.root/'state/ledger/backups/backup.sqlite3'
        self.ledger.backup(destination)
        with sqlite3.connect(destination) as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0],'ok')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM requirements').fetchone()[0],1)
        restored=self.root/'restore-check'
        target=restored/'state/ledger/ledger.sqlite3'
        target.parent.mkdir(parents=True)
        import shutil
        shutil.copyfile(destination,target)
        recovered=Ledger(restored).detail('fireplay:req1')
        self.assertEqual(recovered['requirement']['first_eta']['data']['reason'],'restore evidence')
        self.assertEqual(len(recovered['tasks']),6)
        self.assertTrue(any(e['kind']=='stage_recorded' for e in recovered['events']))
        with self.assertRaises(ValueError):self.ledger.backup(self.root/'outside.sqlite3')

    def test_unrelated_same_source_stays_unlinked(self):
        self.fixture()
        self.put('runs/unrelated/run.json',{'id':'unrelated','source_sha256':self.fireplay['videos'][0]['source']['sha256']})
        self.put('runs/unrelated/inputs/request.json',{'target_language':'es'})
        self.collector.sync()
        rows=self.ledger.view()['requirements']
        self.assertEqual(len(rows),2)
        self.assertFalse(next(r for r in rows if r['id']=='unlinked:unrelated')['countable'])
        self.assertEqual(self.ledger.metrics(rows)['requirements'],1)

    def test_rule_eta_updates_only_on_new_evidence_and_respects_manual_eta(self):
        self.fixture()
        self.put('config/ledger.json',{'auto_eta':True,'eta_rule_version':'test-v1',
                  'queue_allowance_minutes':[0,0],'shared_source_minutes':[1,2],'per_locale_minutes':[1,2]})
        self.collector.sync()
        first=self.req()['first_eta']['id']
        self.assertTrue(all(v['latest_eta'] for v in self.req()['videos']))
        self.collector.sync()
        self.assertEqual(len(self.ledger.detail('fireplay:req1')['estimates']),3)
        name=self.fireplay['videos'][0]['members'][0]
        self.put('runs/'+name+'/analysis/inventory.json',{'coverage':{'visual':{'status':'pending'}}})
        self.collector.sync()
        self.assertEqual(self.req()['first_eta']['id'],first)
        self.assertEqual(self.req()['eta_changes'],1)
        self.action('eta',lower_at='2030-01-01T08:00:00Z',upper_at='2030-01-01T09:00:00Z',reason='agent actual assessment',basis='agent_estimate')
        manual=self.req()['latest_eta']['id']
        self.put('runs/'+name+'/plan.json',{'id':'plan'})
        self.collector.sync()
        self.assertEqual(self.req()['latest_eta']['id'],manual)

    def test_manual_registration_does_not_create_production_or_budget(self):
        spec={'code':'MANUAL-001','reason':'real user request','videos':[{'source_sha256':sha(b'actual source'),'targets':['es','fr']}]}
        result=self.ledger.action('register',spec,'register-operation')
        self.assertEqual(self.ledger.action('register',spec,'register-operation'),result)
        self.collector.sync()
        req=self.ledger.view()['requirements'][0]
        self.assertEqual((req['task_count'],req['run_count']),(2,0))
        self.assertFalse((self.root/'runs').exists())
        self.assertFalse((self.root/'state/budgets').exists())

    def test_executor_activity_is_distinct_from_agent_heartbeat(self):
        from video_localizer.timing import measure
        self.fixture()
        name=self.fireplay['videos'][0]['members'][0]
        with measure(self.root/'runs'/name,'fixture.stage'):
            pass
        self.collector.sync()
        req=self.req()
        self.assertEqual(req['agent_health'],'unrecorded')
        self.assertEqual(req['executors'][0]['health'],'finished')
        self.assertEqual(req['claims'],[])

    def test_collector_does_not_rewrite_source_records(self):
        self.fixture()
        def source_hashes():
            return {p.relative_to(self.root).as_posix():sha(p.read_bytes()) for p in self.root.rglob('*') if p.is_file() and 'state/ledger/' not in p.as_posix()}
        before=source_hashes()
        self.collector.sync()
        self.collector.sync()
        self.assertEqual(before,source_hashes())

    def test_completion_discovered_after_forecast_cannot_inflate_accuracy(self):
        self.fixture();self.collector.sync()
        with patch('video_localizer.ledger.now',return_value='2026-10-27T10:00:00+00:00'):
            self.action('eta',lower_at='2030-01-01T08:00:00Z',upper_at='2030-01-01T09:00:00Z',reason='output was not linked yet')
        for i in [1,2]:
            for locale in ['es','fr','ja']:self.delivery(i,locale)
        self.collector.sync()
        rows=self.ledger.view('2031-01-01T00:00:00Z')['requirements']
        m=self.ledger.metrics(rows,at='2031-01-01T00:00:00Z')
        self.assertEqual(m['eta_due'],0)
        self.assertEqual(m['eta_covered'],0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
