"""Prepare the time-aligned voice-reduced audio used by the timeline editor."""
from __future__ import annotations

import hashlib
import math
from pathlib import Path
import re
import tempfile

from .audio import cached_audio_valid, run_separator
from .audio_model import ENGINE_VERSION, MODEL_SHA256, SAMPLE_RATE, require_model
from .media import Context, ffmpeg_args, run


def _sample_range(start, end):
    for position in (start, end):
        if type(position) not in (float, int) or not math.isfinite(position) or position < 0:
            raise ValueError('音频选区的起止时间无效。')
    if end <= start or not math.isfinite(end * SAMPLE_RATE):
        raise ValueError('音频出点需要晚于入点。')
    first = round(start * SAMPLE_RATE)
    return first, max(first + 1, round(end * SAMPLE_RATE))


def voice_key(asset_id, start, end):
    if not isinstance(asset_id, str) or not re.fullmatch('[0-9a-f]{32}', asset_id):
        raise ValueError('去人声引用的素材编号无效。')
    first, stop = _sample_range(start, end)
    # Imported files are immutable and get a fresh id even on a repeat import.
    # The audio stream selection matches the timeline's 0:a:0.
    signature = f'timeline-v1:{asset_id}:a0:{first}:{stop}:{MODEL_SHA256}:{ENGINE_VERSION}'
    return hashlib.sha256(signature.encode()).hexdigest()


def cached_voice(asset_id, start, end, cache_dir):
    path = Path(cache_dir) / (voice_key(asset_id, start, end) + '.wav')
    first, stop = _sample_range(start, end)
    return path if cached_audio_valid(path, stop - first) else None


def prepare_voice(asset, start, end, cache_dir, ctx=None, *, low=0, high=100):
    """Process a source-time selection once, before timeline speed/volume changes."""
    ctx = ctx or Context()
    ctx.check()
    key = voice_key(asset['id'], start, end)
    first, stop = _sample_range(start, end)
    if end > asset['duration'] or not asset.get('audio_tracks'):
        raise ValueError('请选择素材中带声音的有效片段。')
    frames = stop - first
    if frames * 4 > 0xffffffff - 36:
        raise ValueError('单次去人声选区超过 WAV 文件大小限制，请分成较短的片段。')
    cache_dir = Path(cache_dir)
    cached = cache_dir / (key + '.wav')
    if cached_audio_valid(cached, frames):
        ctx.update('去人声', high, '复用已处理的片段')
        return cached
    require_model()
    cache_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='separating-', dir=cache_dir) as folder:
        source = Path(folder) / 'source.wav'
        reduced = Path(folder) / 'reduced.wav'
        ctx.update('去人声', low, '正在读取所选片段')
        filters = (f'aresample={SAMPLE_RATE}:async=1:first_pts=0,'
                   f'apad=whole_len={frames},atrim=end_sample={frames}')
        run(ffmpeg_args() + ['-ss', f'{first / SAMPLE_RATE:.9f}', '-t', f'{frames / SAMPLE_RATE:.9f}',
                             '-i', asset['path'],
                             '-map', '0:a:0', '-vn', '-af', filters, '-ac', '2',
                             '-ar', str(SAMPLE_RATE), '-c:a', 'pcm_s16le', source], ctx, timeout=None)
        if not cached_audio_valid(source, frames):
            raise RuntimeError('未能完整读取所选音频，请检查素材后重试。')
        run_separator(source, reduced, ctx, '去人声', low, low + (high - low) * .99)
        if not cached_audio_valid(reduced, frames):
            raise RuntimeError('去人声结果不完整，请重试。')
        ctx.check()
        try:
            reduced.replace(cached)
        except PermissionError:
            # Another instance may have published the same result and opened it
            # for playback on Windows. Both completed files have the same key.
            if not cached_audio_valid(cached, frames):
                raise
    ctx.update('去人声', high, '片段处理完成')
    return cached
