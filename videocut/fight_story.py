"""Plan a continuous engagement and map its variable-speed shots onto the output clock."""
from __future__ import annotations

import math

from .edit import plan_collection


FPS = 30


def source_to_output(clip, pts):
    """Map an absolute source timestamp to the absolute time in the exported movie."""
    return clip['output_start'] + (pts - clip['start']) / clip.get('playback_rate', 1.)


def _fight_window(events, budget):
    # Two labels in the same output frame represent one shooting moment for ranking.
    frames = {}
    for event in events:
        frame = math.floor(event['time'] * FPS)
        confirmed = event.get('source') == 'manual' or event.get('state', 'confirmed') == 'confirmed'
        frames[frame] = max(frames.get(frame, (False, 0.)), (confirmed, event['confidence']))
    points = sorted(frames)
    span = min(round(7.5 * FPS), max(0, math.floor(budget * .66) - 1))
    best = None
    left = verified = 0
    confidence = 0.
    for right, frame in enumerate(points):
        if right and frame - points[right - 1] > 4 * FPS:
            left, verified, confidence = right, 0, 0.
        verified += frames[frame][0]
        confidence += frames[frame][1]
        while frame - points[left] > span:
            verified -= frames[points[left]][0]
            confidence -= frames[points[left]][1]
            left += 1
        first = points[left]
        rank = (verified, right - left + 1, first - frame, round(confidence, 4))
        if best is None or rank > best:
            best, bounds = rank, (first, frame)
    return bounds


def _context_frames(source_counts, rates, budget):
    """Shorten surrounding footage proportionally while preserving the phase speeds."""
    desired = [round(n / rate) for n, rate in zip(source_counts, rates)]
    if sum(desired) <= budget:
        return source_counts, desired
    scaled = [n * budget / sum(desired) for n in desired]
    output = [math.floor(n) for n in scaled]
    by_remainder = sorted(range(len(output)), key=lambda i: scaled[i] - output[i], reverse=True)
    for i in by_remainder[:budget - sum(output)]:
        output[i] += 1
    source = [min(n, max(1, round(length * rate))) if length else 0
              for n, length, rate in zip(source_counts, output, rates)]
    return source, output


def _story_inputs(events, source_duration, target, pre, post):
    try:
        source_duration, target, pre, post = map(float, (source_duration, target, pre, post))
    except (ValueError, TypeError, OverflowError):
        return None
    if not all(math.isfinite(v) for v in (source_duration, target, pre, post)):
        return None
    if source_duration <= 0 or target <= 0 or min(pre, post) < 0:
        return None
    budget = math.floor(min(target, 37.) * FPS + 1e-9)
    # Reuse the collection planner's source bounds, normalization and event-ID deduplication.
    ranges = plan_collection(events, source_duration, pre=0, post=0, fps=FPS)
    events = [event for clip in ranges for event in clip['events']]
    if not events or budget < 1:
        return None
    return events, source_duration, budget, pre, post


def plan_fight_story(events, source_duration, target, *, pre=5., post=2., beats=()):
    """Pick one tight engagement; keep the aiming, firing and recovery in source order.

    All duration accounting is on the 30 fps output clock. Source boundaries are
    also on that grid except for a possible partial frame at the end of the file.
    The preset caps its running time at 37 seconds. Shorter material can end early.
    """
    inputs = _story_inputs(events, source_duration, target, pre, post)
    if inputs is None:
        return []
    events, source_duration, budget, pre, post = inputs
    first, last = _fight_window(events, budget)
    source_frames = max(last + 1, math.ceil(source_duration * FPS - 1e-9))
    lead = min(round(min(pre, 1.1) * FPS), int(budget * .08))
    tail = max(1, min(round(min(post, .8) * FPS), int(budget * .06)))
    action_start = max(0, first - lead)
    action_end = min(source_frames, last + tail)
    action_output = action_end - action_start

    hold = min(round(min(3., .6 * pre) * FPS), action_start)
    setup = min(round(min(3.2, .64 * pre) * FPS), action_start - hold)
    aftermath = min(round(min(6., 3 * post) * FPS), source_frames - action_end)
    (setup, hold, aftermath), lengths = _context_frames(
        [setup, hold, aftermath], [.72, .375, .45], budget - action_output)
    phases = [
        ('setup', setup, lengths[0]), ('hold', hold, lengths[1]),
        ('action', action_end - action_start, action_output), ('aftermath', aftermath, lengths[2]),
    ]
    # Move the first impact onto a nearby music transient by gently stretching
    # the hold and borrowing the same number of frames from the end (or vice versa).
    # The original footage, action speed and total duration remain continuous.
    first_pts = next(e['time'] for e in events if math.floor(e['time'] * FPS) == first)
    action_source_duration = min(source_duration, action_end / FPS) - action_start / FPS
    anchor = lengths[0] + lengths[1] + (first_pts - action_start / FPS) * action_output / action_source_duration
    nearby = []
    for beat in beats:
        try:
            beat = float(beat)
        except (ValueError, TypeError, OverflowError):
            continue
        if math.isfinite(beat) and beat >= 0 and abs(beat * FPS - anchor) <= .35 * FPS:
            nearby.append(beat * FPS - anchor)
    shift = round(min(nearby, key=abs)) if nearby else 0
    if abs(shift) > min(lengths[1], lengths[2]) * .2:
        shift = 0
    phases[1] = ('hold', hold, lengths[1] + shift)
    phases[-1] = ('aftermath', aftermath, lengths[2] - shift)

    clips = []
    source_cursor, output_cursor = action_start - hold - setup, 0
    for phase, source_count, output_count in phases:
        if not source_count or not output_count:
            continue
        start = source_cursor / FPS
        end = min(source_duration, (source_cursor + source_count) / FPS)
        duration = output_count / FPS
        clips.append({'phase': phase, 'start': start, 'end': end, 'source_duration': end - start,
                      'duration': duration, 'output_start': output_cursor / FPS,
                      'playback_rate': (end - start) / duration,
                      'beat_shift': shift / FPS if phase == 'action' else 0.,
                      'events': [e for e in events if start <= e['time'] < end]})
        source_cursor += source_count
        output_cursor += output_count
    clips[-1]['story_final'] = True
    return clips


