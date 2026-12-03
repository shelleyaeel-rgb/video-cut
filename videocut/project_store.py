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


def empty_timeline():
    return {'preset': DEFAULT_PRESET['id'], 'video_tracks': 1, 'audio_tracks': 1, 'clips': [], 'music': [],
            'transition': DEFAULT_PRESET['transition'], 'fade_out': DEFAULT_PRESET['fade_out']}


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
            """)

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
        if not isinstance(ids, list) or not all(isinstance(i, str) and re.fullmatch('[0-9a-f]{32}', i) for i in ids):
            raise ValueError('素材编号无效，请重新导入。')
        result = {}
        for ident in dict.fromkeys(ids):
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

    def save(self, ids, timeline):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            assets = self._selected_assets(db, ids)
            validate_timeline(timeline, assets, allow_empty=True, voice_directory=self.voice_directory)
            db.execute('INSERT OR REPLACE INTO project VALUES (1,?,?)',
                       (json.dumps(list(assets)), json.dumps(timeline, allow_nan=False)))

    def reset(self):
        """Remove only the editor's private copies from the current saved draft."""
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT asset_ids FROM project WHERE id=1').fetchone()
            if row is None:
                return
            assets = self._selected_assets(db, json.loads(row['asset_ids']))
            db.executemany('DELETE FROM assets WHERE id=?', [(ident,) for ident in assets])
            db.execute('DELETE FROM project WHERE id=1')
        for ident, asset in assets.items():
            for path in (Path(asset['path']), self.directory / (ident + '.jpg')):
                # A player on Windows can hold a file until it releases its source.
                if path.parent != self.directory or path.stem != ident:
                    continue
                try:
                    path.unlink(missing_ok=True)
                except OSError as exc:
                    logs.event('runtime', 'cached_file_busy', error_type=type(exc).__name__)
        # A new draft also drops derived files from disabled effects and undo history.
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
