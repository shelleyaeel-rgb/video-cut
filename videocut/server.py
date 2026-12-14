from __future__ import annotations

# Initialize diagnostics before importing optional media dependencies, including
# when the older `python -m videocut.server` command is used.
if __name__ == '__main__':
    from .launcher import main as launch
    raise SystemExit(launch())

import argparse
import json
import mimetypes
import os
import re
import secrets
import socket
import tempfile
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import __version__, logs
from . import audio_model
from .media import ROOT, Cancelled, Context, tool_path
from .montage import DEFAULT_PRESET, render_timeline, validate_timeline
from .paths import RESOURCE_ROOT
from .project_store import ProjectStore
from .updater import UpdateManager
from .voice_effect import cached_voice, prepare_voice


class App:
    def __init__(self, root=None):
        self.root = Path(root) if root is not None else ROOT
        self.project = ProjectStore(self.root / "data" / "montage")
        self.retained_assets = set()
        self._preview_dir = None
        self.token = secrets.token_urlsafe(32)
        logs.store().add_secret(self.token)
        self.lock = threading.RLock()
        self.jobs = {}
        self.active = None
        self.media = {}
        self.closing = False
        self.client_reports = []
        self.updater = UpdateManager()
        self.desktop = False
        self.request_exit = None

    def url(self, ident):
        return f'/media/{ident}?token={self.token}'

    def asset_view(self, asset):
        ident = asset['id']
        thumbnail = self.project.directory / f'{ident}.jpg'
        return {'id': ident, 'kind': asset['kind'], 'name': asset['name'],
                'duration': asset['duration'], 'width': asset.get('display_width', asset['width']),
                'height': asset.get('display_height', asset['height']), 'has_audio': bool(asset['audio_tracks']),
                'url': self.url(ident), 'thumbnail': f'/thumbnail/{ident}?token={self.token}' if thumbnail.is_file() else None}

    def project_view(self):
        # A fresh server has no undo history. Wait for a real editor request
        # so a second launcher that fails to bind never touches another session.
        with self.lock:
            if not self.active:
                self.project.cleanup_removed(self.retained_assets)
        assets, timeline = self.project.load()
        view = {'assets': [self.asset_view(asset) for asset in assets], 'timeline': timeline}
        unavailable = set()
        checked = {}
        for item in timeline.get('music', []):
            effect = item.get('voice_effect')
            if effect:
                key = effect['key']
                if key not in checked:
                    path = cached_voice(item['asset_id'], effect['start'], effect['end'], self.project.voice_directory)
                    checked[key] = path is not None and path.stem == key
                if not checked[key]:
                    unavailable.add(key)
        if unavailable:
            view['unavailable_voice_keys'] = sorted(unavailable)
        return view

    def save_project(self, data):
        removed = data.get('removed_assets', [])
        retained = data.get('retained_assets', [])
        with self.lock:
            self.project.save(data.get('assets'), data.get('timeline'),
                              removed_assets=removed, retained_assets=retained)
            self.retained_assets.difference_update(removed, data['assets'])
            self.retained_assets.update(retained)
            if not self.active and removed:
                self.project.cleanup_removed(self.retained_assets)

    def begin_exit(self, update=False):
        with self.lock:
            if not self.desktop or not self.request_exit:
                raise ValueError('请从桌面版使用此操作。')
            if self.closing:
                raise ValueError('应用正在退出。')
            if self.active:
                raise ValueError('任务正在运行，请等待完成或取消后再退出或更新。')
            self.closing = True
            try:
                result = self.updater.install() if update else {'ok': True}
            except Exception:
                self.closing = False
                raise
            # Give the HTTP response time to reach the UI before destroying its
            # window. The same lock prevents a job starting during this gap.
            timer = threading.Timer(.5, self.request_exit)
            timer.daemon = True
            timer.start()
            return result

    def register(self, path):
        with self.lock:
            for ident, existing in self.media.items():
                if existing == path:
                    return ident
            ident = uuid.uuid4().hex
            self.media[ident] = path
            return ident

    def voice_items(self, spec):
        items = spec.get('items')
        if not isinstance(items, list) or not items:
            raise ValueError('请先选择要去人声的音频片段。')
        assets = self.project.timeline_assets({'music': items})
        ranges = []
        for item in items:
            asset = assets[item['asset_id']]
            start, end = item.get('start'), item.get('end')
            if (not asset.get('audio_tracks') or type(start) not in (int, float)
                    or type(end) not in (int, float) or not 0 <= start < end <= asset['duration']):
                raise ValueError('去人声片段的素材或入点、出点无效。')
            ranges.append((asset['id'], start, end))
        return assets, list(dict.fromkeys(ranges))

    def process_voice(self, assets, ranges, ctx):
        results = []
        for i, (ident, start, end) in enumerate(ranges):
            path = prepare_voice(assets[ident], start, end, self.project.voice_directory, ctx,
                                 low=100 * i / len(ranges), high=100 * (i + 1) / len(ranges))
            self.project.register_voice(ident, start, end)
            results.append({'asset_id': ident, 'start': start, 'end': end, 'key': path.stem})
        return {'voice_results': results}

    def start(self, kind, spec=None):
        with self.lock:
            if self.closing:
                raise ValueError('服务正在关闭，请稍后重新启动。')
            if self.active:
                raise ValueError('已有任务正在处理，请等待完成或取消后重试。')
            destination = None
            if kind == 'voice':
                assets, ranges = self.voice_items(spec)
            elif kind in ('preview', 'export'):
                assets = self.project.timeline_assets(spec)
                validate_timeline(spec, assets, voice_directory=self.project.voice_directory)
            elif kind != 'voice-model':
                raise ValueError('未知的剪辑任务。')
            ident = uuid.uuid4().hex
            if kind == 'preview':
                if self._preview_dir is None:
                    work = self.root / 'work'
                    work.mkdir(parents=True, exist_ok=True)
                    self._preview_dir = tempfile.TemporaryDirectory(prefix='montage-preview-', dir=work, ignore_cleanup_errors=True)
                destination = Path(self._preview_dir.name) / f'{ident}.mp4'
            elif kind == 'export':
                folder = self.root / 'outputs'
                folder.mkdir(parents=True, exist_ok=True)
                destination = folder / f"montage-{time.strftime('%Y%m%d-%H%M%S')}-{ident[:8]}.mp4"
            self.active = ident
            job = {'id': ident, 'kind': kind, 'state': 'running', 'stage': '准备中', 'progress': 0, 'detail': '', 'result': None, 'error': None}
            self.jobs[ident] = job

            def update(stage, progress, detail):
                with self.lock:
                    job.update(stage=stage, progress=round(progress, 1), detail=detail)
            ctx = Context(update, task_id=ident)
            job['_ctx'] = ctx

            parent = logs.context()
            def worker():
                started = time.perf_counter()
                with logs.scope(**{**parent, 'task_id': ident}):
                    logs.event('tasks', 'task_started', kind=kind, settings=diagnostic_inputs(spec or {}))
                    try:
                        if kind == 'voice-model':
                            result = {'voice_model': audio_model.install_model(ctx)}
                        elif kind == 'voice':
                            result = self.process_voice(assets, ranges, ctx)
                        else:
                            result = render_timeline(spec, assets, destination, ctx, preview=kind == 'preview',
                                                     voice_directory=self.project.voice_directory)
                        with self.lock:
                            ctx.check()
                            if destination is not None:
                                media_id = self.register(destination)
                                url = self.url(media_id)
                                result.update(media_id=media_id, url=url, download_url=url + '&download=1', output=str(destination))
                            job.update(state='complete', stage='已完成', progress=100, result=result)
                    except Cancelled as exc:
                        if destination is not None:
                            destination.unlink(missing_ok=True)
                        with self.lock:
                            job.update(state='cancelled', stage='已取消', error=str(exc))
                    except Exception as exc:
                        logs.failure('tasks', 'task_failed', exc, stage=ctx.stage)
                        with self.lock:
                            job.update(state='failed', stage='处理失败', error=logs.store().clean(str(exc)))
                    finally:
                        elapsed = round(time.perf_counter()-started, 3)
                        logs.event('tasks', 'task_finished', outcome=job['state'], last_stage=ctx.stage, elapsed_seconds=elapsed)
                        with self.lock:
                            job['elapsed_seconds'] = elapsed
                            self.active = None
                            self.project.cleanup_removed(self.retained_assets)
            thread = threading.Thread(target=worker, daemon=True, name=f'task-{ident}')
            job['_thread'] = thread
            thread.start()
            return {'id': ident}

    def snapshot(self, ident):
        with self.lock:
            if ident not in self.jobs:
                raise ValueError('任务不存在。')
            return {k: v for k, v in self.jobs[ident].items() if not k.startswith('_')}

    def cancel(self, ident, reason='user'):
        with self.lock:
            job = self.jobs.get(ident)
            if job and job['state'] == 'running':
                logs.event('tasks', 'cancel_requested', task_id=ident, reason=reason, stage=job['_ctx'].stage)
                job['_ctx'].cancel()

    def close(self):
        with self.lock:
            self.closing = True
            threads = [job['_thread'] for job in self.jobs.values()]
            for ident in self.jobs:
                self.cancel(ident, 'shutdown')
        deadline = time.monotonic() + 5
        for thread in threads:
            thread.join(max(0, deadline-time.monotonic()))
        if self._preview_dir and not any(thread.is_alive() for thread in threads):
            self._preview_dir.cleanup()
        remaining = sum(thread.is_alive() for thread in threads)
        if not remaining:
            self.project.cleanup_removed()
        logs.event('runtime', 'workers_stopped', remaining=remaining)

    def report_client_error(self, data):
        # Per-server bound; all clients are local and authenticated.
        with self.lock:
            now = time.monotonic()
            self.client_reports = [t for t in self.client_reports if now-t < 60]
            if len(self.client_reports) >= 30:
                raise ValueError('页面错误上报过于频繁，请稍后重试。')
            self.client_reports.append(now)
        fields = {k: logs.store().clean(str(data.get(k, '')))[:limit] for k, limit in {'message': 2000, 'stack': 6000, 'source': 300, 'task_id': 64, 'client_id': 64, 'client_time': 64}.items()}
        logs.event('frontend', 'client_error', 'ERROR', **fields)
        return logs.store().status()


