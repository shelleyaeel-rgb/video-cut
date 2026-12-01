"""Learn explicit personal XP wording from human-reviewed frames on this machine."""
from collections import Counter
import hashlib
import json
from pathlib import Path
import math
import re
import time
import unicodedata

import cv2

from .autodetect import _engine
from .media import Cancelled, Context
from .warfare import _REWARD, _icon_bottom, reward_box, warfare_roi


_PERSONAL_XP = re.compile(r'([\u4e00-\u9fff]{0,9}(?:击败|击杀))\+([1-9][0-9]{0,3})经验')
_BONUSES = ('助', '连', '被', '增益', '累计', '累积', '任务', '挑战', '队', '友军', '敌军', '我军', '友方', '敌方', '己方', '我方',
            '干扰', '压制', '支援', '协同', '协作', '占领', '占点', '目标', '命中', '阵线',
            '阻止', '奖励', '加成', '复仇', '报仇', '救援', '拯救', '保护', '协防', '全员',
            '摧毁', '多重', '双杀', '三杀', '四杀', '五杀', '多杀', '统计')
_MAX_SAMPLES = 8
_BUDGET_SECONDS = 20
_OFFSETS = (0., -.25, .25, -.5, .5)


def file_signature(path):
    source = Path(path).resolve()
    stat = source.stat()
    if not source.is_file() or stat.st_size <= 0:
        raise ValueError('素材文件为空或不存在。')
    payload = [str(source), stat.st_size, stat.st_mtime_ns]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode('utf-8')).hexdigest()


def split_learning_reward(text):
    """Return only a novel, unambiguous personal kill verb and its compatible type."""
    if not isinstance(text, str) or len(text) > 80:
        return None
    compact = ''.join(unicodedata.normalize('NFKC', text).lower().split())
    match = _PERSONAL_XP.fullmatch(compact)
    if not match or _REWARD.fullmatch(compact):
        return None
    verb = match[1]
    if any(word in verb for word in _BONUSES):
        return None
    return verb, 'headshot' if '爆头' in verb or '击中头部' in verb else 'kill'


def _frame_rewards(frame, ctx):
    height, width = frame.shape[:2]
    left, top, right, bottom = warfare_roi(width, height)
    crop = frame[top:bottom, left:right]
    scale = height / 1080
    jaw = _icon_bottom(crop, scale)
    if jaw is None:
        return set()
    origin = jaw + round(24 * scale)
    region = crop[origin:jaw + round(116 * scale)]
    if not region.size:
        return set()
    factor = 1.6 / scale
    image = cv2.resize(region, None, fx=factor, fy=factor, interpolation=cv2.INTER_LINEAR)
    ctx.check()
    rows, _ = _engine(ctx)(image, use_cls=False)
    rewards = set()
    for box, text, confidence in rows or []:
        if not math.isfinite(confidence) or confidence < .9:
            continue
        if reward_box(box, factor, origin, jaw, scale, crop.shape[1]) is None:
            continue
        compact = ''.join(unicodedata.normalize('NFKC', str(text)).lower().split())
        if _REWARD.fullmatch(compact):
            # A previously recognized reward in this stack could explain the human mark.
            rewards.add(('known', '', ''))
        elif parsed := split_learning_reward(compact):
            amount = compact.split('+')[1]
            rewards.add((*parsed, amount))
    return rewards


def _reviewed_positions(markers, signature):
    positions = {}
    for marker in markers:
        if (marker.get('source') != 'manual' or marker.get('state') != 'confirmed' or
                marker.get('feedback') != 'missed' or marker.get('source_signature') != signature):
            continue
        kinds = marker.get('event_types')
        if kinds not in (['kill'], ['headshot']):
            continue
        pts = marker.get('time')
        if isinstance(pts, (int, float)) and math.isfinite(pts) and pts >= 0:
            positions.setdefault(pts, set()).add(kinds[0])
    return [(pts, next(iter(positions[pts]))) for pts in sorted(positions, reverse=True)
            if len(positions[pts]) == 1][:_MAX_SAMPLES]


def learn_reward_terms(video, markers, source_signature, ctx=None):
    """Return additions only. No model, marker, recording or user preference is written."""
    ctx = ctx or Context()
    ctx.check()
    capture = None
    try:
        samples = _reviewed_positions(markers, source_signature)
        if not samples or not source_signature or file_signature(video) != source_signature:
            return {}
        deadline = time.monotonic() + _BUDGET_SECONDS
        capture = cv2.VideoCapture(str(video))
        if not capture.isOpened():
            return {}
        terms = {}
        for position, kind in samples:
            seen_pts, counts = set(), Counter()
            for offset in _OFFSETS:
                ctx.check()
                if time.monotonic() >= deadline:
                    return {}  # A partial learning run must not change future scans.
                requested = max(0., position + offset)
                if not capture.set(cv2.CAP_PROP_POS_MSEC, requested * 1000):
                    continue
                ok, frame = capture.read()
                if not ok:
                    continue
                pts = capture.get(cv2.CAP_PROP_POS_MSEC) / 1000
                if not math.isfinite(pts) or abs(pts - requested) > .15:
                    continue
                timestamp = round(pts * 1000)
                if timestamp not in seen_pts:
                    seen_pts.add(timestamp)
                    counts.update(_frame_rewards(frame, ctx))
            # Multiple personal reward lines can belong to different kills in the
            # stack. Do not use the human label to choose between them.
            if len(counts) == 1:
                (verb, inferred_kind, _), frames = next(iter(counts.items()))
                if frames >= 2 and kind == inferred_kind:
                    terms[verb] = kind
        ctx.check()
        if time.monotonic() < deadline and file_signature(video) == source_signature:
            return terms
    except Cancelled:
        raise
    except Exception:
        # A missing model, failed seek or stale asset never widens the recognizer.
        return {}
    finally:
        if capture is not None:
            capture.release()
    return {}
