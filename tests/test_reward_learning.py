from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import cv2
import numpy as np

from videocut.media import Cancelled, Context
from videocut.reward_learning import learn_reward_terms, split_learning_reward
from videocut.timeline import file_signature
from videocut.warfare import WarfareDetector, warfare_roi


class RewardLearningTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'source.mkv'
        self.path.write_bytes(b'fixture')
        self.signature = file_signature(self.path)
        self.sample = {'source': 'manual', 'feedback': 'missed', 'state': 'confirmed', 'time': 10.,
                       'event_types': ['kill'], 'source_signature': self.signature}
        self.frame = np.zeros((1080, 1920, 3), np.uint8)
        x, y, right, bottom = warfare_roi(1920, 1080)
        self.crop = self.frame[y:bottom, x:right]
        cv2.ellipse(self.crop, (150, 23), (11, 8), 0, 0, 360, (255, 255, 255), -1)
        cv2.line(self.crop, (144, 33), (150, 40), (255, 255, 255), 2)
        cv2.line(self.crop, (150, 40), (157, 33), (255, 255, 255), 2)

        self.capture = MagicMock()
        self.capture.set.side_effect = self.seek
        self.capture.read.return_value = (True, self.frame)
        self.capture.get.side_effect = lambda prop: self.position
        loader = patch('videocut.reward_learning.cv2.VideoCapture', return_value=self.capture)
        self.open = loader.start()
        self.addCleanup(loader.stop)

    def seek(self, prop, time_ms):
        self.position = time_ms
        return True

    def row(self, text='载具击败＋１００经验', confidence=.98, center_offset=0):
        x = self.crop.shape[1] / 2 + center_offset
        box = np.array([(x-55, 18), (x+55, 18), (x+55, 32), (x-55, 32)]) * 1.6
        return [box, text, confidence]

    def learn(self, rows, samples=None, ctx=None):
        with patch('videocut.reward_learning._engine', return_value=lambda *a, **kw: (rows(), None)):
            return learn_reward_terms(self.path, [self.sample] if samples is None else samples,
                                      self.signature, ctx)

    def test_normalizes_fullwidth_reward_and_rejects_known_or_bonus_lines(self):
        self.assertEqual(split_learning_reward(' 载具击败 ＋ １００ 经验 '), ('载具击败', 'kill'))
        self.assertEqual(split_learning_reward('爆头击杀+120经验'), ('爆头击杀', 'headshot'))
        for text in ('击败+100经验', '击中头部击败+120经验', '远距离击败34m+110经验', '温压弹击杀+100经验',
                     '二连击败+20经验', '增益击杀+30经验', '干扰击杀+30经验', '助攻击杀+50经验',
                     '我方击败+100经验', '队友击杀+100经验', '累计击败+100经验', '任务击杀+100经验',
                     '载具击败+100', '载具击败+0经验', '击中+100经验'):
            with self.subTest(text=text):
                self.assertIsNone(split_learning_reward(text))

    def test_learns_distinct_human_labels_then_reads_new_verb_in_the_production_detector(self):
        samples = [self.sample, {**self.sample, 'time': 25., 'event_types': ['headshot']}]
        def rows():
            return [self.row('爆头击杀+120经验' if self.position > 20000 else '载具击败 ＋100经验')]
        terms = self.learn(rows, samples)
        self.assertEqual(terms, {'爆头击杀': 'headshot', '载具击败': 'kill'})
        detector = WarfareDetector(lambda _: [self.row()], learned_terms=terms)
        for pts in (1., 1.25):
            detector.process(self.frame, pts)
        self.assertEqual([marker['event_types'] for marker in detector.finish()], [['kill']])

    def test_requires_human_feedback_and_matching_sealed_asset_before_decoding(self):
        samples = [{**self.sample, **change} for change in
                   ({'source': 'automatic'}, {'feedback': None}, {'source_signature': 'other'},
                    {'state': 'candidate'}, {'event_types': ['other']}, {'event_types': ['knockdown']})]
        self.assertEqual(self.learn(lambda: [self.row()], samples), {})
        self.path.write_bytes(b'changed file')
        self.assertEqual(self.learn(lambda: [self.row()]), {})
        self.open.assert_not_called()

    def test_same_frame_or_duplicate_ocr_boxes_cannot_confirm(self):
        self.capture.get.side_effect = lambda prop: 10000.
        self.assertEqual(self.learn(lambda: [self.row(), self.row()]), {})

    def test_incompatible_sample_ambiguous_stack_bad_position_or_ocr_cannot_teach(self):
        for rows in ([self.row('爆头击杀+120经验')], [self.row(), self.row('近战击杀+110经验')],
                     [self.row(), self.row('击败+100经验')], [self.row(confidence=.7)],
                     [self.row(center_offset=100)]):
            with self.subTest(text=[r[1] for r in rows]):
                self.assertEqual(self.learn(lambda: rows), {})
        self.crop[:] = 0
        self.assertEqual(self.learn(lambda: self.fail('OCR called without icon')), {})

    def test_file_changed_during_ocr_or_failed_engine_keeps_original_rules(self):
        def change():
            self.path.write_bytes(b'changed')
            return [self.row()]
        self.assertEqual(self.learn(change), {})
        self.path.write_bytes(b'restored')
        self.signature = self.sample['source_signature'] = file_signature(self.path)
        def fail():
            raise RuntimeError('fixture OCR error')
        self.assertEqual(self.learn(fail), {})
        self.assertEqual(self.capture.release.call_count, 2)

    def test_cancel_propagates_and_deadline_releases_decoder(self):
        ctx = Context()
        def cancel():
            ctx.cancel()
            return [self.row()]
        with self.assertRaises(Cancelled):
            self.learn(cancel, ctx=ctx)
        with patch('videocut.reward_learning._BUDGET_SECONDS', 0):
            self.assertEqual(self.learn(lambda: self.fail('budget should prevent OCR')), {})
        self.assertEqual(self.capture.release.call_count, 2)