def plan_fast_finish(events, source_duration, target, *, pre=5., post=2., beats=()):
    """Play through a single fight at 1.15x, slowing only its short closing moment.

    Music plays on a separate clock. The optional beats argument is intentionally
    ignored so changing the soundtrack cannot move shots or their speed boundary.
    """
    inputs = _story_inputs(events, source_duration, target, pre, post)
    if inputs is None:
        return []
    events, source_duration, budget, pre, post = inputs
    first_frame, last_frame = _fight_window(events, budget)
    first = next(e['time'] for e in events if math.floor(e['time'] * FPS) == first_frame)
    last = max(e['time'] for e in events if math.floor(e['time'] * FPS) == last_frame)
    # A later marked shot belongs to another window and must never get slowed
    # merely because it would fit inside this engagement's outro.
    limit = next((e['time'] for e in events if e['time'] > last), source_duration)
    fast_step = 1.15 / FPS
    finish = min(limit, last + min(.2, post) + 1 / FPS)
    # In footage beginning with an immediate hit, align the cut to the first
    # output clock so that a fractional first source frame doesn't alter speed.
    if first < fast_step:
        finish = min(limit, max(1, math.ceil(finish / fast_step - 1e-9)) * fast_step)

    required = max(1, math.ceil((finish - first) / fast_step - 1e-9))
    if required > budget:
        finish = min(finish, first + budget * fast_step)
        required = budget
    desired_start = max(0., first - min(7., 1.4 * pre))
    fast_frames = min(budget, max(required, math.floor((finish - desired_start) / fast_step + 1e-9)))
    # At 0.5x each extra output frame consumes half a source frame.
    # Keep recovery to at most a fifth of the final movie and 2.8 seconds.
    tail_frames = min(round(2.8 * FPS), fast_frames // 4,
                      math.floor(min(post, limit - finish) * 2 * FPS + 1e-9),
                      budget - required, budget // 5)
    fast_frames = min(fast_frames, budget - tail_frames)
    begin = min(first, max(0., finish - fast_frames * fast_step))
    actual_step = (finish - begin) / fast_frames
    # Keep the first shot and a little of its lead in the action phase. Splitting
    # here changes neither playback speed nor the source/audio timeline.
    approach = max(0, math.floor((first - min(pre, .8) - begin) / actual_step))
    split = min(first, begin + approach * actual_step)
    phases = [('approach', begin, split, approach),
              ('action', split, finish, fast_frames - approach),
              ('aftermath', finish, min(limit, finish + tail_frames * .5 / FPS), tail_frames)]
    clips, cursor = [], 0
    for phase, start, end, frames in phases:
        if frames == 0:
            continue
        duration = frames / FPS
        clips.append({'phase': phase, 'start': start, 'end': end, 'source_duration': end-start,
                      'duration': duration, 'output_start': cursor / FPS, 'playback_rate': (end-start)/duration,
                      'beat_shift': 0., 'events': [e for e in events if start <= e['time'] < end]})
        cursor += frames
    clips[-1]['story_final'] = True
    return clips
