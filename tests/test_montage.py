from array import array
import math
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from videocut.media import ffmpeg_args, probe, run
from videocut.montage import DEFAULT_PRESET, render_timeline, validate_timeline
from videocut.voice_effect import voice_key


class TimelineValidationTests(unittest.TestCase):
    assets = {'v': {'duration': 2, 'width': 80, 'height': 60, 'audio_tracks': [{}]},
              'm': {'duration': 2, 'width': 0, 'audio_tracks': [{}]}}

    def test_preset_applies_defaults_and_respects_explicit_clip_settings(self):
        draft = {'preset': 'default', 'clips': [
            {'asset_id': 'v'}, {'asset_id': 'v', 'speed': 1, 'blur': False, 'volume': 0},
            {'asset_id': 'v', 'transition_in': 0}], 'music': [{'asset_id': 'm'}]}
        plan = validate_timeline(draft, self.assets)
        self.assertEqual([clip.frames for clip in plan.clips], [80, 60, 80])
        self.assertEqual([clip.overlap for clip in plan.clips], [0, 12, 0])
        self.assertTrue(plan.clips[0].blur)
        self.assertFalse(plan.clips[1].blur)
        self.assertEqual([clip.volume for clip in plan.clips], [1., 0., 1.])
        self.assertEqual(plan.music[0].volume, .35)
        self.assertEqual(plan.clips[0].blur_strength, 'normal')
        self.assertEqual(plan.fade_frames, 0)
        del draft['preset']
        self.assertEqual(validate_timeline(draft, self.assets).clips[0].frames, 60)

    def test_new_preset_fades_once_and_preserves_explicit_edits(self):
        draft = {'preset': DEFAULT_PRESET['id'], 'clips': [
            {'asset_id': 'v'}, {'asset_id': 'v', 'speed': .5, 'blur_strength': 'normal'}]}
        plan = validate_timeline(draft, self.assets)
        self.assertEqual(DEFAULT_PRESET['id'], 'default-v2')
        self.assertEqual([clip.speed for clip in plan.clips], [1.15, .5])
        self.assertEqual([clip.blur_strength for clip in plan.clips], ['light', 'normal'])
        self.assertEqual((plan.frames, plan.fade_frames), (52 + 120 - 12, 24))
        draft['fade_out'] = 0
        self.assertEqual(validate_timeline(draft, self.assets).fade_frames, 0)
        draft['fade_out'] = 2
        draft['clips'] = [{'asset_id': 'v', 'end': .12}]
        self.assertEqual(validate_timeline(draft, self.assets).fade_frames, 3)

    def test_short_neighbors_limit_each_dissolve_and_splits_override_it(self):
        rows = [{'asset_id': 'v'}, {'asset_id': 'v', 'end': .20},
                {'asset_id': 'v', 'end': .40, 'speed': .5}, {'asset_id': 'v', 'transition_in': 0}]
        plan = validate_timeline({'clips': rows}, self.assets)
        self.assertEqual([c.overlap for c in plan.clips], [0, 3, 3, 0])
        self.assertEqual(plan.frames, 60 + 6 + 24 + 60 - 6)

    def test_invalid_track_content_and_numbers(self):
        for change in [{'speed': float('nan')}, {'volume': -1}, {'end': 3},
                       {'start': 1, 'end': 1}, {'blur': 'false'}, {'asset_id': 'm'},
                       {'asset_id': 'unknown'}, {'asset_id': []}, {'speed': True},
                       {'blur_strength': 'heavy'}, {'blur_strength': None}]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_timeline({'clips': [{'asset_id': 'v', **change}]}, self.assets)
        with self.assertRaises(ValueError):
            validate_timeline({'music': [{'asset_id': 'm'}]}, self.assets)
        draft = validate_timeline({'music': [{'asset_id': 'm'}]}, self.assets, allow_empty=True)
        self.assertEqual(draft.frames, 0)
        for fade in [-.1, float('inf'), 3, True]:
            with self.subTest(fade=fade), self.assertRaises(ValueError):
                validate_timeline({'fade_out': fade}, self.assets, allow_empty=True)

    def test_tracks_keep_independent_positions_and_frame_rounded_audio_length(self):
        draft = {'video_tracks': 2, 'audio_tracks': 2, 'clips': [
            {'asset_id': 'v', 'track': 1, 'offset': .5},
            {'asset_id': 'v', 'end': 1},
            {'asset_id': 'v', 'track': 1, 'end': 1, 'audio_detached': True},
            {'asset_id': 'v', 'end': .5, 'offset': .1}], 'music': [
            {'asset_id': 'v', 'track': 1, 'offset': 3.5, 'end': 1, 'speed': 1.15}]}
        plan = validate_timeline(draft, self.assets)
        self.assertEqual([(run.position, run.frames) for run in plan.runs], [(0, 45), (15, 78)])
        self.assertEqual(plan.runs[1].clips[1].volume, 0)
        self.assertEqual(plan.frames, 105 + 26)
        for field, value in [('video_tracks', -1), ('audio_tracks', True), ('video_tracks', 1)]:
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                validate_timeline(dict(draft, **{field: value}), self.assets)
        for change in [{'speed': 0}, {'track': -1}, {'track': 2}, {'follow_video_end': 1},
                       {'envelope': [[0, 2]]}, {'envelope': [[1, .5], [.5, 1]]}]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_timeline(dict(draft, music=[{'asset_id': 'm', **change}]), self.assets)

    def test_migrated_music_follows_the_current_video_end(self):
        music = {'asset_id': 'm', 'offset': .25, 'start': .5, 'speed': .5, 'follow_video_end': True}
        draft = {'audio_tracks': 1, 'clips': [{'asset_id': 'v', 'end': 1}], 'music': [music]}
        plan = validate_timeline(draft, self.assets)
        self.assertEqual((plan.frames, plan.music[0].end), (30, .875))
        draft['clips'][0]['end'] = 2
        plan = validate_timeline(draft, self.assets)
        self.assertEqual((plan.frames, plan.music[0].end), (60, 1.375))
        draft['clips'] = []
        self.assertEqual(validate_timeline(draft, self.assets, allow_empty=True).frames, 0)
        with self.assertRaisesRegex(ValueError, '添加视频.*随视频结尾停止'):
            validate_timeline(draft, self.assets)


