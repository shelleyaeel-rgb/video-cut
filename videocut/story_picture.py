"""Picture treatment for a single continuous, speed-ramped firefight."""
from __future__ import annotations

import math


def _push(clip, frames):
    if clip['phase'] == 'hold':
        return f'1+0.035*pow(sin(PI*on/{max(1, frames-1)}),2)'
    if clip['phase'] != 'action':
        return None
    hits = sorted({round((e['time'] - clip['start']) * 30 / clip['playback_rate'])
                   for e in clip['events']
                   if clip['start'] <= e['time'] < clip['start'] + clip['source_duration']})
    if not hits:
        return None
    # A quick push into the first reward, with a second accent only for a
    # separated finish. The camera returns to its original framing in between.
    peaks = [f'0.060*exp(-pow((on-{hits[0]})/5,2))']
    if hits[-1] - hits[0] >= 30:
        peaks.append(f'0.075*exp(-pow((on-{hits[-1]})/6,2))')
    return '1+' + '+'.join(peaks)


def story_filters(clip, width, height, *, color_filter='original', final=False, accent_hits=True):
    """Output exactly the planned 30 fps frames after seeking to clip['start']."""
    frames = max(1, round(clip['duration'] * 30))
    filters = [
        'setpts=PTS-STARTPTS',
        f"trim=duration={clip['source_duration']:.9f}",
        'settb=AVTB',
        f"setpts=PTS/{clip['playback_rate']:.12f}",
        'fps=fps=30:start_time=0:eof_action=pass',
        'tpad=stop=-1:stop_mode=clone',
        f'trim=end_frame={frames}',
        f'scale={width}:{height}',
        'setsar=1',
    ]
    contrast = 1.12 if color_filter == 'contrast' else 1.04
    if clip['phase'] == 'aftermath':
        filters.append(f"eq=saturation='1.04-0.79*min(1,t/0.55)':contrast={contrast}:eval=frame")
    else:
        filters.append(f'eq=contrast={contrast}:saturation=1.06:gamma_r=1.025:gamma_b=0.98')

    zoom = _push(clip, frames) if accent_hits else None
    if zoom:
        # Fixed-size output; re-evaluate the centre against EACH frame's
        # zoom. Scaling a frame then cropping at a cached origin moves the HUD.
        filters.append('format=yuv444p')
        filters.append(f"zoompan=z='{zoom}':x='(iw-iw/zoom)/2':y='(ih-ih/zoom)/2':"
                       f'd=1:s={width}x{height}:fps=30')

    # Put the bloom before the lens shading so its centre is brighter. Fade
    # the result back to black only once on the last slice of the whole edit.
    if clip['phase'] == 'aftermath' or final:
        filters.append('format=rgb24')
    if final and frames >= 5:
        outro = min(15, frames - 1)
        rise = max(1, math.ceil(outro * .32))
        peak = frames - 1 - outro + rise
        filters.append(f'fade=t=out:s={peak-rise}:n={rise}:color=white')
    if clip['phase'] == 'aftermath':
        filters.append('vignette=angle=PI/5:dither=0')
    if final and frames >= 5:
        filters.append(f'fade=t=out:s={peak}:n={frames-1-peak}:color=black')
    filters.extend(['setsar=1', 'format=yuv420p'])
    return filters
