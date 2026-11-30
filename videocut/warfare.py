"""Read personal XP rewards from the lower-centre Warfare score stack."""
from __future__ import annotations

import math
import re
import unicodedata
import uuid

import cv2
import numpy as np

from .autodetect import _engine
from .media import Context


PROFILE = 'delta_warfare_xp_v1'
_REWARD = re.compile(r'(击败|击中头部击败|爆头击败|远距离击败(\d{1,3})[m米]|温压弹击杀)\+(\d{1,4})经验')
_STREAK = re.compile(r'([二三四五六七八九十两]|\d{1,2})连击败\+\d{1,3}经验')


def warfare_roi(width, height):
    """Cover the icons, animated score and three reward rows, including pillarboxed games."""
    return (max(0, math.floor(width / 2 - .21 * height)), math.floor(.685 * height),
            min(width, math.ceil(width / 2 + .21 * height)), math.ceil(.86 * height))


def _icon_bottom(image, scale):
    # The round upper part and smaller lower jaw are separate bright components.
    # Their alignment distinguishes this HUD from text, crosshairs and bright scenery.
    band = image[:round(64 * scale)]
    b, g, r = cv2.split(band)
    bright = (np.minimum(np.minimum(b, g), r) >= 192) | ((r >= 218) & (g >= 153) & (b < 117))
    stats = cv2.connectedComponentsWithStats(bright.astype(np.uint8), 8)[2][1:]
    widths, heights = stats[:, 2:4].T / scale
    candidates = ((widths >= 16) & (widths <= 27) & (heights >= 12) & (heights <= 20)) | (
                  (widths >= 10) & (widths <= 21) & (heights >= 7) & (heights <= 14))
    tops, jaws = [], []
    for x, y, w, h, area in stats[candidates]:
        x, y, w, h = (float(v) / scale for v in (x, y, w, h))
        density = area / (w * h * scale * scale)
        if 16 <= w <= 27 and 12 <= h <= 20 and .48 <= density <= .84:
            tops.append((x + w / 2, y + h))
        elif 10 <= w <= 21 and 7 <= h <= 14 and .28 <= density <= .72:
            jaws.append((x + w / 2, y, y + h))
    for x, y in tops:
        for jx, jy, bottom in jaws:
            if abs(jx - x) <= 3.5 and -2 <= jy - y <= 3:
                return round(bottom * scale)
    return None


def reward_box(box, factor, origin, icon_bottom, scale, width):
    """Map an OCR quadrilateral back to a centred row below the score."""
    points = np.asarray(box, dtype=float) / factor
    if points.shape != (4, 2) or not np.all(np.isfinite(points)):
        return None
    x0, y0 = points.min(axis=0)
    x1, y1 = points.max(axis=0)
    y0, y1 = y0 + origin, y1 + origin
    if (abs((x0 + x1 - width) / 2) > 45 * scale
            or not 30 * scale <= (y0 + y1) / 2 - icon_bottom <= 111 * scale):
        return None
    return x0, y0, x1, y1


def _read_rewards(rows, factor, origin, icon_bottom, scale, width, learned_terms=None):
    found, streaks = [], set()
    for box, text, confidence in rows or []:
        text = str(text).strip()
        compact = ''.join(unicodedata.normalize('NFKC', text).lower().split())
        match = _REWARD.fullmatch(compact)
        streak = _STREAK.fullmatch(compact)
        learned = None
        if learned_terms and not match and not streak:
            from .reward_learning import split_learning_reward
            parsed = split_learning_reward(compact)
            if parsed and learned_terms.get(parsed[0]) == parsed[1]:
                learned = parsed
        if (not match and not streak and not learned) or not math.isfinite(confidence) or confidence < .78:
            continue
        bounds = reward_box(box, factor, origin, icon_bottom, scale, width)
        if bounds is None:
            continue
        x0, y0, x1, y1 = bounds
        center_y = (y0 + y1) / 2
        if streak:
            if confidence >= .90:
                streaks.add(streak[1])
            continue
        if learned:
            verb, kind = learned
        else:
            verb = match.group(1)
            kind = 'headshot' if verb in ('击中头部击败', '爆头击败') else 'kill'
        slot = max(0, min(2, round(((center_y - icon_bottom) / scale - 49) / 22)))
        # The OCR occasionally reads a single XP digit differently. The amount
        # is evidence for the reward format, never an event ID or a kill count.
        found.append((verb, kind, slot, text, float(confidence), (x0, y0, x1, y1)))
    return found, streaks


