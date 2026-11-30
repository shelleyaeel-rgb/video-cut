import os
import unittest

import numpy as np

from videocut.media import ffmpeg_args, run
from videocut.story_picture import story_filters


@unittest.skipUnless(os.environ.get('VIDEOCUT_INTEGRATION') == '1', 'Enable real FFmpeg tests')
class StoryPictureTests(unittest.TestCase):
    width, height = 320, 180

    def render(self, source, clip, final=False):
        filters = story_filters(clip, self.width, self.height, final=final)
        data = run(ffmpeg_args() + ['-f', 'lavfi', '-i', source, '-vf', ','.join(filters),
                                   '-an', '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'])
        return np.frombuffer(data, np.uint8).reshape(-1, self.height, self.width, 3)

    def test_slow_motion_uses_sixty_distinct_source_samples_per_second(self):
        clip = dict(phase='setup', start=0., duration=1., source_duration=.5, playback_rate=.5, events=[])
        source = "nullsrc=size=320x180:rate=60:duration=1,geq=lum='35+4*N':cb=128:cr=128"
        frames = self.render(source, clip)
        self.assertEqual(len(frames), 30)
        self.assertGreaterEqual(len(np.unique(frames[:, 90, 160, 0])), 29)

    def test_push_stays_centered_and_returns_to_rest(self):
        clip = dict(phase='action', start=10., duration=1.5, source_duration=1.5, playback_rate=1.,
                    events=[{'time': 10.7}])
        source = ('color=black:size=320x180:rate=60:duration=1.5,'
                  'drawbox=x=30:y=0:w=260:h=180:color=white:t=fill')
        frames = self.render(source, clip)
        self.assertEqual(len(frames), 45)
        edges = []
        for frame in (frames[0], frames[21], frames[-1]):
            lit = np.flatnonzero(frame[90,:,0] > 125)
            left, right = lit[0], self.width - 1 - lit[-1]
            self.assertLessEqual(abs(left - right), 2)
            edges.append(left)
        self.assertGreaterEqual(edges[0] - edges[1], 5)
        self.assertLessEqual(abs(edges[-1] - edges[0]), 1)

    def test_aftermath_loses_color_then_blooms_only_on_final_slice(self):
        clip = dict(phase='aftermath', start=1., duration=1.5, source_duration=.75,
                    playback_rate=.5, events=[])
        source = 'color=0xb67b38:size=320x180:rate=60:duration=1.5'
        normal = self.render(source, clip)
        final = self.render(source, clip, final=True)
        self.assertEqual(len(final), 45)
        np.testing.assert_array_equal(normal[:28], final[:28])
        self.assertLess(np.ptp(normal[24,90,160]), np.ptp(normal[0,90,160]) * .4)
        self.assertLess(normal[24,0,0].mean(), normal[24,90,160].mean() * .85)
        centres = final[:,90,160].mean(axis=1)
        self.assertGreater(centres.max(), 235)
        self.assertLess(centres[-1], 5)
        self.assertLess(np.max(np.abs(np.diff(np.flatnonzero(centres > 160)))), 2)

    def test_subframe_source_can_finish_without_a_flash(self):
        clip = dict(phase='action', start=0., duration=1/30, source_duration=.01,
                    playback_rate=.3, events=[])
        frames = self.render('color=red:size=320x180:rate=60:duration=0.1', clip, final=True)
        self.assertEqual(len(frames), 1)
        self.assertGreater(frames[0,90,160,0], 200)
