import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from videocut.detect import automatic_profile, detect_events
from videocut.media import Cancelled, Context
from videocut.pipeline import detection_candidates
from videocut.profile_test import test_profile
from videocut.review import review_signature
from videocut.scan_cache import FullScanCache


class FullScanCacheTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.video = self.root / 'video.mp4'
        self.video.write_bytes(b'fixture')
        self.directory = self.root / 'cache'
        self.cache = FullScanCache(self.directory)
        self.spec = {'video': str(self.video), 'duration': 0}
        self.cfg = {'video': self.video, 'profile': automatic_profile(), 'threshold': .82}
        self.events = [{'time': 5., 'end': 6., 'included': True}]
        self.enterContext(patch('videocut.profile_test.probe', return_value={
            'duration': 30., 'width': 1920, 'color_transfer': None}))

    def test_repeated_scan_after_restart_and_export_use_independent_raw_candidates(self):
        with patch('videocut.profile_test.detect_events', return_value=self.events) as detect:
            first = test_profile(self.spec, cache=self.cache)
            first['events'][0]['included'] = False
            reopened = FullScanCache(self.directory)
            second = test_profile(self.spec, cache=reopened)
        detect.assert_called_once()
        self.assertFalse(first['cache_hit'])
        self.assertTrue(second['cache_hit'])
        self.assertTrue(second['events'][0]['included'])
        with patch('videocut.pipeline.detect_events') as generate_scan:
            self.assertEqual(detection_candidates(self.cfg, Context(), reopened), second['events'])
        generate_scan.assert_not_called()

    def test_scan_for_export_seeds_cache_and_empty_results_are_hits(self):
        with patch('videocut.pipeline.detect_events', return_value=[]) as generate_scan:
            self.assertEqual(detection_candidates(self.cfg, Context(), self.cache), [])
        generate_scan.assert_called_once()
        with patch('videocut.profile_test.detect_events') as detect:
            result = test_profile(self.spec, cache=FullScanCache(self.directory))
        detect.assert_not_called()
        self.assertTrue(result['cache_hit'])
        self.assertEqual(result['events'], [])

    def test_partial_cancelled_or_failed_scan_never_publishes(self):
        with patch('videocut.profile_test.detect_events', return_value=self.events):
            partial = test_profile({**self.spec, 'start': 5, 'duration': 10}, cache=self.cache)
        self.assertFalse(partial['full_scan'])
        with patch('videocut.profile_test.detect_events', side_effect=RuntimeError('EOF')), self.assertRaises(RuntimeError):
            test_profile(self.spec, cache=self.cache)
        ctx = Context()
        def cancelled(*args, **kwargs):
            ctx.cancel()
            return self.events
        with patch('videocut.pipeline.detect_events', side_effect=cancelled), self.assertRaises(Cancelled):
            detection_candidates(self.cfg, ctx, self.cache)
        self.assertFalse(list(self.directory.glob('*')))

    def test_file_profile_template_and_algorithm_changes_miss_and_replace_old_entry(self):
        folder = self.root / 'manual'
        folder.mkdir()
        template = folder / 'icon.png'
        template.write_bytes(b'first')
        profile = {'id': 'manual', 'revision': '1', 'templates': [{'image': 'icon.png'}]}
        with patch('videocut.detect.PROFILES', self.root):
            def signature():
                return review_signature(self.video, profile, .82)
            original = signature()
            self.cache.write(self.video, original, self.events)
            with patch('videocut.scan_cache.DETECTOR_VERSION', 2):
                self.assertIsNone(self.cache.read(self.video, original))
            for change in (lambda: template.write_bytes(b'other'), lambda: profile.update(revision='2'),
                           lambda: self.video.write_bytes(b'changed file')):
                change()
                current = signature()
                self.assertIsNone(self.cache.read(self.video, current))
                self.cache.write(self.video, current, self.events)
                self.assertEqual(len(list(self.directory.iterdir())), 1)

    def test_corrupt_or_unwritable_cache_allows_a_new_scan(self):
        self.directory.mkdir()
        signature = review_signature(self.video, self.cfg['profile'], .82)
        self.cache.write(self.video, signature, self.events)
        next(self.directory.iterdir()).write_text('bad json', encoding='utf-8')
        with patch('videocut.pipeline.detect_events', return_value=self.events) as scan:
            self.assertEqual(detection_candidates(self.cfg, Context(), self.cache), self.events)
            self.assertEqual(detection_candidates(self.cfg, Context(), FullScanCache(self.video)), self.events)
        self.assertEqual(scan.call_count, 2)

    def test_early_clean_decoder_exit_never_completes_a_template_scan(self):
        directory = self.root / 'manual'
        directory.mkdir()
        pixels = np.arange(16, dtype=np.uint8).reshape(4, 4)
        (directory / 'icon.png').write_bytes(cv2.imencode('.png', pixels)[1].tobytes())
        profile = {'id': 'manual', 'reference_size': [8, 8], 'templates': [
            {'id': 'icon', 'image': 'icon.png', 'role': 'trigger', 'roi': [0, 0, 8, 8]}]}
        with patch('videocut.detect.PROFILES', self.root), patch('videocut.detect.ffmpeg_args', return_value=['ffmpeg']), \
                patch('videocut.detect.probe', return_value={'width': 8, 'height': 8, 'duration': 10}), \
                patch('videocut.detect.LoggedProcess') as decoder:
            decoder.return_value.__enter__.return_value.process.stdout = io.BytesIO(bytes(64)*2)
            with self.assertRaisesRegex(RuntimeError, '停止解码'):
                detect_events(self.video, profile, threshold=.82)
        self.assertIn('-xerror', decoder.call_args.args[0])
