import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from videocut.media import ffmpeg_args, probe, run
from videocut.montage import _mosaic_span, render_timeline, validate_timeline


REGION = {'x': 0, 'y': 0, 'w': .5, 'h': .5}


class MosaicValidationTests(unittest.TestCase):
    def clip(self, **options):
        assets = {'v': {'width': 320, 'height': 240, 'duration': 4}}
        timeline = {'clips': [{'asset_id': 'v', 'start': 1, 'end': 3, 'speed': 1.5, **options}]}
        return validate_timeline(timeline, assets).clips[0]

    def test_source_times_survive_trims_and_follow_speed(self):
        self.assertEqual(self.clip().mosaics, ())
        clip = self.clip(mosaics=[
            dict(REGION, strength=100, start=1.3, end=2.1),
            dict(REGION, strength=1, start=.7, end=1.31),
            REGION,
            dict(REGION, strength=60, start=2.6, end=3.5),
            dict(REGION, enabled=False),
            dict(REGION, start=0, end=1),
            dict(REGION, start=3, end=3.5),
        ])
        self.assertEqual([(r.strength, r.first, r.stop) for r in clip.mosaics],
                         [(1, 0, 7), (50, 0, 40), (60, 32, 40), (100, 6, 22)])

    def test_invalid_regions_are_rejected_even_when_disabled(self):
        cases = [None, {}, [False], [{}]]
        for change in [{'x': -.01}, {'y': True}, {'w': 0}, {'h': float('nan')},
                       {'x': .6}, {'h': .3, 'y': .8}, {'enabled': 1}, {'strength': 1.5},
                       {'strength': 101}, {'strength': 0, 'enabled': False}, {'start': 1},
                       {'end': 1}, {'start': 1, 'end': 1}, {'start': 2, 'end': 4.1}]:
            cases.append([dict(REGION, **change)])
        for value in cases:
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, '马赛克'):
                self.clip(mosaics=value)

    def test_chroma_alignment_rounds_outwards_within_picture(self):
        self.assertEqual(_mosaic_span(.1, .2, 240), (24, 48))
        self.assertEqual(_mosaic_span(.251, .1, 100), (24, 12))
        self.assertEqual(_mosaic_span(.999, .001, 100), (98, 2))


@unittest.skipUnless(os.environ.get('VIDEOCUT_INTEGRATION') == '1', 'Enable real FFmpeg tests')
class MosaicRenderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.assets = {}

    def source(self, key, picture):
        path = self.folder / f'{key}.mkv'
        run(ffmpeg_args() + ['-f', 'lavfi', '-i', picture, '-c:v', 'ffv1', path])
        self.assets[key] = dict(probe(path), path=path)

    def frames(self, timeline, preview=False):
        path = self.folder / 'result.mp4'
        info = render_timeline(timeline, self.assets, path, preview=preview)
        data = run(ffmpeg_args() + ['-i', path, '-an', '-pix_fmt', 'gray', '-f', 'rawvideo', '-'])
        return np.frombuffer(data, np.uint8).reshape(-1, info['height'], info['width'])

    def test_timed_patch_starts_and_stops_inside_held_frames(self):
        self.source('stripes', "nullsrc=s=320x240:r=2:d=2,geq=lum='if(mod(X,2),235,16)':cb=128:cr=128")
        clip = {'asset_id': 'stripes', 'start': .2, 'end': 1.4, 'speed': 1.5, 'blur': True,
                'mosaics': [dict(REGION, start=.35, end=.8), dict(REGION, x=.5),
                            dict(REGION, enabled=False, y=.5),
                            dict(REGION, x=.999, y=.999, w=.001, h=.001)]}
        frames = self.frames({'clips': [clip]})
        self.assertEqual(len(frames), 24)
        # The two high-contrast regions share a source frame when the left
        # mask switches on. Only the requested output frames should change.
        left = frames[:, 10:110, 10:150].std(axis=(1, 2))
        self.assertLess(left[3:12].max(), 30)
        self.assertGreater(min(left[:3].min(), left[12:].min()), 100)
        self.assertLess(frames[:, 10:110, 170:310].std(axis=(1, 2)).max(), 30)
        self.assertGreater(frames[:, 130:230, 10:150].std(axis=(1, 2)).min(), 100)

    def test_stronger_mask_wins_overlaps_after_rotation_and_sar_correction(self):
        source, rotated = self.folder / 'source.mp4', self.folder / 'rotated.mp4'
        picture = "nullsrc=s=320x240:r=30:d=1,geq=lum='if(lt(mod(X,6),3),235,16)':cb=128:cr=128,setsar=4/3"
        run(ffmpeg_args() + ['-f', 'lavfi', '-i', picture, '-c:v', 'libx264', source])
        run(ffmpeg_args() + ['-display_rotation', '90', '-i', source, '-c', 'copy', rotated])
        self.assets['rotated'] = dict(probe(rotated), path=rotated)
        clip = {'asset_id': 'rotated', 'mosaics': [dict(REGION, strength=100),
                                                   dict(REGION, x=.25, y=.25, strength=1)]}
        frames = self.frames({'clips': [clip]})
        self.assertEqual(frames.shape, (30, 426, 240))
        self.assertLess(frames[:, 110:200, 70:110].std(axis=(1, 2)).max(), 35)
        self.assertGreater(frames[:, 110:200, 130:170].std(axis=(1, 2)).min(), 85)

    def test_portrait_region_before_dissolve_and_overlay_in_both_render_sizes(self):
        self.source('wide', 'color=white:s=960x240:r=30:d=1.4')
        self.source('portrait', "nullsrc=s=160x240:r=30:d=1,geq=lum='if(lt(mod(X,4),2),235,16)':cb=128:cr=128")
        timeline = {'video_tracks': 2, 'transition': .2, 'clips': [
            {'asset_id': 'wide'},
            {'asset_id': 'portrait', 'offset': .2, 'end': .6, 'track': 1,
             'mosaics': [dict(REGION, h=1, strength=100)]},
            {'asset_id': 'portrait', 'end': .6, 'track': 1},
        ]}
        for preview in (True, False):
            with self.subTest(preview=preview), patch('videocut.montage.VIDEO_INPUTS_PER_PASS', 2):
                frames = self.frames(timeline, preview=preview)
                self.assertEqual(len(frames), 42)
                center = frames.shape[2] // 2
                left = frames[:, 30:170, center-60:center-10].std(axis=(1, 2))
                right = frames[:, 30:170, center+10:center+60].std(axis=(1, 2))
                self.assertLess(left[6:19].max(), 35)
                self.assertGreater(right[6:36].min(), 85)
                self.assertGreater(left[24:36].min(), 85)
                self.assertGreater(left[21], 40)
                self.assertLess(left[21], 80)
                self.assertLess(frames[6:36, :, :100].max(), 5)
                self.assertGreater(frames[[5, 36], 8:-8, 8:-8].min(), 245)