@unittest.skipUnless(os.environ.get('VIDEOCUT_INTEGRATION') == '1', 'Enable real FFmpeg tests')
class MontageRenderTests(unittest.TestCase):
    def test_voice_preview_and_export_use_the_same_source_time_and_volume_curve(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            ident = 'a' * 32
            key = voice_key(ident, 1, 3)
            cache_file = folder / (key + '.wav')
            run(ffmpeg_args() + ['-f', 'lavfi', '-i', 'sine=frequency=770:duration=2',
                                 '-ar', '44100', '-ac', '2', cache_file])
            original = folder / 'original.wav'
            run(ffmpeg_args() + ['-f', 'lavfi', '-i', 'sine=frequency=330:duration=4', original])
            assets = {ident: dict(probe(original), path=original),
                      'reference': dict(probe(cache_file), path=cache_file)}
            item = {'asset_id': ident, 'start': 1.5, 'end': 2.75, 'offset': .2, 'speed': 1.5,
                    'volume': .8, 'envelope': [[1.75, .2], [2.5, 1.]],
                    'voice_effect': {'key': key, 'start': 1, 'end': 3}}
            reference = dict(item, asset_id='reference', start=.5, end=1.75,
                             envelope=[[.75, .2], [1.5, 1.]])
            del reference['voice_effect']
            def rendered_audio(clip, preview):
                path = folder / 'output.mp4'
                render_timeline({'audio_tracks': 1, 'music': [clip]}, assets, path,
                                preview=preview, voice_directory=folder)
                return run(ffmpeg_args() + ['-i', path, '-vn', '-f', 's16le', '-'])
            expected = rendered_audio(reference, True)
            self.assertTrue(any(expected))
            for preview in (True, False):
                self.assertEqual(rendered_audio(item, preview), expected)

    def test_overlays_reveal_lower_picture_and_mix_attached_and_detached_audio(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            assets = {}
            for color, frequency in [('red', 330), ('blue', 770)]:
                path = folder / f'{color}.mkv'
                run(ffmpeg_args() + ['-f', 'lavfi', '-i', f'color={color}:s=96x64:r=30:d=2',
                                     '-f', 'lavfi', '-i', f'sine=frequency={frequency}:duration=2',
                                     '-c:v', 'ffv1', '-c:a', 'pcm_s16le', path])
                assets[color] = dict(probe(path), path=path)
            timeline = {'video_tracks': 2, 'audio_tracks': 2, 'clips': [
                {'asset_id': 'red', 'end': 1.2, 'offset': .2},
                {'asset_id': 'blue', 'track': 1, 'end': .4, 'offset': .4, 'audio_detached': True},
                {'asset_id': 'blue', 'track': 1, 'end': .2, 'offset': 1}], 'music': [
                {'asset_id': 'blue', 'start': .25, 'end': .75, 'speed': .5, 'offset': 1.5,
                 'volume': 1, 'envelope': [[.1, 0], [.45, 0], [.55, 1]]},
                {'asset_id': 'red', 'track': 1, 'end': .45, 'offset': 2, 'volume': 1},
                {'asset_id': 'blue', 'offset': 1.2, 'volume': 1, 'follow_video_end': True}]}
            movie = folder / 'layers.mp4'
            # Exercise gaps and visibility both directly and across an intermediate pass.
            for limit in (8, 2):
                with self.subTest(limit=limit), patch('videocut.montage.VIDEO_INPUTS_PER_PASS', limit):
                    result = render_timeline(timeline, assets, movie)
                    self.assertEqual(result['duration'], 2.5)
                    pixels = run(ffmpeg_args() + ['-i', movie, '-an', '-vf', 'scale=2:2',
                                                  '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'])
                    self.assertEqual(len(pixels), 75 * 12)
                    for frame in [0, 5, 42, 74]:
                        self.assertLess(max(pixels[frame*12:frame*12+3]), 8)
                    for frame in [6, 11, 24, 29, 36, 41]:
                        self.assertGreater(pixels[frame*12], 220)
                    for frame in [12, 23, 30, 35]:
                        self.assertGreater(pixels[frame*12+2], 220)
                    samples = array('f', run(ffmpeg_args() + ['-i', movie, '-vn', '-ar', '8000',
                                                              '-ac', '1', '-f', 'f32le', '-']))

                    def tone(start, frequency):
                        # Magnitude at one source frequency in an 80 ms window.
                        segment = samples[round(start * 8000):round((start + .08) * 8000)]
                        phase = 2 * math.pi * frequency / 8000
                        x = sum(v * math.cos(i * phase) for i, v in enumerate(segment))
                        y = sum(v * math.sin(i * phase) for i, v in enumerate(segment))
                        return math.hypot(x, y) / len(segment)

                    self.assertGreater(tone(.5, 330), .025)    # Covered lower video's sound.
                    self.assertLess(tone(.5, 770), .002)       # No duplicate from detached video.
                    self.assertGreater(tone(1.05, 770), .025)  # Attached top video's own sound.
                    self.assertGreater(tone(1.26, 770), .025)  # Legacy BGM under the last picture.
                    self.assertLess(tone(1.65, 770), .002)     # BGM stops; independent fade is still zero.
                    self.assertGreater(tone(2.25, 330), .025)  # Both audio tracks play together.
                    self.assertGreater(tone(2.25, 770), .025)

            render_timeline(dict(timeline, clips=[]), assets, movie, preview=True)
            self.assertAlmostEqual(probe(movie)['duration'], 2.5, delta=.002)
            frame = run(ffmpeg_args() + ['-ss', '2.25', '-i', movie, '-an', '-frames:v', '1',
                                         '-vf', 'scale=2:2', '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'])
            self.assertEqual(len(frame), 12)
            self.assertLess(max(frame), 3)

    def test_last_decoded_frame_is_fully_black_after_detailed_footage(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            source, movie = folder / 'pattern.mkv', folder / 'finish.mp4'
            run(ffmpeg_args() + ['-f', 'lavfi', '-i', 'testsrc2=s=320x180:r=60:d=2',
                                 '-c:v', 'ffv1', source])
            assets = {'v': dict(probe(source), path=source)}
            for preview in (True, False):
                render_timeline({'preset': 'default-v2', 'clips': [{'asset_id': 'v'}]},
                                assets, movie, preview=preview)
                last = run(ffmpeg_args() + ['-i', movie, '-vf', "select='eq(n,51)'", '-an', '-frames:v', '1',
                                            '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'])
                self.assertEqual(len(last), 320 * 180 * 3)
                self.assertEqual(max(last), 0)

    def test_picture_only_ending_is_applied_to_final_assembled_video(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            source = folder / 'white-with-tone.mkv'
            run(ffmpeg_args() + ['-f', 'lavfi', '-i', 'color=white:s=96x64:r=30:d=2',
                                 '-f', 'lavfi', '-i', 'sine=frequency=330:duration=2',
                                 '-c:v', 'ffv1', '-c:a', 'pcm_s16le', source])
            assets = {'v': dict(probe(source), path=source)}
            timeline = {'preset': 'default-v2', 'clips': [{'asset_id': 'v', 'end': 1.15}] * 5,
                        'music': [{'asset_id': 'v', 'offset': 2, 'volume': .35}]}
            movie = folder / 'out.mp4'

            def decode_picture():
                return run(ffmpeg_args() + ['-i', movie, '-an', '-vf', 'scale=2:2', '-pix_fmt',
                                            'rgb24', '-f', 'rawvideo', '-'])

            def decode_audio():
                return run(ffmpeg_args() + ['-i', movie, '-vn', '-f', 's16le', '-'])

            with patch('videocut.montage.VIDEO_INPUTS_PER_PASS', 2):
                render_timeline(timeline, assets, movie)
                pixels, scored = decode_picture(), decode_audio()
                render_timeline(dict(timeline, fade_out=0), assets, movie)
                self.assertEqual(scored, decode_audio())
            brightness = pixels[::12]
            self.assertEqual(len(brightness), 5 * 30 - 4 * 12)
            self.assertGreater(min(brightness[:-23]), 250)   # Every earlier batch stays white.
            self.assertTrue(110 < brightness[-12] < 135)
            self.assertEqual(pixels[-12:], bytes(12))
            self.assertTrue(all(a >= b for a, b in zip(brightness[-24:], brightness[-23:])))
            self.assertGreater(min(decode_picture()[-12:]), 250)

            for end, frames in [(.12, 3), (.02, 1)]:
                # A very short timeline still reaches black on its final frame.
                render_timeline({'preset': 'default-v2', 'clips': [{'asset_id': 'v', 'end': end}]},
                                assets, movie, preview=True)
                pixels = decode_picture()
                self.assertEqual(len(pixels), frames * 12)
                self.assertEqual(pixels[-12:], bytes(12))
                if frames == 3:
                    self.assertGreater(pixels[0], 250)
                    self.assertTrue(110 < pixels[12] < 140)

    def test_trim_between_keyframes_then_repeat_final_displayed_frame(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            source = folder / 'keyframes.mp4'
            run(ffmpeg_args() + ['-f', 'lavfi', '-i',
                                 "color=red:s=96x64:r=25:d=2,drawbox=color=blue:t=fill:enable='gte(t,1)'",
                                 '-c:v', 'libx264', '-g', '80', '-sc_threshold', '0', source])
            assets = {'v': dict(probe(source), path=source)}
            clips = [{'asset_id': 'v', 'start': .7, 'end': 1.25, 'speed': .5, 'blur': False},
                     {'asset_id': 'v', 'start': 1.99, 'end': 2, 'transition_in': 0}]
            movie = folder / 'trim.mp4'
            render_timeline({'clips': clips}, assets, movie)
            pixels = run(ffmpeg_args() + ['-i', movie, '-an', '-vf', 'scale=2:2',
                                          '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'])
            self.assertEqual(len(pixels), 34 * 12)
            self.assertGreater(pixels[0], 220)
            self.assertGreater(pixels[24 * 12 + 2], 220)
            self.assertGreater(pixels[-1], 220)

    def test_edits_dissolve_silent_video_and_multiple_offset_music(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            one, two, music = folder / '原声.mkv', folder / '第二段.mkv', folder / '音乐.wav'
            run(ffmpeg_args() + ['-f', 'lavfi', '-i', 'color=red:s=120x64:d=2:r=60',
                                 '-f', 'lavfi', '-i', 'sine=frequency=330:duration=2',
                                 '-c:v', 'ffv1', '-c:a', 'pcm_s16le', one])
            run(ffmpeg_args() + ['-f', 'lavfi', '-i', 'color=blue:s=64x120:d=2:r=25',
                                 '-c:v', 'ffv1', two])
            run(ffmpeg_args() + ['-f', 'lavfi', '-i', 'sine=frequency=770:duration=2', music])
            assets = {key: dict(probe(path), path=path) for key, path in
                      [('red', one), ('blue', two), ('bgm', music)]}
            clips = [{'asset_id': 'red', 'start': .25, 'end': .75, 'speed': .5},
                     {'asset_id': 'blue', 'end': 1.2},
                     {'asset_id': 'blue', 'start': 1.2, 'end': 1.6, 'transition_in': 0}]
            tracks = [{'asset_id': 'bgm', 'start': .5, 'end': .7, 'offset': 1.3, 'volume': .8},
                      {'asset_id': 'bgm', 'end': 1, 'offset': 1.95, 'volume': 1}]
            movie = folder / '测试成片.mp4'
            result = render_timeline({'clips': clips, 'music': tracks}, assets, movie)
            self.assertAlmostEqual(result['duration'], 2.2)
            meta = probe(movie)
            self.assertEqual(meta['video_codec'], 'h264')
            self.assertEqual((meta['width'], meta['height']), (120, 64))
            self.assertAlmostEqual(meta['duration'], 2.2, delta=.002)
            pixels = run(ffmpeg_args() + ['-i', movie, '-an', '-vf', 'crop=4:4:58:30,scale=2:2',
                                          '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'])
            self.assertEqual(len(pixels), 66 * 12)
            red = pixels[4 * 12:4 * 12 + 3]
            blended = pixels[24 * 12:24 * 12 + 3]
            blue = pixels[55 * 12:55 * 12 + 3]
            self.assertGreater(red[0], 210)
            self.assertGreater(min(blended[0], blended[2]), 75)
            self.assertGreater(blue[2], 210)
            audio = array('f', run(ffmpeg_args() + ['-i', movie, '-vn', '-ar', '8000',
                                                    '-ac', '1', '-f', 'f32le', '-']))

            def rms(start, end):
                section = audio[round(start * 8000):round(end * 8000)]
                return math.sqrt(sum(x * x for x in section) / len(section))

            self.assertGreater(rms(.15, .35), .03)
            self.assertLess(rms(1.07, 1.23), .002)
            self.assertGreater(rms(1.34, 1.46), .03)
            self.assertLess(rms(1.61, 1.85), .002)
            self.assertGreater(rms(2.02, 2.16), .03)

            # Force the dissolve or hard cut to cross an intermediate batch.
            for ordering in (clips, [clips[0], clips[2], clips[1]]):
                with patch('videocut.montage.VIDEO_INPUTS_PER_PASS', 2):
                    result = render_timeline({'clips': ordering, 'music': tracks}, assets, movie)
                frames = run(ffmpeg_args() + ['-i', movie, '-an', '-vf', 'scale=2:2',
                                               '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'])
                self.assertEqual(len(frames), round(result['duration'] * 30) * 12)

    def test_motion_blur_affects_movement_in_slow_preview(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            source = folder / 'stripes.mkv'
            picture = "nullsrc=s=80x48:r=60:d=1,geq=lum='if(lt(mod(X-3*N+6000,30),5),235,16)':cb=128:cr=128"
            run(ffmpeg_args() + ['-f', 'lavfi', '-i', picture, '-c:v', 'ffv1', source])
            assets = {'v': dict(probe(source), path=source)}
            pictures = []
            for options in [{'blur': False}, {'blur_strength': 'light'}, {'blur': True}]:
                movie = folder / 'trails.mp4'
                render_timeline({'clips': [{'asset_id': 'v', 'speed': .25, **options}]},
                                assets, movie, preview=True)
                pixels = run(ffmpeg_args() + ['-ss', '0.5', '-i', movie, '-an', '-frames:v', '1',
                                              '-pix_fmt', 'gray', '-f', 'rawvideo', '-'])
                pictures.append(pixels)
                self.assertAlmostEqual(probe(movie)['duration'], 4, delta=.001)
            off, light, normal = pictures
            light_delta = sum(abs(a - b) for a, b in zip(off, light)) / len(off)
            normal_delta = sum(abs(a - b) for a, b in zip(off, normal)) / len(off)
            self.assertGreater(light_delta, 2)
            self.assertGreater(normal_delta, light_delta * 1.5)
