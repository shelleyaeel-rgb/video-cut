"""Recording orchestration. Capture owns its clock and graceful-stop lifecycle.

No capture process is attached to a render Context: cancelling an export must
never kill a recording. Imports of the native backend and OCR are deliberately
lazy, so offline editing remains usable without the capture runtime.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import threading
import time
import uuid

from . import logs
from .media import Cancelled, Context, ffmpeg_args, local_file, probe, run
from .paths import DATA_ROOT
from .preferences import DEFAULT_EFFECT_PRESET
from .project_store import ProjectStore
from .timeline import file_signature


CAPTURE_STATES = {'starting', 'recording', 'stopping', 'finalizing'}
BUSY_STATES = CAPTURE_STATES | {'waiting_window', 'processing'}
DELTA_FULLSCREEN = {'kind': 'game', 'id': 'delta-force', 'name': '三角洲行动（独占全屏）'}


def montage_options(value):
    if value is False:
        return False
    if not isinstance(value, dict):
        raise ValueError('自动成片预设无效。')
    from .pipeline import finite_number, motion_blur_level, visual_preset
    preset, color = visual_preset(value)
    music = value.get('music', '')
    if not isinstance(music, str):
        raise ValueError('请选择本机音乐文件。')
    return {'music': str(local_file(music, audio=True)) if music.strip() else '',
            'target': finite_number(value, 'target', 90, 5, 120),
            'effect_preset': preset or DEFAULT_EFFECT_PRESET, 'color_filter': color,
            'motion_blur': motion_blur_level(value)}


class RecordingLease:
    """Cross-process lock for one recorder per writable data directory."""
    def __init__(self, root):
        self.path = Path(root) / 'data' / 'recording.lock'
        self.stream = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.stream = self.path.open('a+b')
        try:
            if os.name == 'nt':
                import msvcrt
                self.stream.seek(0)
                if not self.stream.read(1):
                    self.stream.write(b'0')
                    self.stream.flush()
                self.stream.seek(0)
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.release()
            raise ValueError('另一个窗口正在录制，请先停止该录制。') from exc

    def release(self):
        if self.stream:
            self.stream.close()
            self.stream = None


class MarkerHotkey:
    """Ctrl+Alt+F8, scoped to a live recording; no keyboard hook/injection."""
    def __init__(self, callback):
        self.callback = callback
        self.thread = None
        self.thread_id = None
        self.ready = threading.Event()
        self.available = False

    def start(self):
        if os.name != 'nt':
            return False
        def listen():
            import ctypes
            from ctypes import wintypes
            user = ctypes.windll.user32
            self.thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
            self.available = bool(user.RegisterHotKey(None, 1, 0x4003, 0x77))
            self.ready.set()
            if not self.available:
                return
            msg = wintypes.MSG()
            try:
                while user.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                    if msg.message == 0x0312:
                        try:
                            self.callback()
                        except Exception as exc:
                            logs.failure('runtime', 'recording_hotkey_failed', exc)
            finally:
                user.UnregisterHotKey(None, 1)
                self.available = False
        self.thread = threading.Thread(target=listen, daemon=True, name='recording-hotkey')
        self.thread.start()
        self.ready.wait(1)
        return self.available

    def close(self):
        if self.thread_id and self.available:
            import ctypes
            ctypes.windll.user32.PostThreadMessageW(self.thread_id, 0x0012, 0, 0)
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(2)


class RecordingManager:
    def __init__(self, root=None, store=None, backend_factory=None, detector_factory=None):
        self.root = Path(root or DATA_ROOT)
        self.store = store or ProjectStore(self.root / 'data' / 'projects.sqlite')
        self.backend_factory = backend_factory
        self.detector_factory = detector_factory
        self.lock = threading.RLock()
        self.lease = RecordingLease(self.root)
        self.current = None
        self.backend = None
        self.detector = None
        self.worker = None
        self.hotkey = None
        self.stop_requested = threading.Event()
        self.finished = threading.Event()
        self.finished.set()
        self.stats = {}
        self.warnings = []
        self.error = None
        self.state = 'idle'
        self.detector_state = 'idle'
        self.closed = False
        self.gap_keys = set()
        self.store_failed = False
        self.montage_ctx = None
        self.montage_status = None
        # Only the owner of the cross-process recording lease may reconcile old
        # sessions. Opening another browser/server must not interrupt a recorder.
        try:
            self.lease.acquire()
        except ValueError:
            pass
        else:
            try:
                self.store.recover_pending()
            finally:
                self.lease.release()

    @property
    def busy(self):
        with self.lock:
            return self.state in BUSY_STATES

    def capabilities(self):
        from .capture_backend import backend_status
        return backend_status()

    def sources(self):
        from .capture_backend import list_sources
        return [dict(DELTA_FULLSCREEN), *list_sources()]

    def _warn(self, message):
        with self.lock:
            if message not in self.warnings:
                self.warnings.append(message)
                self.warnings = self.warnings[-12:]

    def _persist(self, action, *args, **kwargs):
        try:
            return action(*args, **kwargs)
        except Exception as exc:
            self.store_failed = True
            self._warn('录像继续，但工程记录保存失败，请检查磁盘空间。')
            logs.failure('runtime', 'recording_store_failed', exc, session_id=self.current)
            return None

    def _marker(self, marker):
        if not self.current:
            return
        ident = marker.get('id') or marker.get('event_id') or uuid.uuid4().hex
        self._persist(self.store.upsert_marker, self.current, marker, marker_id=ident)

    def _gap(self, gap):
        if self.current:
            key = (gap['start'], gap['end'], gap.get('reason', '检测中断'))
            with self.lock:
                if key in self.gap_keys:
                    return
            saved = self._persist(self.store.add_gap, self.current, gap['start'], gap['end'], gap.get('reason', '检测中断'))
            if saved is not None:
                with self.lock:
                    self.gap_keys.add(key)

    def _detection_status(self, value):
        with self.lock:
            self.detector_state = value.get('state', self.detector_state)
        if value.get('error'):
            self._warn('自动标记异常：' + str(value['error']))

    def _capture_status(self, value):
        with self.lock:
            self.stats.update(value)
        if value.get('error') or value.get('type') == 'error':
            self.error = str(value.get('error') or value.get('message') or '录制引擎异常')
            self.stop_requested.set()
        for warning in value.get('warnings', []):
            self._warn(str(warning))
        if value.get('type') == 'warning':
            message = {
                'audio_reconnecting': '系统声音设备发生变化，正在重新连接，期间可能有静音。',
                'audio_unavailable': '当前声音设备不可用，录像可能没有系统声音。',
            }.get(value.get('code'), str(value.get('message') or '录制引擎提示异常，请检查录像。'))
            self._warn(message)

    def _sample(self, frame, pts, metadata):
        detector = self.detector
        if detector:
            try:
                detector.push(frame, pts, metadata)
            except Exception as exc:
                self._warn('自动标记暂不可用，录像仍在继续。')
                self._detection_status({'state': 'failed', 'error': str(exc)})

    def status(self):
        with self.lock:
            ident, backend = self.current, self.backend
            result = {'state': self.state, 'session_id': ident, 'busy': self.state in BUSY_STATES,
                      'detection_state': self.detector_state, 'stats': dict(self.stats),
                      'warnings': list(self.warnings), 'error': self.error,
                      'hotkey': bool(self.hotkey and self.hotkey.available)}
            if self.montage_status is not None:
                result['auto_montage'] = dict(self.montage_status)
        try:
            result['elapsed_seconds'] = max(0., float(backend.current_time())) if backend else float(result['stats'].get('duration_seconds', 0))
        except Exception:
            result['elapsed_seconds'] = float(result['stats'].get('duration_seconds', 0))
        if ident:
            session = self.store.get_session(ident)
            markers = session.get('markers', [])
            result['marker_count'] = sum(m.get('state') != 'rejected' for m in markers)
            result['gap_count'] = len(session.get('coverage', []))
        else:
            result.update(marker_count=0, gap_count=0)
        return result

    def start(self, options):
        if not isinstance(options, dict):
            raise ValueError('录制参数无效。')
        if options.get('fps', 60) not in (30, 60):
            raise ValueError('录制帧率仅支持 30 或 60。')
        source = options.get('source')
        if not isinstance(source, dict) or not source.get('id'):
            raise ValueError('请先选择录制窗口。')
        if source.get('kind') == 'game' and source['id'] == DELTA_FULLSCREEN['id']:
            source = dict(DELTA_FULLSCREEN)
            initial_state = 'waiting_window'
        elif source.get('kind') in ('window', 'monitor'):
            initial_state = 'starting'
        else:
            raise ValueError('请选择支持的录制来源。')
        options = {**options, 'source': source, 'width': 1920, 'height': 1080, 'sample_fps': 15,
                   'auto_montage': montage_options(options.get('auto_montage', {}))}
        with self.lock:
            if self.closed:
                raise ValueError('应用正在关闭。')
            if self.busy:
                raise ValueError('已有录制正在运行或收尾。')
            self.lease.acquire()
            try:
                free = shutil.disk_usage(self.root).free
                if free < 512 * 1024 * 1024:
                    raise ValueError('录制目录可用空间不足 512 MiB，请先腾出空间。')
                ident = uuid.uuid4().hex
                directory = self.root / 'recordings' / ident
                directory.mkdir(parents=True, exist_ok=False)
                source_path = directory / 'source.mkv'
                self.store.create_session(options, source_path, session_id=ident)
                self.store.update_session(ident, state=initial_state)
            except Exception:
                self.lease.release()
                raise
            self.current, self.state = ident, initial_state
            self.stats, self.warnings, self.error = {}, [], None
            self.montage_status = None
            self.gap_keys.clear()
            self.store_failed = False
            self.detector_state = 'warming' if options.get('detect', True) else 'disabled'
            self.stop_requested.clear()
            self.finished.clear()
            self.worker = threading.Thread(target=self._run, args=(options, source_path), daemon=True, name='recording-session')
            self.worker.start()
        return {'session_id': ident, 'state': initial_state}

    def _wait_for_game(self):
        from .game_window import foreground_delta_window
        while not self.stop_requested.is_set():
            source = foreground_delta_window()
            if source:
                with self.lock:
                    if self.stop_requested.is_set():
                        break
                    self.store.update_session(self.current, state='starting', capture_source=source)
                    self.state = 'starting'
                    return source
            self.stop_requested.wait(.25)
        return None

    def _run(self, options, source_path):
        terminal_state = 'failed'
        session_id = self.current

        def session_callback(callback):
            # A timed-out worker may return late. Never let its callbacks mutate
            # a later session, even if a backend cannot cancel a blocked callback.
            def dispatch(*args):
                with self.lock:
                    if self.current == session_id and self.state in CAPTURE_STATES:
                        return callback(*args)
            return dispatch

        try:
            if options['source']['kind'] == 'game':
                source = self._wait_for_game()
                if source is None:
                    terminal_state = 'cancelled'
                    self.store.update_session(session_id, state=terminal_state)
                    return
                options = {**options, 'source': source}
            if self.backend_factory is None:
                from .capture_backend import CaptureBackend
                factory = CaptureBackend
            else:
                factory = self.backend_factory
            self.backend = factory()
            if options.get('detect', True):
                try:
                    if self.detector_factory is None:
                        from .realtime import Detector
                        detector_factory = Detector
                    else:
                        detector_factory = self.detector_factory
                    self.detector = detector_factory(on_marker=session_callback(self._marker),
                        on_gap=session_callback(self._gap), on_status=session_callback(self._detection_status))
                    self.detector.start()
                except Exception as exc:
                    self.detector_state = 'failed'
                    self._warn('自动标记启动失败，仍可录制并手动标记：' + str(exc))
            ack = self.backend.start(options, source_path, on_sample=session_callback(self._sample),
                                     on_status=session_callback(self._capture_status))
            self.stats.update(ack or {})
            with self.lock:
                self.state = 'recording'
            self._persist(self.store.update_session, self.current, state='recording')
            self.hotkey = MarkerHotkey(self.manual_marker)
            self.hotkey.start()
            logs.event('runtime', 'recording_started', session_id=self.current, output=str(source_path))
            while not self.stop_requested.wait(.5):
                if shutil.disk_usage(source_path.parent).free < 256 * 1024 * 1024:
                    self._warn('可用空间低于 256 MiB，已停止录制以保存文件。')
                    self.stop_requested.set()
                snapshot = self.backend.snapshot()
                if snapshot.get('state') in ('failed', 'stopped', 'error') or snapshot.get('error'):
                    self.error = str(snapshot.get('error') or '录制引擎意外停止，正在检查录像。')
                    self.stop_requested.set()
            with self.lock:
                self.state = 'stopping'
            self._persist(self.store.update_session, self.current, state='stopping')
            stopped = self.backend.stop(timeout=20)
            self.stats.update(stopped or {})
            if stopped and (stopped.get('stopped') is False or stopped.get('graceful') is False):
                raise RuntimeError(stopped.get('error') or '录制未正常结束，请恢复已写入的录像。')
            with self.lock:
                self.state = 'finalizing'
            self._persist(self.store.update_session, self.current, state='finalizing')
            if self.detector:
                try:
                    report = self.detector.stop(timeout=10)
                    self.detector_state = report.get('state', 'complete')
                    for marker in report.get('markers', []):
                        self._marker(marker)
                    for gap in report.get('gaps', []):
                        self._gap(gap)
                    self.detector = None
                except Exception as exc:
                    self.detector_state = 'needs_rescan'
                    self._warn('识别收尾失败，录像仍会保存，可录后补查提示区。')
                    logs.failure('runtime', 'detection_drain_failed', exc, session_id=self.current)
            metadata = probe(source_path)
            if metadata['duration'] <= 0 or not metadata['width']:
                raise RuntimeError('录制文件没有有效画面，请从历史录制中恢复。')
            if options.get('audio', True) and not metadata['audio_tracks']:
                self._warn('录像已保存，但未发现声音轨道。')
            self.store.finalize_asset(self.current, source_path, metadata,
                                      montage_pending=options['auto_montage'] is not False)
            if self.store_failed:
                self.detector_state = 'needs_rescan'
            if not options.get('detect', True) or self.detector_state in ('failed', 'needs_rescan'):
                self._gap({'start': 0., 'end': metadata['duration'], 'reason': '自动标记未覆盖完整录制，可录后补查'})
            self.stats['duration_seconds'] = metadata['duration']
            self._persist(self.store.update_session, self.current, detection_state=self.detector_state, warnings=self.warnings)
            terminal_state = 'ready'
        except Exception as exc:
            self.error = str(exc)
            logs.failure('runtime', 'recording_failed', exc, session_id=self.current)
            terminal_state = 'interrupted' if source_path.is_file() and source_path.stat().st_size else 'failed'
            self._persist(self.store.update_session, self.current, state=terminal_state, error=str(exc))
        finally:
            if self.hotkey:
                self.hotkey.close()
                self.hotkey = None
            if self.backend:
                try:
                    self.backend.stop(timeout=10)
                except Exception as exc:
                    logs.failure('runtime', 'recording_cleanup_failed', exc, session_id=self.current)
                try:
                    diagnostics = getattr(self.backend, 'diagnostics', lambda: '')()
                    if diagnostics:
                        logs.event('runtime', 'recording_engine_diagnostics', session_id=self.current,
                                   text=diagnostics[-32000:])
                except Exception as exc:
                    logs.failure('runtime', 'recording_diagnostics_failed', exc, session_id=self.current)
            if self.detector:
                try:
                    self.detector.stop(timeout=3)
                except Exception:
                    pass
            self.detector = None
            self.backend = None
            self._persist(self.store.update_session, self.current, warnings=list(self.warnings))
            try:
                if terminal_state == 'ready' and options['auto_montage'] is not False:
                    self._finish_montage(session_id, options)
            finally:
                with self.lock:
                    self.lease.release()
                    self.state = terminal_state
                    self.finished.set()

    def _finish_montage(self, session_id, options):
        offset, span = 0, 40

        def progress(stage, percent, detail):
            with self.lock:
                self.montage_status = {'state': 'running', 'stage': stage, 'detail': detail,
                                       'progress': round(offset + span * percent / 100, 1)}

        ctx = Context(progress)
        with self.lock:
            self.state = 'processing'
            self.montage_ctx = ctx
            progress('整理已保存录像', 0, '')
            if self.closed:
                ctx.cancel()
        try:
            ctx.check()
            session = self.store.get_session(session_id)
            ranges = session['coverage']
            has_live = any(m.get('source') != 'manual' and m.get('state') == 'confirmed'
                           for m in session['markers'])
            if options.get('detect', True):
                from .realtime import scan_recording
                try:
                    if any(m.get('source') != 'manual' for m in session['markers']):
                        vocabulary = self.store.learned_reward_terms()
                        report = scan_recording(session_source(session), ctx, intervals=ranges if has_live else None,
                                                learned_terms=vocabulary)
                        ctx.check()
                        if report.get('state') != 'complete' or report.get('gaps'):
                            raise RuntimeError('提示区补查未完整结束。')
                        self.store.replace_automatic_markers(session_id, report['markers'], keep_existing=True)
                    else:
                        rescan_recording(self.store, session_id, ctx)
                except Cancelled:
                    raise
                except Exception as exc:
                    if not session['selection']:
                        raise
                    self._warn(f'自动补查未完成，已按现有标记出片：{exc}')
                    logs.failure('runtime', 'auto_montage_rescan_failed', exc, session_id=session_id)
                offset, span = 40, 60
            else:
                offset, span = 0, 100
            spec, source = self.store.build_generation_spec(session_id, mode='montage')
            if source.selected_ids:
                from .pipeline import generate
                result = generate(spec, ctx, recording_source=source)
                outcome = {'state': 'complete', 'output': result['output'], 'duration': result['duration'],
                           'clip_count': len(result['clips']), 'warnings': result.get('warnings', [])}
            else:
                outcome = {'state': 'empty', 'message': '没有可用的高光标记，原片已保存，可在工程中补标后导出。'}
        except Cancelled:
            outcome = {'state': 'interrupted', 'message': '自动成片已中断，可从工程重新导出。'}
        except Exception as exc:
            logs.failure('tasks', 'auto_montage_failed', exc, session_id=session_id)
            outcome = {'state': 'failed', 'message': f'原片已保存，自动成片失败：{exc}'}
        finally:
            with self.lock:
                self.montage_ctx = None
        self._persist(self.store.update_session, session_id, auto_montage=outcome, warnings=list(self.warnings))
        with self.lock:
            self.montage_status = outcome

    def stop(self):
        with self.lock:
            if self.state in CAPTURE_STATES or self.state == 'waiting_window':
                self.stop_requested.set()
                if self.state == 'recording':
                    self.state = 'stopping'
        return self.status()

    def manual_marker(self):
        with self.lock:
            if self.state != 'recording' or self.backend is None:
                raise ValueError('请在录制开始后添加标记。')
            pts = float(self.backend.current_time())
            if not math.isfinite(pts) or pts < 0:
                raise ValueError('首帧尚未就绪，请稍后标记。')
            return self.store.upsert_marker(self.current, {'time': pts, 'end': pts, 'source': 'manual',
                'state': 'confirmed', 'event_types': ['other'], 'confidence': 1., 'reason': '手动标记'})

    def close(self):
        with self.lock:
            self.closed = True
            self.stop_requested.set()
            if self.montage_ctx:
                self.montage_ctx.cancel()
        if self.worker and self.worker is not threading.current_thread():
            self.worker.join(90)
            if self.worker.is_alive():
                logs.event('runtime', 'recording_shutdown_incomplete', 'ERROR', session_id=self.current)


def session_source(session):
    source = session.get('source') or {}
    path = (source.get('path') if isinstance(source, dict) else source) or session.get('source_path')
    if not path:
        raise ValueError('录制尚未生成媒体文件。')
    return Path(path)


def preview_recording(session, start, end, ctx=None):
    """Short browser-compatible proxy, never transcode the entire source to preview."""
    ctx = ctx or Context()
    source = session_source(session)
    meta = probe(source, ctx)
    start, end = float(start), float(end)
    if not all(math.isfinite(v) for v in (start, end)) or not 0 <= start < end <= meta['duration'] + .01 or end-start > 45:
        raise ValueError('预览范围必须位于录像内，且不超过 45 秒。')
    destination = source.parent / 'previews' / f'{uuid.uuid4().hex}.mp4'
    destination.parent.mkdir(exist_ok=True)
    partial = destination.with_suffix('.partial.mp4')
    ctx.update('准备片段预览', 10)
    try:
        run(ffmpeg_args() + ['-ss', str(start), '-i', source, '-t', str(end-start), '-map', '0:v:0',
            '-map', '0:a:0?', '-vf', 'scale=960:-2', '-c:v', 'libx264', '-preset', 'veryfast',
            '-crf', '24', '-threads', '2', '-c:a', 'aac', '-movflags', '+faststart', partial], ctx, timeout=120)
        metadata = probe(partial, ctx)
        ctx.check()
        partial.replace(destination)
    finally:
        partial.unlink(missing_ok=True)
    ctx.update('预览已就绪', 100)
    return {'output': str(destination), 'start': start, 'end': end, 'duration': metadata['duration']}


def recover_recording(store, ident, ctx=None):
    ctx = ctx or Context()
    session = store.get_session(ident)
    if session.get('state') not in ('interrupted', 'failed'):
        raise ValueError('只有异常中断的录制需要恢复。')
    source = session_source(session)
    if not source.is_file():
        raise ValueError('找不到原始录制文件。')
    destination = source.with_name('recovered-' + uuid.uuid4().hex[:8] + '.mkv')
    ctx.update('检查并恢复录像', 10)
    run(ffmpeg_args() + ['-err_detect', 'ignore_err', '-i', source, '-map', '0:v:0', '-map', '0:a?',
                        '-c', 'copy', destination], ctx, timeout=600)
    metadata = probe(destination, ctx)
    if metadata['duration'] <= 0 or not metadata['width']:
        raise ValueError('尚未恢复出有效画面，原始文件已保留。')
    result = store.finalize_asset(ident, destination, metadata)
    ctx.update('录像已恢复', 100)
    return result


def rescan_recording(store, ident, ctx=None):
    from .realtime import scan_recording
    ctx = ctx or Context()
    session = store.get_session(ident)
    if session.get('state') != 'ready':
        raise ValueError('请先停止录制或恢复录像。')
    source = session_source(session)
    signature = session['source']['signature']
    if file_signature(source) != signature:
        raise ValueError('原始录制文件已改变，请重新检查录制工程。')
    feedback = [m for m in session['markers'] if m.get('source') == 'manual' and
                m.get('feedback') == 'missed' and m.get('source_signature') == signature]
    saved = session.get('reward_vocabulary', {})
    learned = dict(saved['terms']) if saved.get('signature') == signature else {}
    if feedback:
        from .reward_learning import learn_reward_terms
        ctx.update('从人工漏标核对个人击败经验词', 0)
        learned.update(learn_reward_terms(source, feedback, signature, ctx))
    vocabulary = {**store.learned_reward_terms(exclude_session=ident), **learned}
    # Bump the version whenever detector rules, sampling or OCR models change.
    samples = sorted((m['id'], m['time_us'], m['end_us'], m['event_types']) for m in feedback)
    inputs = ['recording-scan-v1', signature, session['source']['metadata'], vocabulary, samples]
    scan_key = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    ctx.check()
    if session.get('full_scan_key') == scan_key:
        current = store.get_session(ident)
        if current.get('full_scan_key') == scan_key and file_signature(source) == signature:
            ctx.update('已复用整段扫描结果', 100, '录像和识别设置一致，沿用已核对的标记')
            return current
    report = scan_recording(source, ctx, learned_terms=vocabulary)
    ctx.check()
    if report.get('state') != 'complete' or report.get('gaps'):
        raise RuntimeError('提示区补查未完整结束，原有标记已保留。')
    return store.replace_automatic_markers(ident, report['markers'], learned_terms=learned,
                                           expected_feedback=[m['id'] for m in feedback],
                                           expected_signature=signature, full_scan_key=scan_key)
