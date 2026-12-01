"""Resolve a timeline against imported media and render its picture and sound."""
from __future__ import annotations

from dataclasses import dataclass, replace
import math
from pathlib import Path
import tempfile

from .media import Context, LoggedProcess, ffmpeg_args, probe


FPS = 30
SAMPLE_RATE = 48000
SAMPLES_PER_FRAME = SAMPLE_RATE // FPS
VIDEO_INPUTS_PER_PASS = 8
DEFAULT_PRESET = {
    'id': 'default-v2', 'name': '默认方案', 'transition': .4, 'fade_out': .8,
    'speed': 1.15, 'blur': True, 'blur_strength': 'light', 'video_volume': 1., 'music_volume': .35,
}


@dataclass(frozen=True)
class Clip:
    asset: dict
    start: float
    end: float
    speed: float
    blur: bool
    volume: float
    frames: int
    overlap: int
    blur_strength: str = 'normal'


@dataclass(frozen=True)
class Music:
    asset: dict
    start: float
    end: float
    offset: float
    volume: float


@dataclass(frozen=True)
class Timeline:
    clips: list[Clip]
    music: list[Music]
    frames: int
    fade_frames: int = 0


def _number(value, name, low=0, high=math.inf):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f'{name}需要填写数字。')
    if not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f'{name}超出可用范围。')
    return float(value)


def _source(item, assets, kind):
    if not isinstance(item, dict):
        raise ValueError(f'{kind}片段格式错误。')
    key = item.get('asset_id')
    if not isinstance(key, str) or key not in assets:
        raise ValueError(f'{kind}引用的素材不存在，请重新导入。')
    asset = assets[key]
    if kind == '视频' and not asset.get('width'):
        raise ValueError('视频轨道需要有画面的素材。')
    if kind == '音乐' and not asset.get('audio_tracks'):
        raise ValueError('音乐轨道需要有声音的素材。')
    duration = asset['duration']
    start = _number(item.get('start', 0), '入点', high=duration)
    end = _number(item.get('end', duration), '出点', high=duration)
    if end <= start:
        raise ValueError(f'{kind}片段的出点需要晚于入点。')
    return asset, start, end


def _frames(seconds):
    return math.floor(seconds * FPS + .5)


