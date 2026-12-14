"""Resolve a timeline against imported media and render its picture and sound."""
from __future__ import annotations

from dataclasses import dataclass, replace
import math
from pathlib import Path
import tempfile

from .media import Context, LoggedProcess, ffmpeg_args, probe
from .voice_effect import cached_voice, voice_key


FPS = 30
SAMPLE_RATE = 48000
SAMPLES_PER_FRAME = SAMPLE_RATE // FPS
VIDEO_INPUTS_PER_PASS = 8
DEFAULT_PRESET = {
    'id': 'default-v2', 'name': '默认方案', 'transition': .4, 'fade_out': .8,
    'speed': 1.15, 'blur': True, 'blur_strength': 'light', 'video_volume': 1., 'music_volume': .35,
}


@dataclass(frozen=True)
class Mosaic:
    """A normalized rectangle on the visible picture, active for [first, stop)."""
    x: float
    y: float
    w: float
    h: float
    strength: int
    first: int
    stop: int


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
    mosaics: tuple[Mosaic, ...] = ()


@dataclass(frozen=True)
class Music:
    asset: dict
    start: float
    end: float
    offset: float
    volume: float
    speed: float
    envelope: list
    effect_file: Path | None = None
    effect_start: float = 0.


@dataclass(frozen=True)
class VideoRun:
    """Consecutive clips on one track, with no gaps between them."""
    position: int
    clips: list[Clip]

    @property
    def frames(self):
        return sum(clip.frames - clip.overlap for clip in self.clips)


@dataclass(frozen=True)
class Timeline:
    runs: list[VideoRun]
    music: list[Music]
    frames: int
    fade_frames: int = 0

    @property
    def clips(self):
        return [clip for run in self.runs for clip in run.clips]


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
    if kind == '音频' and not asset.get('audio_tracks'):
        raise ValueError('音频轨道需要有声音的素材。')
    duration = asset['duration']
    start = _number(item.get('start', 0), '入点', high=duration)
    end = _number(item.get('end', duration), '出点', high=duration)
    if end <= start:
        raise ValueError(f'{kind}片段的出点需要晚于入点。')
    return asset, start, end


def _frames(seconds):
    return math.floor(seconds * FPS + .5)


def _integer(value, name, low, high=math.inf):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f'{name}需要填写范围内的整数。')
    return value


def _mosaics(item, duration, start, speed, frames):
    regions = item.get('mosaics', [])
    if not isinstance(regions, list):
        raise ValueError('马赛克区域需要使用列表。')

    def frame(time):
        # Find the first output frame at or beyond this source time. Ignore
        # tiny rounding errors for cuts that lie exactly on frame boundaries.
        return max(0, min(frames, math.ceil((time - start) * FPS / speed - 1e-8)))

    active = []
    for region in regions:
        if not isinstance(region, dict):
            raise ValueError('马赛克区域格式错误。')
        x, y, w, h = (_number(region.get(key), '马赛克位置和大小', high=1) for key in ('x', 'y', 'w', 'h'))
        if w <= 0 or h <= 0 or x >= 1 or y >= 1 or x + w > 1 + 1e-9 or y + h > 1 + 1e-9:
            raise ValueError('马赛克区域需要位于画面内且宽高大于零。')
        strength = _integer(region.get('strength', 50), '马赛克强度', 1, 100)
        enabled = region.get('enabled', True)
        if not isinstance(enabled, bool):
            raise ValueError('马赛克需要选择开启或关闭。')
        first, stop = 0, frames
        if 'start' in region or 'end' in region:
            begin = _number(region.get('start'), '马赛克开始时间', high=duration)
            end = _number(region.get('end'), '马赛克结束时间', high=duration)
            if end <= begin:
                raise ValueError('马赛克结束时间需要晚于开始时间。')
            first, stop = frame(begin), frame(end)
        if enabled and first < stop:
            active.append(Mosaic(x, y, w, h, strength, first, stop))
    # A weak mask must never expose detail inside a stronger one.
    return tuple(sorted(active, key=lambda region: region.strength))


def _envelope(item, duration):
    points = item.get('envelope', [])
    if not isinstance(points, list):
        raise ValueError('音量曲线格式错误。')
    envelope = []
    for point in points:
        if not isinstance(point, list) or len(point) != 2:
            raise ValueError('音量曲线需要由时间和音量组成。')
        time = _number(point[0], '音量曲线时间', high=duration)
        gain = _number(point[1], '音量曲线增益', high=1)
        if envelope and time <= envelope[-1][0]:
            raise ValueError('音量曲线的时间点需要依次递增。')
        envelope.append((time, gain))
    return envelope


