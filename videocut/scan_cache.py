"""Persist one completed import scan per source, independently of edit decisions."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import uuid

from . import logs
from .paths import DATA_ROOT


# Bump this when changing recognition or event merging semantics.
DETECTOR_VERSION = 1


class FullScanCache:
    def __init__(self, directory=None):
        self.directory = Path(directory) if directory is not None else DATA_ROOT / 'data' / 'scan-cache' / 'imports'

    def _path(self, video):
        source = os.path.normcase(str(Path(video).resolve()))
        return self.directory / (hashlib.sha256(source.encode('utf-8')).hexdigest() + '.json')

    def read(self, video, signature):
        try:
            entry = json.loads(self._path(video).read_text(encoding='utf-8'))
            if (isinstance(entry, dict) and entry.get('version') == DETECTOR_VERSION
                    and entry.get('signature') == signature and isinstance(entry.get('events'), list)
                    and all(isinstance(event, dict) and 0 <= event['time'] <= event['end']
                            and math.isfinite(event['end']) for event in entry['events'])):
                return entry['events']
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logs.event('runtime', 'scan_cache_unavailable', 'WARNING', reason=str(exc))
        return None

    def write(self, video, signature, events, ctx=None):
        path = self._path(video)
        temporary = path.with_suffix('.' + uuid.uuid4().hex + '.tmp')
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            entry = {'version': DETECTOR_VERSION, 'signature': signature, 'events': events}
            temporary.write_text(json.dumps(entry, ensure_ascii=False, allow_nan=False), encoding='utf-8')
            if ctx is not None:
                ctx.check()
            temporary.replace(path)
        except (OSError, ValueError, TypeError) as exc:
            logs.event('runtime', 'scan_cache_write_skipped', 'WARNING', reason=str(exc))
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