def diagnostic_inputs(data):
    """Only include configuration fields, never image data or request headers."""
    return {key: len(data[key]) for key in ('assets', 'clips', 'music') if isinstance(data.get(key), list)}



class LocalHTTPServer(ThreadingHTTPServer):
    # HTTPServer enables SO_REUSEADDR by default. On Windows that can let a
    # second copy bind the same port instead of producing a startup error.
    allow_reuse_address = os.name != 'nt'

    def server_bind(self):
        if os.name == 'nt':
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def handler_for(app):
    class Handler(BaseHTTPRequestHandler):
        server_version = 'LocalVideoCut/0.1'

        def log_message(self, *args):
            pass  # Request URLs may contain local session tokens.

        def send_bytes(self, data, mime, code=200, extra=None):
            self.send_response(code)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Frame-Options', 'DENY')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy', "default-src 'self'; img-src 'self' data:; media-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def json(self, obj, code=200):
            if code >= 400:
                obj = {**obj, 'error': logs.store().clean(obj.get('error', '操作失败')), 'request_id': self.request_id}
                logs.event('runtime', 'request_rejected', status=code, message=obj['error'])
            self.send_bytes(json.dumps(obj, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8', code)

        def allowed_host(self):
            return self.headers.get('Host') in {f'127.0.0.1:{self.server.server_port}', f'localhost:{self.server.server_port}'}

        def authenticated(self, query=None):
            token = self.headers.get('X-Session-Token', '') or (query or {}).get('token', [''])[0]
            origin = self.headers.get('Origin')
            allowed = {f'http://127.0.0.1:{self.server.server_port}', f'http://localhost:{self.server.server_port}'}
            return self.allowed_host() and (not origin or origin in allowed) and secrets.compare_digest(token, app.token)

        def do_GET(self):
            self.dispatch(self.get)

        def dispatch(self, action):
            self.request_id = uuid.uuid4().hex[:12]
            self.inputs = {}
            started = time.perf_counter()
            # The query string may contain a session token; only log the route.
            with logs.scope(request_id=self.request_id, method=self.command, route=urlparse(self.path).path):
                try:
                    action()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as exc:
                    logs.event('runtime', 'client_disconnected', 'WARNING', error_type=type(exc).__name__)
                except Exception as exc:
                    logs.failure('runtime', 'request_failed', exc, inputs=self.inputs, elapsed_seconds=round(time.perf_counter()-started, 3))
                    code = 400 if isinstance(exc, (ValueError, TypeError, KeyError, OSError, RuntimeError)) else 500
                    try:
                        self.json({'error': str(exc)}, code)
                    except OSError:
                        pass

        def get(self):
            if not self.allowed_host():
                self.json({'error': '仅接受本机访问。'}, 403)
                return
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            if parsed.path == '/':
                html = (RESOURCE_ROOT / 'web' / 'index.html').read_text(encoding='utf-8').replace('__SESSION_TOKEN__', app.token)
                self.send_bytes(html.encode('utf-8'), 'text/html; charset=utf-8')
                return
            if parsed.path in ('/app.js', '/clip-groups.js', '/asset-library.js', '/style.css',
                               '/mosaic.js', '/mosaic.css', '/mosaic-panel.js', '/mosaic-panel.css'):
                file = RESOURCE_ROOT / 'web' / parsed.path[1:]
                self.send_bytes(file.read_bytes(), 'text/javascript; charset=utf-8' if file.suffix == '.js' else 'text/css; charset=utf-8')
                return
            if not self.authenticated(query):
                self.json({'error': '本地会话已失效，请刷新页面。'}, 403)
                return
            if parsed.path == '/api/state':
                with app.lock:
                    self.json({'version': __version__, 'active': app.active, 'active_kind': app.jobs.get(app.active, {}).get('kind'),
                               'default_preset': DEFAULT_PRESET, 'output_dir': str(app.root / 'outputs'),
                               'desktop': app.desktop, 'logs': logs.store().status(), 'voice_model': audio_model.status()})
            elif parsed.path == '/api/update':
                self.json(app.updater.status())
            elif parsed.path == '/api/project':
                self.json(app.project_view())
            elif parsed.path == '/api/job':
                self.json(app.snapshot(query.get('id', [''])[0]))
            elif parsed.path == '/api/logs.zip':
                self.send_bytes(logs.store().archive(), 'application/zip', extra={'Content-Disposition': 'attachment; filename="videocut-logs.zip"'})
            elif re.fullmatch(r'/media/[0-9a-f]{32}', parsed.path):
                self.serve_media(parsed.path.split('/')[-1], query.get('download') == ['1'])
            elif re.fullmatch(r'/voice/[0-9a-f]{64}\.wav', parsed.path):
                self.serve_file(app.project.voice_directory / parsed.path.split('/')[-1])
            elif re.fullmatch(r'/thumbnail/[0-9a-f]{32}', parsed.path):
                path = app.project.directory / (parsed.path.split('/')[-1] + '.jpg')
                if path.is_file():
                    self.send_bytes(path.read_bytes(), 'image/jpeg')
                else:
                    self.json({'error': '没有可用缩略图。'}, 404)
            else:
                self.json({'error': '接口不存在。'}, 404)

        def serve_media(self, ident, download=False):
            with app.lock:
                path = app.media.get(ident)
            if path is None:
                asset = app.project.asset(ident)
                path = Path(asset['path']) if asset else None
            self.serve_file(path, download)

        def serve_file(self, path, download=False):
            if path is None or not path.is_file():
                self.json({'error': '媒体不存在。'}, 404)
                return
            size = path.stat().st_size
            start, end, code = 0, size-1, 200
            value = self.headers.get('Range')
            if value:
                match = re.fullmatch(r'bytes=(\d*)-(\d*)', value)
                if not match or not any(match.groups()):
                    self.send_bytes(b'', 'application/octet-stream', 416, {'Content-Range': f'bytes */{size}'})
                    return
                a, b = match.groups()
                if not a:
                    start = max(0, size-int(b))
                else:
                    start = int(a)
                    end = min(end, int(b)) if b else end
                if start > end or start >= size:
                    self.send_bytes(b'', 'application/octet-stream', 416, {'Content-Range': f'bytes */{size}'})
                    return
                code = 206
            self.send_response(code)
            self.send_header('Content-Type', mimetypes.guess_type(path.name)[0] or 'video/mp4')
            self.send_header('Content-Length', str(end-start+1))
            self.send_header('Accept-Ranges', 'bytes')
            if download:
                self.send_header('Content-Disposition', f'attachment; filename="{path.name}"')
            self.send_header('Cache-Control', 'no-store')
            if code == 206:
                self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
            self.end_headers()
            with path.open('rb') as f:
                f.seek(start)
                remaining = end-start+1
                while remaining > 0:
                    chunk = f.read(min(256*1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

        def do_POST(self):
            self.dispatch(self.post)

        def post(self):
            length = int(self.headers.get('Content-Length', 0))
            if not self.authenticated():
                # Consume bounded input before closing, so Windows can deliver
                # the 403 response instead of resetting a socket with unread data.
                if 0 < length <= 65536:
                    self.rfile.read(length)
                self.json({'error': '请求未授权，请刷新本机页面。'}, 403)
                return
            parsed = urlparse(self.path)
            route = parsed.path
            if app.closing:
                raise ValueError('应用正在退出，请稍后重新打开。')
            if route == '/api/assets':
                query = parse_qs(parsed.query)
                asset = app.project.import_stream(self.rfile, length, query.get('name', [''])[0], query.get('type', [''])[0])
                self.json(app.asset_view(asset), 201)
                return
            if not 0 < length <= 4 * 1024 * 1024:
                raise ValueError('请求大小无效。')
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError('请求格式无效。')
            self.inputs = diagnostic_inputs(data)
            if route == '/api/project':
                app.save_project(data)
                self.json({'ok': True})
            elif route == '/api/project/reset':
                with app.lock:
                    if app.active:
                        raise ValueError('请先结束当前任务，再新建草稿。')
                    app.project.reset()
                    app.retained_assets.clear()
                self.json({'ok': True})
            elif route in ('/api/export', '/api/preview', '/api/voice'):
                self.json(app.start(route.split('/')[-1], data), 202)
            elif route == '/api/voice-model/install':
                self.json(app.start('voice-model', data), 202)
            elif route == '/api/update/check':
                self.json(app.updater.check(), 202)
            elif route == '/api/update/download':
                self.json(app.updater.download(), 202)
            elif route == '/api/update/install':
                self.json(app.begin_exit(update=True), 202)
            elif route == '/api/quit':
                self.json(app.begin_exit(), 202)
            elif route == '/api/cancel':
                app.cancel(data.get('id'))
                self.json({'ok': True})
            elif route == '/api/open-logs':
                path = logs.store().directory
                path.mkdir(parents=True, exist_ok=True)
                opened = False
                try:
                    if os.name == 'nt':
                        os.startfile(path)
                        opened = True
                except OSError as exc:
                    logs.failure('runtime', 'open_logs_failed', exc)
                self.json({'path': str(path), 'opened': opened})
            elif route == '/api/open-output':
                path = app.root / 'outputs'
                path.mkdir(parents=True, exist_ok=True)
                if os.name == 'nt':
                    os.startfile(path)
                self.json({'path': str(path)})
            elif route == '/api/client-error':
                status = app.report_client_error(data)
                self.json({'ok': not status['write_error'], 'request_id': self.request_id, 'logs': status}, 503 if status['write_error'] else 200)
            else:
                self.json({'error': '接口不存在。'}, 404)

    return Handler


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--open', action='store_true')
    args = parser.parse_args(argv)
    tool_path('ffmpeg')
    tool_path('ffprobe')
    app = App()
    try:
        server = LocalHTTPServer(('127.0.0.1', args.port), handler_for(app))
    except OSError as exc:
        raise RuntimeError(f'端口 {args.port} 无法使用，请关闭已有窗口或使用 --port 指定其他端口。{exc}') from exc
    server.daemon_threads = True
    url = f'http://127.0.0.1:{server.server_port}'
    print(f'Local VideoCut {__version__}: {url}', flush=True)
    logs.event('startup', 'server_ready', url=url, pid=os.getpid())
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.close()
        server.server_close()
        logs.event('startup', 'server_stopped')
