"""Packaged desktop entry point and frozen-build diagnostics."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import webbrowser


class InstanceLock:
    """One desktop process per data directory; Windows releases locks on exit."""
    def __init__(self, root):
        self.path = Path(root) / 'work' / 'desktop.lock'
        self.file = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open('a+b')
        try:
            if os.name == 'nt':
                import msvcrt
                self.file.seek(0)
                if not self.file.read(1):
                    self.file.write(b'0')
                    self.file.flush()
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.file.close()
            self.file = None
            raise RuntimeError('烽火剪辑已经运行，请使用已打开的窗口。') from exc
        return self

    def __exit__(self, *args):
        if self.file:
            self.file.close()


def message(text):
    if os.name == 'nt':
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, '烽火剪辑', 0x40)
    else:
        print(text, file=sys.stderr)


def _self_test():
    """Check the packaged interface and decode a montage made from generated media."""
    import urllib.request
    import cv2
    import numpy as np
    from . import __version__, logs
    from .media import ffmpeg_args, probe, run, tool_path
    from .montage import render_timeline
    from .paths import DATA_ROOT, RESOURCE_ROOT
    from .project_store import empty_timeline
    from .server import App, LocalHTTPServer, handler_for

    report = {'version': __version__, 'data_dir': str(DATA_ROOT), 'resources': str(RESOURCE_ROOT)}
    report['voice_runtime'] = {'opencv': cv2.__version__, 'numpy': np.__version__}
    report['ffmpeg'] = run([tool_path('ffmpeg'), '-version'], timeout=15).decode(errors='replace').splitlines()[0]
    app = App()
    server = LocalHTTPServer(('127.0.0.1', 0), handler_for(app))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f'http://127.0.0.1:{server.server_port}'
        with urllib.request.urlopen(url, timeout=10) as response:
            assert app.token.encode() in response.read(), 'Missing HTML/session resource'
        for asset in ('/app.js', '/style.css'):
            with urllib.request.urlopen(url + asset, timeout=10) as response:
                assert len(response.read()) > 100, 'Missing UI resource'
        request = urllib.request.Request(url + '/api/state', headers={'X-Session-Token': app.token})
        with urllib.request.urlopen(request, timeout=10) as response:
            report['api'] = json.load(response)['version']
        with tempfile.TemporaryDirectory(prefix='montage-') as folder:
            work = Path(folder)
            video, music, output = work / 'sample.mp4', work / 'music.wav', work / 'montage.mp4'
            run(ffmpeg_args() + ['-f', 'lavfi', '-i', 'testsrc2=s=160x90:r=30:d=2',
                                 '-c:v', 'libx264', '-pix_fmt', 'yuv420p', video], timeout=20)
            run(ffmpeg_args() + ['-f', 'lavfi', '-i', 'sine=frequency=440:duration=2',
                                 '-c:a', 'pcm_s16le', music], timeout=20)
            assets = {ident: {**probe(path), 'id': ident, 'kind': kind, 'path': str(path)}
                      for ident, path, kind in [('video', video, 'video'), ('music', music, 'audio')]}
            timeline = empty_timeline()
            timeline['clips'] = [{'asset_id': 'video', 'start': 0, 'end': 1},
                                 {'asset_id': 'video', 'start': 1, 'end': 2}]
            timeline['music'] = [{'asset_id': 'music', 'follow_video_end': True}]
            render_timeline(timeline, assets, output)
            report['video'] = probe(output)
            if not report['video']['audio_tracks'] or abs(report['video']['duration'] - 40 / 30) > .04:
                raise RuntimeError('混剪自检未得到预期的时长和音轨。')
            run(ffmpeg_args() + ['-xerror', '-i', output, '-f', 'null', '-'], timeout=120)
            frames = run(ffmpeg_args() + ['-i', output, '-an', '-vf', 'scale=8:8', '-pix_fmt', 'rgb24',
                                          '-f', 'rawvideo', '-'], timeout=30)
            stride = 8 * 8 * 3
            if len(frames) != 40 * stride or max(frames[:stride]) < 40 or max(frames[-stride:]) > 8:
                raise RuntimeError('默认方案自检未得到预期的画面或全黑尾帧。')
            report['ending_black'] = True
        report['ok'] = True
        return report
    finally:
        app.close()
        server.shutdown()
        server.server_close()
        thread.join(5)
        logs.store().close()


def _run_window(args):
    from . import __version__, logs
    from .paths import DATA_ROOT
    from .server import App, LocalHTTPServer, handler_for
    from .media import tool_path, run
    from .updater import mark_update_healthy
    for name in ('ffmpeg', 'ffprobe'):
        run([tool_path(name), '-version'], timeout=15)
    app = App()
    app.desktop = True
    server = LocalHTTPServer(('127.0.0.1', args.port), handler_for(app))
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    stopped = threading.Event()
    app.request_exit = stopped.set
    url = f'http://127.0.0.1:{server.server_port}'
    logs.event('startup', 'desktop_ready', version=__version__, url=url, pid=os.getpid())
    def healthy(*unused):
        logs.event('startup', 'desktop_window_loaded', version=__version__)
        if args.update_health:
            mark_update_healthy(args.update_health)
    try:
        if not args.browser:
            try:
                import webview
                window = webview.create_window('烽火剪辑', url, width=1320, height=900, min_size=(940, 640))

                def closing(*unused):
                    with app.lock:
                        if app.active:
                            message('有任务正在运行。请等待任务完成，或取消任务后再退出。')
                            return False
                        app.closing = True
                    return True

                window.events.closing += closing
                window.events.loaded += healthy
                app.request_exit = window.destroy
                webview.start(gui='edgechromium' if os.name == 'nt' else None,
                              private_mode=False, storage_path=str(DATA_ROOT / 'work' / 'webview'))
                return 0
            except Exception as exc:
                logs.failure('startup', 'desktop_webview_unavailable', exc)
                app.request_exit = stopped.set
                # WebView2 is supplied by Windows on most machines. The same
                # packaged backend remains usable through the default browser.
        webbrowser.open(url)
        healthy()
        stopped.wait()
        return 0
    finally:
        app.close()
        server.shutdown()
        server.server_close()
        thread.join(5)
        logs.event('startup', 'desktop_stopped')


def main(argv=None):
    import multiprocessing
    multiprocessing.freeze_support()
    args_list = list(sys.argv[1:] if argv is None else argv)
    # Windowed builds have no console streams.
    for stream in ('stdout', 'stderr'):
        if getattr(sys, stream) is None:
            setattr(sys, stream, open(os.devnull, 'w', encoding='utf-8'))
    if args_list[:1] == ['--separate-audio']:
        # Run the worker before taking the desktop instance lock.
        try:
            from .separator import main as separate_audio
            separate_audio(args_list[1:])
        except Exception as exc:
            print(str(exc), file=sys.stderr, flush=True)
            return 1
        return 0
    parser = argparse.ArgumentParser(description='烽火剪辑 Windows 桌面版')
    parser.add_argument('--port', type=int, default=0)
    parser.add_argument('--browser', action='store_true')
    parser.add_argument('--self-test', action='store_true')
    parser.add_argument('--result', type=Path)
    parser.add_argument('--update-health', type=Path)
    args = parser.parse_args(args_list)
    if args.self_test:
        with tempfile.TemporaryDirectory(prefix='fenghuo-smoke-') as directory:
            os.environ['VIDEOCUT_DATA_DIR'] = directory
            try:
                report = _self_test()
            except Exception:
                import traceback
                report = {'ok': False, 'error': traceback.format_exc()}
            if args.result:
                args.result.parent.mkdir(parents=True, exist_ok=True)
                args.result.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
            print(json.dumps(report, ensure_ascii=True))
            return 0 if report['ok'] else 1
    from . import logs
    from .paths import DATA_ROOT
    try:
        with InstanceLock(DATA_ROOT):
            return _run_window(args)
    except Exception as exc:
        logs.failure('startup', 'desktop_failed', exc)
        message(f'{exc}\n\n日志目录：{logs.store().directory}')
        return 1
    finally:
        logs.store().close()


if __name__ == '__main__':
    raise SystemExit(main())
