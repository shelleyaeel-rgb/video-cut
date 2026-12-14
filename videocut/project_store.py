"""Persistent imported media and the current non-destructive editor timeline."""
from __future__ import annotations

import json
import math
import re
import sqlite3
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from . import logs
from .media import AUDIO_SUFFIXES, VIDEO_SUFFIXES, ffmpeg_args, probe, run
from .montage import DEFAULT_PRESET, validate_timeline
from .voice_effect import voice_key


def empty_timeline():
    return {'preset': DEFAULT_PRESET['id'], 'video_tracks': 1, 'audio_tracks': 1, 'clips': [], 'music': [],
            'transition': DEFAULT_PRESET['transition'], 'fade_out': DEFAULT_PRESET['fade_out']}


def _checked_ids(ids):
    if not isinstance(ids, (list, tuple, set, frozenset)) or not all(
            isinstance(i, str) and re.fullmatch('[0-9a-f]{32}', i) for i in ids):
        raise ValueError('素材编号无效，请重新导入。')
    return ids


def _remember_voice(db, ident, key):
    db.execute('INSERT OR IGNORE INTO asset_voice SELECT id, ? FROM assets WHERE id=?', (key, ident))


def _draft_voices(db, timeline):
    # Older drafts predate the ownership index. Only attribute a cache entry
    # when its hash matches this exact asset and selection.
    for item in timeline.get('music', []):
        effect = item.get('voice_effect')
        if not isinstance(effect, dict):
            continue
        try:
            key = voice_key(item.get('asset_id'), effect.get('start'), effect.get('end'))
        except ValueError:
            continue
        if key == effect.get('key'):
            _remember_voice(db, item['asset_id'], key)


