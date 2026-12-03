import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
import wave

import numpy as np

from videocut import voice_effect
from videocut.audio_model import SAMPLE_RATE
from videocut.media import Cancelled, Context
from videocut.separator import separate_wave


class TimelineVoiceTests(unittest.TestCase):
    asset_id = '1' * 32

    def test_cache_identity_uses_source_samples_and_rejects_invalid_ranges(self):
        key = voice_effect.voice_key(self.asset_id, .5, 1)
        self.assertEqual(voice_effect.voice_key(self.asset_id, .5 + 1e-8, 1), key)
        self.assertNotEqual(voice_effect.voice_key(self.asset_id, 0, 1), key)
        self.assertNotEqual(voice_effect.voice_key('2' * 32, .5, 1), key)
        for ident, start, end in [('../file', 0, 1), (self.asset_id, 1, 1),
                                  (self.asset_id, False, 1), (self.asset_id, 0, float('inf'))]:
            with self.subTest(ident=ident, start=start), self.assertRaises(ValueError):
                voice_effect.voice_key(ident, start, end)

    def test_long_silence_exceeds_old_duration_limit_and_stays_sample_aligned(self):
        frames = SAMPLE_RATE * 122 + 17
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'source.wav'
            dest = Path(folder) / 'clean.wav'
            with wave.open(str(source), 'wb') as wav:
                wav.setparams((2, 2, SAMPLE_RATE, frames, 'NONE', 'not compressed'))
                for _ in range(122):
                    wav.writeframesraw(bytes(4 * SAMPLE_RATE))
                wav.writeframesraw(bytes(4 * 17))
            progress = []
            gain = separate_wave(source, dest, lambda _: self.fail('silent window ran inference'),
                                 lambda done,total: progress.append((done, total)))
            self.assertEqual(gain, 1)
            self.assertGreater(len(progress), 20)
            self.assertEqual(progress[-1], (len(progress), len(progress)))
            self.assertTrue(voice_effect.cached_audio_valid(dest, frames))
            with wave.open(str(dest), 'rb') as wav:
                wav.setpos(frames - 100)
                self.assertEqual(wav.readframes(100), bytes(400))

    def test_damaged_riff_chunk_length_is_treated_as_missing_cache(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / (voice_effect.voice_key(self.asset_id, 0, 1) + '.wav')
            with wave.open(str(path), 'wb') as wav:
                wav.setparams((2, 2, SAMPLE_RATE, 0, 'NONE', 'not compressed'))
                wav.writeframes(bytes(4 * SAMPLE_RATE))
            with path.open('r+b') as wav:
                wav.seek(16)
                wav.write(bytes.fromhex('ff ff ff ff'))
            self.assertIsNone(voice_effect.cached_voice(self.asset_id, 0, 1, folder))

    def test_whole_selection_has_one_gain_even_after_later_loud_passage(self):
        frames = SAMPLE_RATE * 9
        tone = np.sin(np.arange(frames) * 2 * np.pi * 440 / SAMPLE_RATE)
        volume = np.where(np.arange(frames) < SAMPLE_RATE * 6, .18, .7)
        stereo = np.tile((tone * volume * 32767).astype('<i2')[:,None], (1, 2))
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'source.wav'
            dest = Path(folder) / 'clean.wav'
            with wave.open(str(source), 'wb') as wav:
                wav.setparams((2,2,SAMPLE_RATE,0,'NONE','not compressed'))
                wav.writeframes(stereo.tobytes())
            gain = separate_wave(source, dest, lambda spectrum: -spectrum, lambda *_: None)
            self.assertLess(gain, .8)
            with wave.open(str(dest), 'rb') as wav:
                clean = np.frombuffer(wav.readframes(frames), '<i2').reshape(-1,2)[:,0]
            # Check both sides and the interior overlap of the inference windows.
            for second in (1, 2.5, 5.4, 7):
                region = slice(round(second * SAMPLE_RATE), round((second + .5) * SAMPLE_RATE))
                np.testing.assert_allclose(clean[region], stereo[region,0] * (2.009 * gain), atol=10)

    @unittest.skipUnless(os.environ.get('VIDEOCUT_INTEGRATION') == '1', 'Requires FFmpeg')
    def test_preparation_keeps_source_time_reuses_results_and_recovers_from_cancel(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'source.wav'
            cache_dir = Path(folder) / 'cache'
            frames = 2 * SAMPLE_RATE
            stereo = np.tile((np.arange(frames) % 17000).astype('<i2')[:,None], (1, 2))
            with wave.open(str(source), 'wb') as wav:
                wav.setparams((2,2,SAMPLE_RATE,0,'NONE','not compressed'))
                wav.writeframes(stereo.tobytes())
            asset = {'id': self.asset_id, 'duration': 2, 'audio_tracks': [{}], 'path': source}
            start, end = .35, 1.32
            first, last = round(start * SAMPLE_RATE), round(end * SAMPLE_RATE)

            def cancel(source, dest, ctx, *_):
                dest.write_bytes(b'partial output')
                ctx.cancel()
                ctx.check()

            def copy(source, dest, *_):
                shutil.copyfile(source, dest)

            with patch.object(voice_effect, 'require_model'), patch.object(voice_effect, 'run_separator', cancel):
                with self.assertRaises(Cancelled):
                    voice_effect.prepare_voice(asset, start, end, cache_dir)
            self.assertEqual(list(cache_dir.iterdir()), [])
            with patch.object(voice_effect, 'require_model'), patch.object(voice_effect, 'run_separator', copy):
                ready = voice_effect.prepare_voice(asset, start, end, cache_dir)
                with wave.open(str(ready), 'rb') as wav:
                    self.assertEqual(wav.readframes(wav.getnframes()), stereo[first:last].tobytes())
                with ready.open('rb+') as cache:
                    cache.truncate(ready.stat().st_size - 1)
                self.assertIsNone(voice_effect.cached_voice(self.asset_id, start, end, cache_dir))
                self.assertEqual(voice_effect.prepare_voice(asset, start, end, cache_dir), ready)
            with patch.object(voice_effect, 'require_model', side_effect=AssertionError('already cached')):
                self.assertEqual(voice_effect.prepare_voice(asset, start, end, cache_dir, Context()), ready)