def voice_range(item, asset):
    """Return the original source interval covered by an enabled effect."""
    effect = item.get('voice_effect')
    if effect is None:
        return None
    if not isinstance(effect, dict):
        raise ValueError('去人声设置无效，请重新处理。')
    duration = asset['duration']
    start = _number(effect.get('start'), '去人声入点', high=duration)
    end = _number(effect.get('end'), '去人声出点', high=duration)
    if (end <= start or start > item.get('start', 0) or end < item.get('end', duration)
            or effect.get('key') != voice_key(item['asset_id'], start, end)):
        raise ValueError('去人声结果与当前片段不匹配，请重新处理。')
    return start, end


def validate_timeline(timeline, assets, *, allow_empty=False, voice_directory=None):
    if not isinstance(timeline, dict):
        raise ValueError('时间线格式错误。')
    rows = timeline.get('clips', [])
    music_rows = timeline.get('music', [])
    if not isinstance(rows, list) or not isinstance(music_rows, list):
        raise ValueError('视频和音乐轨道都需要使用片段列表。')
    multitrack = 'video_tracks' in timeline or 'audio_tracks' in timeline
    video_count = _integer(timeline.get('video_tracks', 1), '视频轨道数', 1)
    audio_count = _integer(timeline.get('audio_tracks', 1), '音频轨道数', 1)
    if not allow_empty and not rows and not (multitrack and music_rows):
        raise ValueError('请先添加片段。' if multitrack else '请先添加至少一个视频片段。')
    preset = timeline.get('preset')
    current = preset == DEFAULT_PRESET['id']
    # Older saved edits used the stronger three-frame blend. Omitted speeds
    # meant slow motion in the first preset, or normal playback before presets.
    clip_speed = DEFAULT_PRESET['speed'] if current else (.75 if preset == 'default' else 1)
    default_strength = DEFAULT_PRESET['blur_strength'] if current else 'normal'
    fade_out = _number(timeline.get('fade_out', DEFAULT_PRESET['fade_out'] if current else 0),
                       '片尾淡黑时长', high=2)
    transition = _number(timeline.get('transition', DEFAULT_PRESET['transition']), '转场时长', high=2)
    tracks = {}
    ends = {}
    for item in rows:
        asset, start, end = _source(item, assets, '视频')
        track = _integer(item.get('track', 0), '视频轨号', 0, video_count - 1)
        speed = _number(item.get('speed', clip_speed), '播放速度', .25, 2)
        volume = _number(item.get('volume', DEFAULT_PRESET['video_volume']), '原声音量', high=2)
        detached = item.get('audio_detached', False)
        if not isinstance(detached, bool):
            raise ValueError('原声分离状态无效。')
        blur = item.get('blur', DEFAULT_PRESET['blur'])
        if not isinstance(blur, bool):
            raise ValueError('动态模糊需要选择开启或关闭。')
        strength = item.get('blur_strength', default_strength)
        if strength not in ('light', 'normal'):
            raise ValueError('动态模糊强度需要选择轻微或标准。')
        frames = max(1, _frames((end - start) / speed))
        incoming = _number(item.get('transition_in', transition), '转场时长', high=2)
        runs = tracks.setdefault(track, [])
        cursor = ends.get(track, 0)
        if 'offset' in item:
            position = max(cursor, _frames(_number(item['offset'], '视频在时间线上的位置')))
            overlap = 0
        else:
            overlap = min(_frames(incoming), runs[-1].clips[-1].frames // 2, frames // 2) if runs else 0
            position = cursor - overlap
        if not runs or position > cursor:
            runs.append(VideoRun(position, []))
        mosaics = _mosaics(item, asset['duration'], start, speed, frames)
        runs[-1].clips.append(Clip(asset, start, end, speed, blur, 0 if detached else volume,
                                   frames, overlap, strength, mosaics))
        ends[track] = position + frames

    total = max(ends.values(), default=0)
    video_end = total / FPS
    music = []
    for item in music_rows:
        asset, start, end = _source(item, assets, '音频')
        interval = voice_range(item, asset)
        effect_file, effect_start = None, 0.
        if interval and voice_directory is not None:
            effect_start, effect_end = interval
            effect_file = cached_voice(item['asset_id'], effect_start, effect_end, voice_directory)
            if effect_file is None:
                raise ValueError('去人声文件缺失或损坏，请重新处理该片段。')
        _integer(item.get('track', 0), '音频轨号', 0, audio_count - 1)
        offset = _number(item.get('offset', 0), '音频在时间线上的位置')
        volume = _number(item.get('volume', DEFAULT_PRESET['music_volume']), '音频音量', high=2)
        speed = _number(item.get('speed', 1), '播放速度', .25, 2)
        envelope = _envelope(item, asset['duration'])
        follow_video = item.get('follow_video_end', False)
        if not isinstance(follow_video, bool):
            raise ValueError('音频是否跟随视频结尾需要选择开启或关闭。')
        if follow_video:
            # Migrated BGM keeps its original trim in the draft. Resolve its
            # audible part against today's last picture, including speed/offset.
            if offset >= video_end:
                continue
            end = min(end, start + (video_end - offset) * speed)
        elif multitrack:
            total = max(total, _frames(offset) + 1, _frames(offset + (end - start) / speed))
        music.append(Music(asset, start, end, offset, volume, speed, envelope, effect_file, effect_start))
    if not total and not allow_empty:
        raise ValueError('请添加视频，或在音频属性中取消勾选“随视频结尾停止”。')
    fade_frames = min(total, max(1, _frames(fade_out))) if fade_out else 0
    return Timeline([run for track in sorted(tracks) for run in tracks[track]], music, total, fade_frames)


def _canvas(asset, preview):
    width = asset.get('display_width') or asset['width']
    height = asset.get('display_height') or asset['height']
    long_edge, short_edge = (854, 480) if preview else (1920, 1080)
    ratio = min(1, long_edge / max(width, height), short_edge / min(width, height))
    return max(2, int(width * ratio) // 2 * 2), max(2, int(height * ratio) // 2 * 2)


def _seconds(value):
    return f'{value:.9f}'


def _input(args, source, duration):
    start = source.start
    path = source.asset['path']
    if isinstance(source, Music) and source.effect_file is not None:
        start -= source.effect_start
        path = source.effect_file
    args.extend(['-threads', '2', '-ss', _seconds(start)])
    if isinstance(source, Clip):
        # Keep pre-roll from the previous keyframe. A trim can fall entirely
        # inside the last displayed frame of a low or variable frame rate clip.
        # fps:start_time and aresample:first_pts discard negative timestamps.
        args.append('-noaccurate_seek')
    else:
        args.extend(['-t', _seconds(duration)])
    args.extend(['-i', path])


def _tempo(speed):
    if speed < .5:
        return f',atempo=0.5,atempo={speed * 2}'
    return f',atempo={speed}' if speed != 1 else ''


def _gain_filter(music):
    if not music.envelope:
        return ''
    # Express the source-time envelope in this trim's playback time. Cropping
    # or splitting an audio clip can leave its fade points outside the trim.
    points = [((time - music.start) / music.speed, gain) for time, gain in music.envelope]
    expression = str(points[0][1])
    for (begin, first), (end, last) in zip(points, points[1:]):
        if last != first:
            # A sum of clamped ramps holds the first/last gain outside their range.
            expression += f'+({last-first})*clip((t-({begin}))/{end-begin},0,1)'
    return f",aeval=exprs='val(ch)*({expression})':channel_layout=stereo"


def _mosaic_span(origin, extent, size):
    # Round outwards to cover whole 4:2:0 chroma samples at both edges.
    # Tolerate floating-point noise when coordinates land on an even pixel.
    start = min(size - 2, 2 * math.floor(origin * size / 2 + 1e-9))
    stop = min(size, 2 * math.ceil((origin + extent) * size / 2 - 1e-9))
    return start, max(2, stop - start)


def _mosaic_filters(clip, index, width, height, source, timing):
    # Match the nearest even size of force_divisible_by=2. Use the display
    # aspect ratio after rotation and SAR correction, before adding black bars.
    sw = clip.asset.get('display_width') or clip.asset['width']
    sh = clip.asset.get('display_height') or clip.asset['height']
    ratio = min(width / sw, height / sh)
    iw, ih = (max(2, 2 * math.floor(size * ratio / 2 + .5)) for size in (sw, sh))
    base = f'base{index}_'
    tags = [f'mask{index}_{i}' for i in range(len(clip.mosaics))]
    outputs = ''.join(f'[{tag}]' for tag in tags)
    filters = [f'{source},scale={iw}:{ih},setsar=1,format=yuv420p,split={len(tags)+1}[{base}]{outputs}',
               f'[{base}]{timing}[{base}0]']
    # Downsample before tmix so no clear frame bleeds into a timed patch.
    # Gate the overlays by output frame to cover holds in low/VFR footage.
    for i, (tag, region) in enumerate(zip(tags, clip.mosaics)):
        x, w = _mosaic_span(region.x, region.w, iw)
        y, h = _mosaic_span(region.y, region.h, ih)
        block = max(2, math.floor(min(iw, ih) * (.005 + region.strength * .0005) + .5))
        cols, rows = (max(1, math.floor(size / block + .5)) for size in (w, h))
        filters.append(f'[{tag}]crop={w}:{h}:{x}:{y},scale={cols}:{rows}:flags=area,format=yuv444p,'
                       f'{timing},scale={w}:{h}:flags=neighbor,setsar=1[{tag}out]')
        filters.append(f'[{base}{i}][{tag}out]overlay={x}:{y}:shortest=1:'
                       f"enable='between(n,{region.first},{region.stop-1})'[{base}{i+1}]")
    filters.append(f'[{base}{len(tags)}]pad={width}:{height}:(ow-iw)/2:(oh-ih)/2[v{index}]')
    return filters


def _clip_filters(clip, index, width, height):
    # tpad holds the last frame through frame rounding and variable-rate gaps.
    # fps fixes the time base for both sides of each dissolve.
    source_length = _seconds(clip.end - clip.start)
    source = f'[{index}:V:0]trim=end={source_length}'
    picture = []
    if clip.blur:
        # Weight adjacent source frames before changing speed, keeping static areas sharp.
        if clip.blur_strength == 'light':
            picture.append("tmix=frames=2:weights='1 7'")
        else:
            picture.append("tmix=frames=3:weights='1 2 7'")
    picture += ['settb=AVTB', f'setpts=PTS/{clip.speed}', 'tpad=stop_mode=clone:stop=-1',
                f'fps={FPS}:start_time=0', f'trim=end_frame={clip.frames}', 'setpts=N']
    timing = ','.join(picture)
    if clip.mosaics:
        filters = _mosaic_filters(clip, index, width, height, source, timing)
    else:
        filters = [f'{source},scale={width}:{height}:force_original_aspect_ratio=decrease:'
                   f'force_divisible_by=2:reset_sar=1,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,'
                   f'setsar=1,format=yuv420p,{timing}[v{index}]']
    samples = clip.frames * SAMPLES_PER_FRAME
    if clip.asset.get('audio_tracks') and clip.volume:
        sound = (f'[{index}:a:0]aresample={SAMPLE_RATE}:async=1:first_pts=0,'
                 f'atrim=end={source_length},aformat=channel_layouts=stereo')
        sound += _tempo(clip.speed) + f',volume={clip.volume},apad'
    else:
        sound = f'anullsrc=r={SAMPLE_RATE}:cl=stereo'
    filters.append(f'{sound},atrim=end_sample={samples},asetpts=N/SR/TB[a{index}]')
    return filters


def _join_run(run, first, args, filters, width, height):
    video, audio, cursor = f'v{first}', f'a{first}', 0
    for i, clip in enumerate(run.clips, first):
        _input(args, clip, clip.end - clip.start)
        filters.extend(_clip_filters(clip, i, width, height))
        if i != first:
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
    return video, audio


def _build_graph(plan, width, height):
    args, filters = ffmpeg_args(), []
    contiguous = (len(plan.runs) == 1 and plan.runs[0].position == 0
                  and plan.runs[0].frames == plan.frames)
    video = 'canvas'
    sound_inputs = []
    if not contiguous:
        filters.extend([f'color=c=black:s={width}x{height}:r={FPS},trim=end_frame={plan.frames}[canvas]',
                        f'anullsrc=r={SAMPLE_RATE}:cl=stereo,atrim=end_sample={plan.frames*SAMPLES_PER_FRAME}[silence]'])
        sound_inputs.append('[silence]')
    index = 0
    for run in plan.runs:
        picture, sound = _join_run(run, index, args, filters, width, height)
        if contiguous:
            video = picture
        else:
            start = run.position
            filters.append(f'[{picture}]settb=1/{FPS},setpts=N+{start}[placed{index}]')
            filters.append(f"[{video}][placed{index}]overlay=eof_action=pass:repeatlast=0:"
                           f"enable='between(n,{start},{start+run.frames-1})'[layer{index}]")
            video = f'layer{index}'
            if start:
                filters.append(f'[{sound}]adelay={start*SAMPLES_PER_FRAME}S:all=1[placedAudio{index}]')
                sound = f'placedAudio{index}'
        sound_inputs.append(f'[{sound}]')
        index += len(run.clips)

    if plan.fade_frames:
        start = plan.frames - plan.fade_frames
        if plan.fade_frames == 1:
            fade = f"drawbox=color=black:t=fill:enable='eq(n,{start})'"
        else:
            # The last frame is at (frames - 1) / FPS. Include both endpoints.
            fade = f'fade=t=out:s={start}:n={plan.fade_frames - 1}'
        filters.append(f'[{video}]{fade}[ending]')
        video = 'ending'

    for music in plan.music:
        available = plan.frames / FPS - music.offset
        if available <= 0 or not music.volume:
            continue
        length = min(available, (music.end - music.start) / music.speed)
        _input(args, music, min(music.end - music.start, length * music.speed))
        delay = round(music.offset * SAMPLE_RATE)
        filters.append(f'[{index}:a:0]aresample={SAMPLE_RATE}:async=1:first_pts=0,'
                       f'aformat=channel_layouts=stereo{_tempo(music.speed)}{_gain_filter(music)},'
                       f'atrim=duration={_seconds(length)},'
                       f'volume={music.volume},adelay={delay}S:all=1[m{index}]')
        sound_inputs.append(f'[m{index}]')
        index += 1
    audio = sound_inputs[0][1:-1]
    if len(sound_inputs) > 1:
        filters.append(''.join(sound_inputs) +
                       f'amix=inputs={len(sound_inputs)}:normalize=0:duration=first[mix]')
        audio = 'mix'
    return args, filters, video, audio


def _render_passes(plan, folder, width, height):
    passes = []

    def intermediate(runs, frames, overlap=0):
        path = folder / f'group-{len(passes)}.nut'
        passes.append((Timeline(runs, [], frames), path))
        asset = {'path': path, 'width': width, 'height': height, 'audio_tracks': [{}]}
        return Clip(asset, 0, frames / FPS, 1, False, 1, frames, overlap)

    def join_batch(clips):
        if len(clips) == 1:
            return clips[0]
        # The incoming dissolve belongs to the join in the *next* pass.
        overlap = clips[0].overlap
        run = VideoRun(0, [replace(clips[0], overlap=0), *clips[1:]])
        return intermediate([run], run.frames, overlap)

    # Bound the number of simultaneous full-size video decoders. First reduce
    # long continuous runs losslessly without changing their dissolve boundaries.
    limit = VIDEO_INPUTS_PER_PASS
    runs = []
    for run in plan.runs:
        clips = run.clips
        while len(clips) > limit:
            clips = [join_batch(clips[i:i+limit]) for i in range(0, len(clips), limit)]
        runs.append(VideoRun(run.position, clips))
    if sum(len(run.clips) for run in runs) > limit:
        runs = [VideoRun(run.position, [join_batch(run.clips)]) for run in runs]
    # Only bake the bottom layers onto black. Gaps in all later layers must
    # continue revealing the composite underneath until the final overlay.
    while len(runs) > limit:
        batch = runs[:limit]
        frames = max(run.position + run.frames for run in batch)
        runs = [VideoRun(0, [intermediate(batch, frames)]), *runs[limit:]]
    passes.append((replace(plan, runs=runs), folder / 'render.mp4'))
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


def render_timeline(timeline, assets, output_path, ctx=None, *, preview=False, voice_directory=None):
    if voice_directory is None:
        from .paths import DATA_ROOT
        voice_directory = DATA_ROOT / 'data' / 'montage' / 'voice'
    plan = validate_timeline(timeline, assets, voice_directory=voice_directory)
    ctx = ctx or Context()
    ctx.check()
    width, height = (_canvas(plan.runs[0].clips[0].asset, preview) if plan.runs else
                     ((854, 480) if preview else (1280, 720)))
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