class ProjectStore:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.voice_directory = self.directory / 'voice'
        self.database = self.directory / 'editor.sqlite'
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS assets (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL,
                    filename TEXT NOT NULL, metadata TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS project (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    asset_ids TEXT NOT NULL, timeline TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS removed_assets (id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS asset_voice (
                    asset_id TEXT NOT NULL, key TEXT NOT NULL, PRIMARY KEY (asset_id, key)
                );
            """)
            row = db.execute('SELECT timeline FROM project WHERE id=1').fetchone()
            if row:
                _draft_voices(db, json.loads(row['timeline']))

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.database, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            with db:
                yield db

    def import_stream(self, stream, length, name, kind):
        name = Path(name.replace('\\', '/')).name.strip()
        suffix = Path(name).suffix.lower()
        if kind not in ('audio', 'video') or not name or len(name) > 255:
            raise ValueError('请指定要导入的视频或音频文件。')
        if suffix not in (VIDEO_SUFFIXES if kind == 'video' else AUDIO_SUFFIXES):
            raise ValueError('不支持这个媒体文件扩展名。')
        if length <= 0:
            raise ValueError('所选文件为空。')
        ident = uuid.uuid4().hex
        path = self.directory / (ident + suffix)
        thumb = self.directory / (ident + '.jpg')
        try:
            with path.open('xb') as target:
                remaining = length
                while remaining:
                    chunk = stream.read(min(1024 * 1024, remaining))
                    if not chunk:
                        raise ValueError('素材传输中断，请重新导入。')
                    target.write(chunk)
                    remaining -= len(chunk)
            meta = probe(path)
            if not math.isfinite(meta['duration']) or meta['duration'] <= 0:
                raise ValueError('无法读取素材时长。')
            if kind == 'video' and not meta['width']:
                raise ValueError('文件里没有视频画面。')
            if kind == 'audio' and not meta['audio_tracks']:
                raise ValueError('文件里没有音轨。')
            if kind == 'video':
                try:
                    run(ffmpeg_args() + ['-ss', str(min(.3, meta['duration'] / 3)),
                        '-i', path, '-map', '0:V:0', '-frames:v', '1', '-vf',
                        'scale=200:120:force_original_aspect_ratio=decrease', '-q:v', '4', thumb], timeout=30)
                except (OSError, RuntimeError) as exc:
                    thumb.unlink(missing_ok=True)
                    logs.event('runtime', 'thumbnail_unavailable', error_type=type(exc).__name__)
            with self.connection() as db:
                db.execute('INSERT INTO assets VALUES (?,?,?,?,?)',
                           (ident, name, kind, path.name, json.dumps(meta)))
        except BaseException:
            path.unlink(missing_ok=True)
            thumb.unlink(missing_ok=True)
            raise
        return self.asset(ident)

    def _asset(self, row):
        return {**json.loads(row['metadata']), 'id': row['id'], 'kind': row['kind'],
                'name': row['name'], 'path': str(self.directory / row['filename'])}

    def asset(self, ident):
        with self.connection() as db:
            row = db.execute('SELECT * FROM assets WHERE id=?', (ident,)).fetchone()
        return self._asset(row) if row else None

    def _selected_assets(self, db, ids):
        if not isinstance(ids, list):
            raise ValueError('素材编号无效，请重新导入。')
        result = {}
        for ident in dict.fromkeys(_checked_ids(ids)):
            row = db.execute('SELECT * FROM assets WHERE id=?', (ident,)).fetchone()
            if not row:
                raise ValueError('素材不存在，请重新导入。')
            result[ident] = self._asset(row)
        return result

    def load(self):
        with self.connection() as db:
            db.execute('BEGIN')
            row = db.execute('SELECT asset_ids,timeline FROM project WHERE id=1').fetchone()
            if row is None:
                return [], empty_timeline()
            assets = self._selected_assets(db, json.loads(row['asset_ids']))
            return list(assets.values()), json.loads(row['timeline'])

    def register_voice(self, ident, start, end):
        """Keep ownership even for a result never enabled in the saved draft."""
        key = voice_key(ident, start, end)
        with self.connection() as db:
            _remember_voice(db, ident, key)

    def save(self, ids, timeline, *, removed_assets=(), retained_assets=()):
        removed = set(_checked_ids(removed_assets))
        if not removed.issuperset(_checked_ids(retained_assets)):
            raise ValueError('撤销历史只能保留已移除的素材。')
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            assets = self._selected_assets(db, ids)
            if not removed.isdisjoint(assets):
                raise ValueError('不能同时保留和移除同一份素材。')
            validate_timeline(timeline, assets, allow_empty=True, voice_directory=self.voice_directory)
            _draft_voices(db, timeline)
            db.execute('INSERT OR REPLACE INTO project VALUES (1,?,?)',
                       (json.dumps(list(assets)), json.dumps(timeline, allow_nan=False)))
            # Imports can be in flight. An omitted ID alone is never a deletion.
            db.executemany('INSERT OR IGNORE INTO removed_assets SELECT id FROM assets WHERE id=?',
                           ((ident,) for ident in removed))
            db.executemany('DELETE FROM removed_assets WHERE id=?', ((ident,) for ident in assets))

    def cleanup_removed(self, retained_assets=()):
        """Collect explicit removals after jobs and undo history release them."""
        protected = set(_checked_ids(retained_assets))
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            pending = [row for row in db.execute('SELECT id, filename FROM removed_assets JOIN assets USING (id)')
                       if row['id'] not in protected]
            if not pending:
                return
            row = db.execute('SELECT asset_ids, timeline FROM project WHERE id=1').fetchone()
            if row:
                protected.update(json.loads(row['asset_ids']))
                timeline = json.loads(row['timeline'])
                protected.update(item['asset_id'] for track in ('clips', 'music') for item in timeline.get(track, []))
            for asset in pending:
                ident, filename = asset['id'], asset['filename']
                if ident in protected or not re.fullmatch('[0-9a-f]{32}', ident):
                    continue
                suffix = Path(filename).suffix
                if filename != ident + suffix or suffix not in VIDEO_SUFFIXES | AUDIO_SUFFIXES:
                    continue
                try:
                    if not self.voice_directory.is_symlink() and not self.voice_directory.is_junction():
                        for (key,) in db.execute('SELECT key FROM asset_voice WHERE asset_id=?', (ident,)):
                            if re.fullmatch('[0-9a-f]{64}', key):
                                (self.voice_directory / (key + '.wav')).unlink(missing_ok=True)
                    (self.directory / (ident + '.jpg')).unlink(missing_ok=True)
                    (self.directory / filename).unlink(missing_ok=True)
                except OSError as exc:
                    # A Windows player may have a file open. Leave the queue
                    # entry intact for the next save, shutdown or restart.
                    logs.event('runtime', 'cached_file_busy', error_type=type(exc).__name__)
                    continue
                db.execute('DELETE FROM asset_voice WHERE asset_id=?', (ident,))
                db.execute('DELETE FROM assets WHERE id=?', (ident,))
                db.execute('DELETE FROM removed_assets WHERE id=?', (ident,))

    def reset(self):
        """Release this draft and its undo history, leaving other imports alone."""
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT asset_ids FROM project WHERE id=1').fetchone()
            if row:
                ids = _checked_ids(json.loads(row['asset_ids']))
                db.executemany('INSERT OR IGNORE INTO removed_assets VALUES (?)', ((ident,) for ident in ids))
                db.execute('DELETE FROM project WHERE id=1')
        self.cleanup_removed()
        # A new draft also drops derived files from disabled effects and undo history.
        if row and not self.voice_directory.is_symlink() and not self.voice_directory.is_junction():
            for path in self.voice_directory.glob('*.wav'):
                if re.fullmatch('[0-9a-f]{64}', path.stem):
                    try:
                        path.unlink(missing_ok=True)
                    except OSError as exc:
                        logs.event('runtime', 'cached_file_busy', error_type=type(exc).__name__)

    def timeline_assets(self, timeline):
        if not isinstance(timeline, dict):
            raise ValueError('时间线格式无效。')
        ids = []
        for track in ('clips', 'music'):
            items = timeline.get(track, [])
            if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
                raise ValueError('轨道格式无效。')
            ids.extend(item.get('asset_id') for item in items)
        with self.connection() as db:
            return self._selected_assets(db, ids)
