import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from videocut.fight_story import plan_fight_story
from videocut.media import ffmpeg_args, probe, run
from videocut.pipeline import generate
from videocut.project_store import ProjectStore


@unittest.skipUnless(os.environ.get('VIDEOCUT_INTEGRATION') == '1', 'Enable real FFmpeg tests')
class StoryExportTests(unittest.TestCase):
    def test_recording_export_keeps_picture_and_game_sound_in_sync_with_optional_music(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, music = root/'source.mkv', root/'music.wav'
            events = [dict(time=6., end=6.2), dict(time=7.8, end=8.)]
            hold = next(c for c in plan_fight_story(events, 14., 8.) if c['phase'] == 'hold')
            # Both a full-screen visual pulse and a game tone start at this source instant.
            pulse = round((hold['start'] + hold['source_duration'] * .4) * 60) / 60
            visible = f'gte(t,{pulse-.0001:.9f})*lt(t,{pulse+.1-.0001:.9f})'
            picture = f"color=black:size=160x90:rate=60:duration=14,drawbox=color=white:t=fill:enable='{visible}'"
            soundtrack = f"aevalsrc='0.55*sin(2*PI*1570*t)*{visible}':s=48000:d=14"
            run(ffmpeg_args() + ['-f', 'lavfi', '-i', picture, '-f', 'lavfi', '-i', soundtrack,
                                 '-c:v', 'libx264', '-preset', 'ultrafast', '-c:a', 'pcm_s16le', source])
            run(ffmpeg_args() + ['-f', 'lavfi', '-i', 'sine=frequency=317:sample_rate=48000:duration=7',
                                 '-c:a', 'pcm_s16le', music])
            store = ProjectStore(root/'projects.sqlite')
            session = store.create_session(source_path=source)['id']
            for event in events:
                store.upsert_marker(session, {**event, 'source': 'manual'})
            store.finalize_asset(session, metadata=probe(source))

            with patch('videocut.pipeline.ROOT', root):
                def export(mode, bgm=''):
                    spec, selected = store.build_generation_spec(session, {
                        'target': 8., 'music': str(bgm), 'music_start': 1., 'effect_preset': 'fight_story',
                    }, mode=mode)
                    return generate(spec, recording_source=selected)

                plain = export('montage')
                scored = export('montage', music)
                collection = export('collection', music)

            self.assertEqual([c['phase'] for c in plain['clips']], ['setup','hold','action','aftermath'])
            self.assertEqual(plain['audio_processing']['music']['mode'], 'none')
            self.assertEqual(scored['audio_processing']['music']['mode'], 'keep')
            self.assertAlmostEqual(plain['duration'], 8., delta=.05)
            self.assertAlmostEqual(scored['duration'], 6., delta=.05)  # seven seconds of music starting at one
            self.assertTrue(scored['output_meta']['audio_tracks'])
            self.assertFalse(any('phase' in clip for clip in collection['clips']))
            self.assertEqual(collection['settings']['strength'], 0.)
            self.assertEqual(collection['audio_processing']['music']['mode'], 'none')

            def audio_samples(output):
                data = run(ffmpeg_args() + ['-i', output, '-vn', '-ar', '16000', '-ac', '1',
                                           '-f', 'f32le', '-'])
                return np.frombuffer(data, dtype='<f4')

            quiet, music_mix = audio_samples(plain['output']), audio_samples(scored['output'])
            # At the opening the synthetic game is silent, so this spectrum
            # confirms that the optional 317 Hz soundtrack reached the actual movie.
            intro = slice(3200, 6400)
            self.assertLess(np.abs(quiet[intro]).max(), .005)
            spectrum = np.abs(np.fft.rfft(music_mix[intro] * np.hanning(3200))) / 3200
            band = spectrum[60:68]
            self.assertAlmostEqual((60 + np.argmax(band)) * 5, 317, delta=3)
            self.assertGreater(band.max(), .01)

            pixels = run(ffmpeg_args() + ['-i', plain['output'], '-an', '-vf', 'scale=2:2',
                                         '-pix_fmt', 'gray', '-f', 'rawvideo', '-'])
            brightness = np.frombuffer(pixels, np.uint8).reshape(-1, 4).mean(axis=1)
            hold = next(c for c in plain['clips'] if c['phase'] == 'hold')
            frame0, frame1 = (round(t*30) for t in (hold['output_start'], hold['output_start']+hold['duration']))
            lit = np.flatnonzero(brightness[frame0:frame1] > 150)
            sound0, sound1 = (round(t*16000/30) for t in (frame0, frame1))
            active = np.flatnonzero(np.abs(quiet[sound0:sound1]) > .03)
            # The preset also generates a separate intake sound at the end of the hold.
            bursts = np.split(active, np.flatnonzero(np.diff(active) > .015 * 16000) + 1)
            audible = bursts[0]
            self.assertGreater(len(lit), 2)
            self.assertGreater(len(audible), 1000)
            self.assertAlmostEqual(lit[0]/30, audible[0]/16000, delta=1/30+.002)
            self.assertAlmostEqual((lit[-1]+1)/30, audible[-1]/16000, delta=1/30+.002)
            mapped = (pulse - hold['start']) / hold['playback_rate']
            self.assertAlmostEqual(lit[0]/30, mapped, delta=.05)