class WarfareDetector:
    """One instance per continuous scan. Capture timestamps are in seconds."""
    def __init__(self, recognize=None, *, learned_terms=None):
        self.recognize = recognize
        self.learned_terms = dict(learned_terms or {})
        self.engine = None
        self.active = {}
        self.markers = []
        self.readings = {}
        self.streaks = []
        self.visible_streaks = {}
        self.last_sample = -math.inf

    def process(self, frame, pts):
        height, width = frame.shape[:2]
        left, top, right, bottom = warfare_roi(width, height)
        self.process_crop(frame[top:bottom, left:right], pts, source_size=(width, height))

    def process_crop(self, crop, pts, *, source_size):
        if pts - self.last_sample < .235:
            return
        self.last_sample = pts
        self.active = {key: track for key, track in self.active.items() if pts - track['end'] <= 1.8}
        width, height = source_size
        scale = height / 1080
        bottom = _icon_bottom(crop, scale)
        if bottom is None:
            return
        origin = max(0, bottom + round(24 * scale))
        region = crop[origin:bottom + round(116 * scale)]
        if not region.size:
            return
        factor = 1.6 / scale
        image = cv2.resize(region, None, fx=factor, fy=factor, interpolation=cv2.INTER_LINEAR)
        if self.recognize is None:
            self.engine = self.engine or _engine(Context())
            rows, _ = self.engine(image, use_cls=False)
        else:
            rows = self.recognize(image)
        rewards, streaks = _read_rewards(rows, factor, origin, bottom, scale, crop.shape[1], self.learned_terms)
        for rank in streaks:
            group = self.visible_streaks.get(rank)
            if group is None or pts - group[-1] > 1.5:
                group = []
                self.visible_streaks[rank] = group
                self.streaks.append(group)
            group.append(pts)
        left, top, _, _ = warfare_roi(width, height)
        for verb, kind, slot, text, confidence, box in sorted(rewards, key=lambda row: row[2], reverse=True):
            # Multiple identical XP lines in the same frame may be stacked. Count
            # a second only when it is simultaneously visible and subsequently
            # confirmed on a different frame. Slot changes alone prove nothing.
            occurrence = sum(1 for row in rewards if row[0] == verb and row[2] > slot)
            key = (verb, occurrence)
            evidence = {'time': round(pts, 6), 'text': text, 'confidence': confidence,
                        'box': [round(box[0] + left), round(box[1] + top),
                                round(box[2] + left), round(box[3] + top)]}
            track = self.active.get(key)
            if track is None:
                ident = str(uuid.uuid4())
                track = {'id': ident, 'event_id': ident, 'time': pts, 'end': pts,
                         'event_types': [kind], 'source': 'rescan', 'profile': PROFILE,
                         'classification': 'unknown', 'state': 'candidate', 'samples': 0,
                         'confidence': 0., 'evidence': [], 'matches': [], 'final': True,
                         'reason': '全面战场个人积分区显示击败经验奖励'}
                self.active[key] = track
                self.readings[ident] = []
            if track['samples'] and track['end'] == pts:
                continue
            track['end'] = pts
            track['samples'] += 1
            self.readings[track['id']].append((slot, evidence))
            if len(track['evidence']) < 5:
                track['evidence'].append(evidence)
            if confidence > track['confidence']:
                track['confidence'] = confidence
                track['matches'] = [{'id': PROFILE, 'name': text, 'confidence': confidence}]
            if track['samples'] == 2:
                track.update(state='confirmed', included=True)
                self.markers.append(track)

    def finish(self):
        # On a streak the same +100 reward returns to the top of the stack.
        # Require independent observations of the new streak bonus AND the
        # primary reward moving upward. A skull count or bonus alone cannot
        # create a marker. Animations and transient OCR misses keep one ID.
        result = []
        streak_starts = [group[0] for group in self.streaks if len(group) >= 2]
        for marker in self.markers:
            hits = self.readings[marker['id']]
            cuts = [0]
            for start in streak_starts:
                if start < marker['time'] + .75 or start > marker['end'] + .75:
                    continue
                candidates = [i for i in range(cuts[-1] + 2, len(hits) - 1)
                              if -.85 <= hits[i][1]['time'] - start <= .15
                              and hits[i][0] < hits[i-1][0]]
                if candidates:
                    cuts.append(min(candidates, key=lambda i: abs(hits[i][1]['time'] - start)))
            if len(cuts) == 1:
                result.append(marker)
                continue
            for first, end in zip(cuts, cuts[1:] + [len(hits)]):
                evidence = [reading for slot, reading in hits[first:end]]
                ident = marker['id'] if not first else str(uuid.uuid5(uuid.UUID(marker['id']), str(first)))
                best = max(evidence, key=lambda reading: reading['confidence'])
                result.append(dict(marker, id=ident, event_id=ident, samples=len(evidence),
                                   time=evidence[0]['time'], end=evidence[-1]['time'],
                                   evidence=evidence[:5], confidence=best['confidence'],
                                   matches=[{'id': PROFILE, 'name': best['text'], 'confidence': best['confidence']}]))
        return sorted(result, key=lambda marker: marker['time'])