def validate_timeline(timeline, assets, *, allow_empty=False):
    if not isinstance(timeline, dict):
        raise ValueError('时间线格式错误。')
    rows = timeline.get('clips', [])
    music_rows = timeline.get('music', [])
    if not isinstance(rows, list) or not isinstance(music_rows, list):
        raise ValueError('视频和音乐轨道都需要使用片段列表。')
    if not rows and not allow_empty:
        raise ValueError('请先添加至少一个视频片段。')
    preset = timeline.get('preset')
    current = preset == DEFAULT_PRESET['id']
    # Older saved edits used the stronger three-frame blend. Omitted speeds
    # meant slow motion in the first preset, or normal playback before presets.
    clip_speed = DEFAULT_PRESET['speed'] if current else (.75 if preset == 'default' else 1)
    default_strength = DEFAULT_PRESET['blur_strength'] if current else 'normal'
    fade_out = _number(timeline.get('fade_out', DEFAULT_PRESET['fade_out'] if current else 0),
                       '片尾淡黑时长', high=2)
    transition = _number(timeline.get('transition', DEFAULT_PRESET['transition']), '转场时长', high=2)
    clips = []
    total = 0
    for item in rows:
        asset, start, end = _source(item, assets, '视频')
        speed = _number(item.get('speed', clip_speed), '播放速度', .25, 2)
        volume = _number(item.get('volume', DEFAULT_PRESET['video_volume']), '原声音量', high=2)
        blur = item.get('blur', DEFAULT_PRESET['blur'])
        if not isinstance(blur, bool):
            raise ValueError('动态模糊需要选择开启或关闭。')
        strength = item.get('blur_strength', default_strength)
        if strength not in ('light', 'normal'):
            raise ValueError('动态模糊强度需要选择轻微或标准。')
        frames = max(1, _frames((end - start) / speed))
        incoming = _number(item.get('transition_in', transition), '转场时长', high=2)
        overlap = min(_frames(incoming), clips[-1].frames // 2, frames // 2) if clips else 0
        clips.append(Clip(asset, start, end, speed, blur, volume, frames, overlap, strength))
        total += frames - overlap

    music = []
    for item in music_rows:
        asset, start, end = _source(item, assets, '音乐')
        offset = _number(item.get('offset', 0), '音乐在时间线上的位置')
        volume = _number(item.get('volume', DEFAULT_PRESET['music_volume']), '音乐音量', high=2)
        music.append(Music(asset, start, end, offset, volume))
    fade_frames = min(total, max(1, _frames(fade_out))) if fade_out else 0
    return Timeline(clips, music, total, fade_frames)


def _canvas(asset, preview):
    width = asset.get('display_width') or asset['width']
    height = asset.get('display_height') or asset['height']
    long_edge, short_edge = (854, 480) if preview else (1920, 1080)
    ratio = min(1, long_edge / max(width, height), short_edge / min(width, height))
    return max(2, int(width * ratio) // 2 * 2), max(2, int(height * ratio) // 2 * 2)


def _seconds(value):
    return f'{value:.9f}'


def _input(args, source, duration):
    args.extend(['-threads', '2', '-ss', _seconds(source.start)])
    if isinstance(source, Clip):
        # Keep pre-roll from the previous keyframe. A trim can fall entirely
        # inside the last displayed frame of a low or variable frame rate clip.
        # fps:start_time and aresample:first_pts discard negative timestamps.
        args.append('-noaccurate_seek')
    else:
        args.extend(['-t', _seconds(duration)])
    args.extend(['-i', source.asset['path']])


def _clip_filters(clip, index, width, height):
    # tpad holds the last frame through frame rounding and variable-rate gaps.
    # fps fixes the time base for both sides of each dissolve.
    source_length = _seconds(clip.end - clip.start)
    picture = [
        f'trim=end={source_length}',
        f'scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2:reset_sar=1',
        f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2',
        'setsar=1', 'format=yuv420p',
    ]
    if clip.blur:
        # Weight adjacent source frames before changing speed, keeping static areas sharp.
        if clip.blur_strength == 'light':
            picture.append("tmix=frames=2:weights='1 7'")
        else:
            picture.append("tmix=frames=3:weights='1 2 7'")
    picture += ['settb=AVTB', f'setpts=PTS/{clip.speed}', 'tpad=stop_mode=clone:stop=-1',
                f'fps={FPS}:start_time=0', f'trim=end_frame={clip.frames}', 'setpts=N']
    samples = clip.frames * SAMPLES_PER_FRAME
    if clip.asset.get('audio_tracks') and clip.volume:
        sound = (f'[{index}:a:0]aresample={SAMPLE_RATE}:async=1:first_pts=0,'
                 f'atrim=end={source_length},aformat=channel_layouts=stereo')
        # FFmpeg's atempo accepts rates starting at one half.
        if clip.speed < .5:
            sound += f',atempo=0.5,atempo={clip.speed * 2}'
        elif clip.speed != 1:
            sound += f',atempo={clip.speed}'
        sound += f',volume={clip.volume},apad'
    else:
        sound = f'anullsrc=r={SAMPLE_RATE}:cl=stereo'
    return [f'[{index}:V:0]' + ','.join(picture) + f'[v{index}]',
            f'{sound},atrim=end_sample={samples},asetpts=N/SR/TB[a{index}]']


def _build_graph(plan, width, height):
    args, filters = ffmpeg_args(), []
    video, audio, cursor = 'v0', 'a0', 0
    for i, clip in enumerate(plan.clips):
        _input(args, clip, clip.end - clip.start)
        filters.extend(_clip_filters(clip, i, width, height))
        if i:
            next_v, next_a = f'joinv{i}', f'joina{i}'
            if clip.overlap:
                dissolve = _seconds(clip.overlap / FPS)
                offset = _seconds((cursor - clip.overlap) / FPS)
                video_join = f'xfade=transition=fade:duration={dissolve}:offset={offset}'
                audio_join = f'acrossfade=ns={clip.overlap * SAMPLES_PER_FRAME}'
            else:
                # concat cannot infer a frame interval from a one-frame clip.
                video_join = f'concat=n=2:v=1:a=0,settb=1/{FPS},setpts=N'
                audio_join = 'concat=n=2:v=0:a=1'
            filters.append(f'[{video}][v{i}]{video_join}[{next_v}]')
            filters.append(f'[{audio}][a{i}]{audio_join}[{next_a}]')
            video, audio = next_v, next_a
        cursor += clip.frames - clip.overlap

    if plan.fade_frames:
        start = plan.frames - plan.fade_frames
        if plan.fade_frames == 1:
            fade = f"drawbox=color=black:t=fill:enable='eq(n,{start})'"
        else:
            # The last frame is at (frames - 1) / FPS. Include both endpoints.
            fade = f'fade=t=out:s={start}:n={plan.fade_frames - 1}'
        filters.append(f'[{video}]{fade}[ending]')
        video = 'ending'

    sound_inputs = [f'[{audio}]']
    for music in plan.music:
        available = plan.frames / FPS - music.offset
        if available <= 0 or not music.volume:
            continue
        index = len(plan.clips) + len(sound_inputs) - 1
        length = min(available, music.end - music.start)
        _input(args, music, length)
        delay = round(music.offset * SAMPLE_RATE)
        filters.append(f'[{index}:a:0]aresample={SAMPLE_RATE}:async=1:first_pts=0,'
                       f'aformat=channel_layouts=stereo,atrim=duration={_seconds(length)},'
                       f'volume={music.volume},adelay={delay}S:all=1[m{index}]')
        sound_inputs.append(f'[m{index}]')
    if len(sound_inputs) > 1:
        filters.append(''.join(sound_inputs) +
                       f'amix=inputs={len(sound_inputs)}:normalize=0:duration=first[mix]')
        audio = 'mix'
    return args, filters, video, audio


def _render_passes(plan, folder, width, height):
    # Decoder buffers for full-resolution sources can each occupy hundreds of
    # MB. Join bounded groups losslessly, carrying each group's incoming fade
    # into the next pass so a boundary between groups edits exactly like any other.
    passes = []
    clips = plan.clips
    while len(clips) > VIDEO_INPUTS_PER_PASS:
        grouped = []
        for start in range(0, len(clips), VIDEO_INPUTS_PER_PASS):
            batch = clips[start:start + VIDEO_INPUTS_PER_PASS]
            if len(batch) == 1:
                grouped.append(batch[0])
                continue
            incoming = batch[0].overlap
            batch[0] = replace(batch[0], overlap=0)
            frames = sum(c.frames - c.overlap for c in batch)
            path = folder / f'group-{len(passes)}.nut'
            passes.append((Timeline(batch, [], frames), path))
            duration = frames / FPS
            asset = {'path': path, 'width': width, 'height': height, 'audio_tracks': [{}]}
            grouped.append(Clip(asset, 0, duration, 1, False, 1, frames, incoming))
        clips = grouped
    passes.append((replace(plan, clips=clips), folder / 'render.mp4'))
    return passes


def _encode(args, ctx, duration, completed, total):
    with LoggedProcess(args, ctx) as child:
        progress = -1
        for line in child.process.stdout:
            key, _, value = line.strip().partition(b'=')
            if key == b'out_time_us' and value.isdigit():
                position = min(duration, float(value) / 1e6)
                percent = min(99, int(100 * (completed + position) / total))
                if percent > progress:
                    progress = percent
                    ctx.update('合成时间线', percent, f'{completed + position:.1f} / {total:.1f} 秒')
        child.process.wait()
        child.check_result()


def render_timeline(timeline, assets, output_path, ctx=None, *, preview=False):
    plan = validate_timeline(timeline, assets)
    ctx = ctx or Context()
    ctx.check()
    width, height = _canvas(plan.clips[0].asset, preview)
    duration = plan.frames / FPS
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='montage-', dir=output_path.parent) as folder:
        passes = _render_passes(plan, Path(folder), width, height)
        total = sum(part.frames for part, _ in passes) / FPS
        completed = 0.
        movie = Path(folder) / 'render.mp4'
        for part, destination in passes:
            args, filters, video, audio = _build_graph(part, width, height)
            graph = Path(folder) / 'timeline.ffgraph'
            graph.write_text(';\n'.join(filters), encoding='utf-8')
            args += ['-/filter_complex', graph, '-map', f'[{video}]', '-map', f'[{audio}]',
                     '-threads', '2', '-c:v', 'libx264', '-pix_fmt', 'yuv420p']
            if destination == movie:
                args += ['-preset', 'ultrafast' if preview else 'veryfast', '-crf', '25' if preview else '19',
                         '-c:a', 'aac', '-b:a', '192k', '-movflags', '+faststart']
                if part.fade_frames:
                    # Inter prediction can leave bright pixels from the preceding
                    # frame even when the filter supplied a completely black image.
                    args += ['-force_key_frames', f'expr:eq(n,{part.frames - 1})']
            else:
                args += ['-preset', 'veryfast', '-qp', '0', '-c:a', 'pcm_f32le']
            length = part.frames / FPS
            _encode(args + ['-progress', 'pipe:1', destination], ctx, length, completed, total)
            completed += length
        metadata = probe(movie, ctx)
        if metadata['width'] != width or metadata['height'] != height or not metadata['audio_tracks']:
            raise ValueError('素材选区没有输出完整的画面和声音，请调整入点和出点。')
        ctx.check()
        movie.replace(output_path)
    return {'duration': duration, 'width': width, 'height': height, 'fps': FPS}
