import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from videocut.fight_story import plan_fast_finish, source_to_output
from videocut.media import ffmpeg_args, probe, run
from videocut.pipeline import generate
from videocut.project_store import ProjectStore


@unittest.skipUnless(os.environ.get('VIDEOCUT_INTEGRATION') == '1', 'Enable real FFmpeg tests')
class FastFinishExportTests(unittest.TestCase):
    def test_short_optional_score_preserves_the_unscored_timeline_and_gameplay_sync(self):
        events = [{'time': 5., 'end': 5.15}, {'time': 7.7, 'end': 7.85}]
        clips = plan_fast_finish(events, 12., 8.)
        pulses = {}
        for clip in clips:
            if clip['phase'] in ('action', 'aftermath'):
                pulses[clip['phase']] = round((clip['start'] + .3*clip['source_duration'])*60) / 60
        # A 60 fps visual pulse and a game tone share the same source timestamp.
        signal = '+'.join(f'between(t,{t-.00001:.8f},{t+.12:.8f})' for t in pulses.values())
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video, music = root/'game.mkv', root/'short.wav'
            run(ffmpeg_args() + ['-f', 'lavfi', '-i',
                f"color=black:s=160x90:r=60:d=12,drawbox=color=white:t=fill:enable='{signal}'",
                '-f', 'lavfi', '-i', f"aevalsrc='0.6*sin(2*PI*1400*t)*({signal})':s=48000:d=12",
                '-c:v', 'libx264', '-preset', 'ultrafast', '-c:a', 'pcm_s16le', video])
            run(ffmpeg_args() + ['-f', 'lavfi', '-i', 'sine=frequency=350:sample_rate=48000:duration=0.75',
                                 '-c:a', 'pcm_s16le', music])
            store = ProjectStore(root/'project.sqlite')
            ident = store.create_session(source_path=video)['id']
            for event in events:
                store.upsert_marker(ident, {**event, 'source': 'manual'})
            store.finalize_asset(ident, metadata=probe(video))
            with patch('videocut.pipeline.ROOT', root), patch('videocut.pipeline.music_peaks',
                    side_effect=AssertionError('Fast-finish timing is independent of music')):
                def export(bgm):
                    spec, source = store.build_generation_spec(ident, {'target': 8., 'music': bgm,
                        'effect_preset': 'fast_finish'}, mode='montage')
                    return generate(spec, recording_source=source)

                plain, scored = export(''), export(str(music))
            self.assertEqual(plain['clips'], scored['clips'])
            self.assertEqual(plain['duration'], scored['duration'])
            self.assertGreater(plain['duration'], 7.)
            self.assertTrue(all(1.1 <= c['playback_rate'] <= 1.2 for c in plain['clips'][:-1]))
            self.assertLess(plain['clips'][-1]['playback_rate'], 1.)

            def samples(movie):
                raw = run(ffmpeg_args() + ['-i', movie['output'], '-vn', '-ac', '1',
                                           '-ar', '16000', '-f', 'f32le', '-'])
                return np.frombuffer(raw, '<f4')

            quiet, score = samples(plain), samples(scored)
            opening = score[3200:4800]
            frequency = np.argmax(np.abs(np.fft.rfft(opening * np.hanning(len(opening))))) * 10
            self.assertAlmostEqual(frequency, 350, delta=10)
            self.assertGreater(np.abs(opening).mean(), .015)
            self.assertLess(np.abs(score[round(.69*16000):round(.74*16000)]).mean(), np.abs(opening).mean()*.2)
            self.assertLess(np.abs(score[16000:18000]).max(), .005)
            self.assertLess(np.abs(quiet[3200:4800]).max(), .005)

            raw = run(ffmpeg_args() + ['-i', plain['output'], '-an', '-vf', 'scale=2:2',
                                       '-pix_fmt', 'gray', '-f', 'rawvideo', '-'])
            brightness = np.frombuffer(raw, np.uint8).reshape(-1, 4).mean(axis=1)
            for clip in plain['clips']:
                if clip['phase'] not in pulses:
                    continue
                expected = source_to_output(clip, pulses[clip['phase']])
                frame = int((expected-.1)*30)
                sample = int((expected-.1)*16000)
                light = np.flatnonzero(brightness[frame:frame+10] > 110)
                tone = np.flatnonzero(np.abs(quiet[sample:sample+4800]) > .05)
                self.assertGreater(len(light), 0)
                self.assertGreater(len(tone), 100)
                picture_onset, audio_onset = (frame+light[0])/30, (sample+tone[0])/16000
                self.assertAlmostEqual(picture_onset, audio_onset, delta=1/30+.002)
                self.assertAlmostEqual(audio_onset, expected, delta=.01)
