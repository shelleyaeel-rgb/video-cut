import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from videocut.project_store import ProjectStore, empty_timeline


VIDEO = {'width': 320, 'height': 180, 'duration': 4., 'audio_tracks': [{'index': 0}]}
AUDIO = {**VIDEO, 'width': 0, 'height': 0}


class ProjectStoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.store = ProjectStore(self.directory)

    def test_new_drafts_get_default_preset_and_old_drafts_keep_their_edits(self):
        fresh = self.store.load()[1]
        self.assertEqual(fresh['preset'], 'default-v2')
        self.assertEqual((fresh['video_tracks'], fresh['audio_tracks']), (1, 1))
        self.assertEqual(fresh['transition'], .4)
        self.assertEqual(fresh['fade_out'], .8)
        old = {'preset': 'default', 'clips': [], 'music': [], 'transition': 0}
        self.store.save([], old)
        reopened = ProjectStore(self.directory)
        self.assertEqual(reopened.load()[1], old)
        reopened.reset()
        self.assertEqual(reopened.load()[1], fresh)

    def test_saved_track_order_and_effects_survive_restart(self):
        with patch('videocut.project_store.probe', side_effect=[VIDEO, AUDIO]), patch('videocut.project_store.run'):
            video = self.store.import_stream(io.BytesIO(b'abcd'), 4, '中文 片段.mp4', 'video')
            audio = self.store.import_stream(io.BytesIO(b'efg'), 3, 'music.wav', 'audio')
        timeline = {'clips': [{'asset_id': video['id'], 'start': .5, 'end': 1.5, 'speed': .5, 'blur': True},
                              {'asset_id': video['id'], 'start': 1.5, 'end': 2.5, 'speed': 1., 'blur': False, 'transition_in': 0}],
                    'music': [{'asset_id': audio['id'], 'start': 0, 'end': 2, 'offset': .3, 'volume': .25}],
                    'transition': .4}
        ids = [video['id'], audio['id']]
        self.store.save(ids, timeline)
        reopened = ProjectStore(self.directory)
        assets, saved = reopened.load()
        self.assertEqual(saved, timeline)
        self.assertEqual([asset['id'] for asset in assets], ids)
        self.assertEqual([asset['name'] for asset in assets], ['中文 片段.mp4', 'music.wav'])
        self.assertEqual(Path(assets[0]['path']).read_bytes(), b'abcd')
        with self.assertRaises(ValueError):
            reopened.save([audio['id']], timeline)
        self.assertEqual(reopened.load()[1], timeline)

    def test_import_interruption_and_wrong_track_discard_partial_file(self):
        before = set(self.directory.iterdir())
        with self.assertRaisesRegex(ValueError, '中断'):
            self.store.import_stream(io.BytesIO(b'xx'), 90, '片段.mp4', 'video')
        with patch('videocut.project_store.probe', return_value=AUDIO), self.assertRaisesRegex(ValueError, '视频画面'):
            self.store.import_stream(io.BytesIO(b'012'), 3, 'track.mp4', 'video')
        self.assertEqual(set(self.directory.iterdir()), before)

    def test_music_only_and_empty_edits_are_saved(self):
        self.assertEqual(self.store.load(), ([], empty_timeline()))
        with patch('videocut.project_store.probe', return_value=AUDIO):
            audio = self.store.import_stream(io.BytesIO(b'new'), 3, 'bgm.wav', 'audio')
        timeline = {**empty_timeline(), 'music': [{'asset_id': audio['id'], 'start': 1, 'end': 2, 'offset': 12}]}
        self.store.save([audio['id']], timeline)
        self.assertEqual(self.store.load()[1], timeline)
        self.store.save([], empty_timeline())
        self.assertEqual(self.store.load(), ([], empty_timeline()))

    def test_new_draft_discards_only_its_cached_imports(self):
        original = self.directory / '原曲.wav'
        original.write_bytes(b'music')
        with patch('videocut.project_store.probe', return_value=AUDIO):
            with original.open('rb') as stream:
                audio = self.store.import_stream(stream, 5, original.name, 'audio')
            pending = self.store.import_stream(io.BytesIO(b'more'), 4, '另一个导入.wav', 'audio')
        self.store.save([audio['id']], empty_timeline())
        self.store.reset()
        self.assertEqual(self.store.load(), ([], empty_timeline()))
        self.assertIsNone(self.store.asset(audio['id']))
        self.assertFalse(Path(audio['path']).exists())
        self.assertEqual(original.read_bytes(), b'music')
        self.assertTrue(Path(pending['path']).exists())
