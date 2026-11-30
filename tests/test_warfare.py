import unittest
from unittest.mock import patch

import cv2
import numpy as np

from videocut.warfare import WarfareDetector, _icon_bottom, warfare_roi


class WarfareXPTest(unittest.TestCase):
    def setUp(self):
        self.width, self.height = 1920, 1080
        x, y, right, bottom = warfare_roi(self.width, self.height)
        self.crop = np.zeros((bottom - y, right - x, 3), np.uint8)

    def run_samples(self, samples, learned_terms=None):
        def rows(_):
            values = []
            for slot, text in current:
                x = self.crop.shape[1] / 2
                y = 25 + 22 * slot
                box = np.array([[x-55, y-7], [x+55, y-7], [x+55, y+7], [x-55, y+7]]) * 1.6
                values.append((box, text, .99))
            return values
        detector = WarfareDetector(rows, learned_terms=learned_terms)
        with patch('videocut.warfare._icon_bottom', return_value=48):
            for pts, current in samples:
                detector.process_crop(self.crop, pts, source_size=(self.width, self.height))
        return detector.finish()

    def test_excludes_streak_assist_hit_and_objective_without_personal_reward(self):
        for text in ('二连击败 +20经验', '干扰击杀 +30经验', '阻止连续击败+30经验',
                     '助攻击败 +50经验', '占领目标 +10经验', '命中+100经验'):
            with self.subTest(text=text):
                self.assertEqual(self.run_samples([(1, [(0, text)]), (1.3, [(0, text)])]), [])
        self.assertEqual(self.run_samples([(1, [(0, '击败+100经验')])]), [])

    def test_shift_and_flicker_keep_one_reward_and_reentry_is_distinct(self):
        kill = '击败 ＋100 经验'
        events = self.run_samples([(1, [(0, kill)]), (1.25, [(1, kill)]), (1.5, []),
                                   (1.75, [(2, kill)]), (2, [(0, kill)]),
                                   (4, [(1, kill)]), (4.25, [(2, kill)])])
        self.assertEqual([(m['time'], m['end']) for m in events], [(1, 2), (4, 4.25)])
        self.assertEqual(events[0]['evidence'][0]['text'], kill)

    def test_streak_bonus_can_split_reappearing_primary_but_does_not_multiply(self):
        kill, double = '击败+100经验', '二连击败+20经验'
        events = self.run_samples([(1, [(0, kill)]), (1.25, [(2, kill)]),
                                   (2, [(0, kill)]), (2.25, [(0, double), (1, kill)]),
                                   (2.5, [(0, double), (1, kill)]), (2.75, [(0, double)])])
        self.assertEqual([(m['time'], m['end']) for m in events], [(1, 1.25), (2, 2.5)])

    def test_multiple_rows_queue_down_and_headshot_and_distance_are_recognized(self):
        head, far = '击中头部击败 +120经验', '远距离击败34m+110经验'
        events = self.run_samples([(1, [(0, head)]), (1.5, [(1, head), (0, far)]),
                                   (1.75, [(2, head), (1, far)])])
        self.assertEqual([m['event_types'] for m in events], [['headshot'], ['kill']])
        self.assertTrue(all(m['state'] == 'confirmed' and len(m['evidence']) >= 2 for m in events))

    def test_reviewed_terms_can_add_an_explicit_reward_but_cannot_promote_an_assist(self):
        reward, assist = '载具击败+100经验', '干扰击杀+30经验'
        samples = [(1, [(0, reward), (1, assist)]), (1.3, [(0, reward), (1, assist)])]
        self.assertEqual(self.run_samples(samples), [])
        self.assertEqual(self.run_samples(samples, {'载具击败': 'headshot'}), [])
        events = self.run_samples(samples, {'载具击败': 'kill', '干扰击杀': 'kill'})
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['evidence'][0]['text'], reward)

    def test_only_a_paired_emblem_can_schedule_ocr(self):
        cv2.ellipse(self.crop, (150, 23), (11, 8), 0, 0, 360, (255, 255, 255), -1)
        self.assertIsNone(_icon_bottom(self.crop, 1))
        cv2.line(self.crop, (144, 33), (150, 40), (255, 255, 255), 2)
        cv2.line(self.crop, (150, 40), (157, 33), (255, 255, 255), 2)
        self.assertIsNotNone(_icon_bottom(self.crop, 1))
        # Full-frame entry has the same fixed centre when a 1728-wide game is pillarboxed.
        x, y, right, bottom = warfare_roi(1920, 1080)
        self.assertEqual((x + right) / 2, 960)
        self.assertLess(y, 760)
        self.assertGreater(bottom, 900)
