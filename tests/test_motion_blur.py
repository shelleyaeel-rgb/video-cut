import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from videocut.media import ffmpeg_args, probe, run
from videocut.pipeline import generate, motion_blur_level
from videocut.project_store import ProjectStore


class MotionBlurTests(unittest.TestCase):
    def test_old_settings_and_invalid_levels(self):
        self.assertEqual(motion_blur_level({}), 'off')
        for level in ('off', 'light', 'medium', 'strong'):
            self.assertEqual(motion_blur_level({'motion_blur': level}), level)
        for level in ('other', None, True):
            with self.assertRaises(ValueError):
                motion_blur_level({'motion_blur': level})

    @unittest.skipUnless(os.environ.get('VIDEOCUT_INTEGRATION') == '1', 'Enable real FFmpeg tests')
    def test_motion_edges_across_strengths_and_presets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / 'source.mkv'
            static_hud = 'between(Y,8,16)*between(X,16,31)'
            moving_stripes = 'between(Y,32,47)*lt(mod(X-2*N+10000,40),5)'
            picture = f"nullsrc=s=128x64:r=60:d=6,geq=lum='if({static_hud}+{moving_stripes},235,16)':cb=128:cr=128"
            run(ffmpeg_args() + ['-f', 'lavfi', '-i', picture, '-f', 'lavfi', '-i',
                                 'sine=frequency=440:sample_rate=48000:duration=6',
                                 '-c:v', 'ffv1', '-c:a', 'pcm_s16le', video])
            store = ProjectStore(root / 'sessions.sqlite')
            session = store.create_session(source_path=video)['id']
            store.upsert_marker(session, {'time': 3., 'end': 3.2, 'source': 'manual'})
            metadata = probe(video)
            self.assertEqual(metadata['source_fps'], 60.)
            store.finalize_asset(session, metadata=metadata)

            def export(preset, level, mode='montage'):
                spec, source = store.build_generation_spec(session, {
                    'target': 5, 'effect_preset': preset, 'motion_blur': level}, mode=mode)
                return generate(spec, recording_source=source)

            def decode(movie, args):
                return run(ffmpeg_args() + ['-i', movie['output'], *args, '-'])

            with patch('videocut.pipeline.ROOT', root):
                for preset, levels in [('none', ('off', 'light', 'medium', 'strong')),
                                       ('fast_finish', ('off', 'strong'))]:
                    with self.subTest(preset=preset):
                        intermediate_pixels = []
                        for level in levels:
                            movie = export(preset, level)
                            self.assertEqual(movie['settings']['motion_blur'], level)
                            pcm = decode(movie, ['-vn', '-f', 's16le'])
                            frames = np.frombuffer(decode(movie, ['-an', '-pix_fmt', 'gray', '-f', 'rawvideo']),
                                                   np.uint8).reshape(-1, 64, 128)
                            hud = frames[12, 12, :48].astype(int)
                            stripe = frames[12, 40, :].astype(int)
                            # Trailing samples at the rear of the moving bars that
                            # would otherwise be black are progressively brighter.
                            if level == 'off':
                                original, original_audio, original_hud = movie, pcm, hud
                                frame_count = len(frames)
                                black_pixels = stripe < 8
                            self.assertEqual(movie['clips'], original['clips'])
                            self.assertEqual(movie['duration'], original['duration'])
                            self.assertEqual(pcm, original_audio)
                            np.testing.assert_allclose(hud, original_hud, atol=5)
                            self.assertEqual(len(frames), frame_count)
                            intermediate_pixels.append(stripe[black_pixels].mean())
                        self.assertTrue(all(b > a + .5 for a, b in zip(intermediate_pixels, intermediate_pixels[1:])),
                                        intermediate_pixels)
                collection = export('fast_finish', 'strong', mode='collection')
                self.assertEqual(collection['settings']['motion_blur'], 'off')
