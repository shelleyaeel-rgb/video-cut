import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from videocut.media import Context
from videocut.project_store import ProjectStore
from videocut.realtime import combine_warfare_markers, scan_recording
from videocut.recording import rescan_recording
from videocut.warfare import PROFILE as WARFARE_PROFILE


class WarfareScanFlowTests(unittest.TestCase):
    metadata = {'width': 1728, 'height': 1080, 'duration': 40.}

    def new_store(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return ProjectStore(Path(folder.name) / 'projects.sqlite')

    def new_project(self, store, filename):
        path = store.path.parent / filename
        path.write_bytes(b'recording fixture')
        ident = store.create_session(source_path=path)['id']
        return store.finalize_asset(ident, metadata=self.metadata)

    def test_no_live_coverage_gaps_still_scans_rewards_over_the_whole_source(self):
        rewards = [{'time': 37., 'end': 38., 'event_types': ['kill'], 'state': 'confirmed'}]
        ctx = Context()
        with patch('videocut.realtime.probe', return_value=self.metadata), \
                patch('videocut.realtime.rescan_file') as legacy, \
                patch('videocut.realtime.scan_warfare_rewards', return_value=rewards) as warfare:
            report = scan_recording('game.mkv', ctx, intervals=[])
        legacy.assert_not_called()
        warfare.assert_called_once_with('game.mkv', self.metadata, ctx, start_progress=0, learned_terms=None)
        self.assertEqual(report['state'], 'complete')
        self.assertEqual(report['markers'], rewards)

    def test_incomplete_legacy_scan_never_replaces_the_sealed_project_with_partial_events(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            video = root / 'game.mkv'
            video.write_bytes(b'source fixture')
            store = ProjectStore(root / 'projects.sqlite')
            ident = store.create_session(source_path=video)['id']
            store.finalize_asset(ident, metadata=self.metadata)
            store.add_review_marker(ident, 10., feedback='missed', event_type='kill')
            before = store.get_session(ident)
            partial = {'markers': [{'time': 35., 'end': 36., 'event_types': ['kill']}],
                       'gaps': [{'start': 12., 'end': 15.}], 'state': 'incomplete'}
            with patch('videocut.reward_learning.learn_reward_terms', return_value={}), \
                    patch('videocut.realtime.probe', return_value=self.metadata), \
                    patch('videocut.realtime.rescan_file', return_value=partial), \
                    patch('videocut.realtime.scan_warfare_rewards') as warfare:
                with self.assertRaisesRegex(RuntimeError, '原有标记已保留'):
                    rescan_recording(store, ident)
            warfare.assert_not_called()
            self.assertEqual(store.get_session(ident), before)

    def test_overlapping_layouts_merge_evidence_once_and_keep_the_next_independent_kill(self):
        cue = {'time': 10., 'end': 12., 'event_types': ['headshot'], 'state': 'confirmed',
               'classification': 'player', 'evidence': [{'text': '爆头击败 对手'}]}
        first = {'time': 10.1, 'end': 12.2, 'event_types': ['kill'], 'state': 'confirmed',
                 'evidence': [{'text': '击败 +100经验'}]}
        second = {'time': 11.7, 'end': 13.6, 'event_types': ['kill'], 'state': 'confirmed',
                  'evidence': [{'text': '远距离击败52m +115经验'}]}
        knockdown = {'time': 10.4, 'end': 11., 'event_types': ['knockdown'], 'state': 'confirmed'}
        result = combine_warfare_markers([cue, knockdown], [first, second])
        self.assertEqual(len(result), 3)
        merged, retained_knockdown, next_kill = result
        self.assertEqual((merged['time'], merged['end']), (10., 12.2))
        self.assertEqual(merged['evidence'], cue['evidence'] + first['evidence'])
        self.assertEqual((merged['event_types'], merged['classification']), (['headshot'], 'player'))
        self.assertEqual(retained_knockdown, knockdown)
        self.assertEqual(next_kill, second)

    def test_confirmed_reward_vocabulary_reopens_across_projects_and_withdrawal_revokes_it(self):
        store = self.new_store()
        first = self.new_project(store, 'first.mkv')
        second = self.new_project(store, 'second.mkv')
        sample = store.add_review_marker(first['id'], 12., feedback='missed', event_type='kill')
        words = {'穿透击败': 'kill'}
        report = {'state': 'complete', 'gaps': [], 'markers': [
            {'time': 12., 'state': 'confirmed', 'event_types': ['kill']}]}
        with patch('videocut.reward_learning.learn_reward_terms', return_value=words) as learn, \
                patch('videocut.realtime.scan_recording', return_value=report) as scan:
            result = rescan_recording(store, first['id'])
            self.assertEqual(learn.call_args.args[:3],
                             (Path(first['source']['path']), [sample], first['source']['signature']))
            self.assertEqual(scan.call_args.kwargs['learned_terms'], words)
            self.assertEqual(result['rescan_summary']['learned_terms'], ['穿透击败'])
            reopened = ProjectStore(store.path)
            other = rescan_recording(reopened, second['id'])
            self.assertEqual(scan.call_args.kwargs['learned_terms'], words)
            self.assertEqual(other['rescan_summary']['learned_terms'], [])
            reopened.remove_feedback(first['id'], sample['id'])
            another = ProjectStore(store.path)
            self.assertEqual(another.learned_reward_terms(), {})
            rescan_recording(another, second['id'])
            self.assertEqual(scan.call_args.kwargs['learned_terms'], {})
            learn.assert_called_once()

    def test_completed_scan_survives_restart_and_selection_but_rechecks_new_feedback(self):
        store = self.new_store()
        project = self.new_project(store, 'cache.mkv')
        ident = project['id']
        marker = {'time': 10., 'state': 'confirmed', 'event_types': ['kill']}
        report = {'state': 'complete', 'gaps': [], 'markers': [marker]}
        with patch('videocut.realtime.scan_recording', return_value=report) as scan:
            first = rescan_recording(store, ident)
            selected = store.update_selection(ident, [])
            reopened = ProjectStore(store.path)
            reused = rescan_recording(reopened, ident)
            self.assertEqual((reused['revision'], reused['selection']), (selected['revision'], []))
            self.assertEqual(first['markers'], reused['markers'])
            scan.assert_called_once()
            reopened.add_review_marker(ident, 10., feedback='missed', event_type='kill')
            with patch('videocut.reward_learning.learn_reward_terms', return_value={}):
                reviewed = rescan_recording(reopened, ident)
            self.assertEqual(scan.call_count, 2)
            self.assertEqual(reviewed['rescan_summary']['feedback']['matched'], 1)
            Path(project['source']['path']).write_bytes(b'a different recording')
            with self.assertRaisesRegex(ValueError, '已改变'):
                rescan_recording(reopened, ident)
            self.assertEqual(scan.call_count, 2)

    def test_feedback_changed_during_scan_prevents_commit_of_obsolete_markers_and_vocabulary(self):
        for action in ('add', 'withdraw'):
            with self.subTest(action=action):
                store = self.new_store()
                ident = self.new_project(store, 'game.mkv')['id']
                before = store.upsert_marker(ident, {'time': 3., 'state': 'confirmed'})
                sample = store.add_review_marker(ident, 5., feedback='missed', event_type='kill')
                concurrent = ProjectStore(store.path)

                def conflicting_scan(path, ctx, *, learned_terms):
                    if action == 'add':
                        concurrent.add_review_marker(ident, 9., feedback='missed', event_type='headshot')
                    else:
                        concurrent.remove_feedback(ident, sample['id'])
                    return {'state': 'complete', 'gaps': [], 'markers': [
                        {'time': 26., 'state': 'confirmed', 'event_types': ['kill']}]}

                with patch('videocut.reward_learning.learn_reward_terms', return_value={'穿透击败': 'kill'}), \
                        patch('videocut.realtime.scan_recording', side_effect=conflicting_scan):
                    with self.assertRaisesRegex(ValueError, '人工漏标样本有变动'):
                        rescan_recording(store, ident)
                current = store.get_session(ident)
                self.assertEqual([m for m in current['markers'] if m.get('source') != 'manual'], [before])
                samples = [m['time'] for m in current['markers'] if m.get('feedback') == 'missed']
                self.assertEqual(samples, [5., 9.] if action == 'add' else [])
                self.assertNotIn('rescan_summary', current)
                self.assertEqual(store.learned_reward_terms(), {})

    def test_live_kill_refined_by_xp_headshot_keeps_one_id_and_the_reviewed_selection(self):
        for selected in (True, False):
            with self.subTest(selected=selected):
                store = self.new_store()
                ident = self.new_project(store, 'game.mkv')['id']
                live = store.upsert_marker(ident, {'time': 10., 'end': 12., 'event_types': ['kill'],
                                                   'state': 'confirmed', 'source': 'realtime'})
                selection = [live['id']] if selected else []
                store.update_selection(ident, selection)
                reward = {'time': 11.25, 'end': 13., 'event_types': ['headshot'], 'state': 'confirmed',
                          'profile': WARFARE_PROFILE}
                result = store.replace_automatic_markers(ident, [reward], keep_existing=True)
                self.assertEqual(len(result['markers']), 1)
                marker = result['markers'][0]
                self.assertEqual((marker['id'], marker['event_types'], marker['time'], marker['end']),
                                 (live['id'], ['headshot'], 10., 13.))
                self.assertEqual(result['selection'], selection)
