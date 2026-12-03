"""Pinned local model, installed only on an explicit request."""
from __future__ import annotations

from functools import lru_cache
import hashlib
import http.client
import importlib.util
import os
from pathlib import Path
import tempfile
import urllib.error
import urllib.request

from .paths import DATA_ROOT, FROZEN, RESOURCE_ROOT

MODEL_NAME = 'Kim_Vocal_2.onnx'
MODEL_URL = 'https://github.com/TRvlvr/model_repo/releases/download/all_public_uvr_models/' + MODEL_NAME
MODEL_SHA256 = 'ce74ef3b6a6024ce44211a07be9cf8bc6d87728cc852a68ab34eb8e58cde9c8b'
MODEL_BYTES = 66759214
SOURCE_MODEL_PATH = RESOURCE_ROOT / '.tools' / 'audio' / MODEL_NAME
MODEL_PATH = DATA_ROOT / 'models' / MODEL_NAME if FROZEN or DATA_ROOT != RESOURCE_ROOT else SOURCE_MODEL_PATH
SAMPLE_RATE = 44100
N_FFT, HOP, DIM_F, DIM_T = 7680, 1024, 3072, 256
COMPENSATE = 1.009
ENGINE_VERSION = 'mdx-opencv-cpu-1'


def _installed_path():
    if not FROZEN and not MODEL_PATH.exists() and SOURCE_MODEL_PATH.is_file():
        return SOURCE_MODEL_PATH
    return MODEL_PATH


def _matches_digest(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest() == MODEL_SHA256


@lru_cache(maxsize=4)
def _check_digest(path, mtime_ns, ctime_ns, inode):
    # The stat identity makes ordinary status polling cheap after importing a model.
    return _matches_digest(path)


def _valid_model(path, verify):
    try:
        stat = path.stat()
        if stat.st_size != MODEL_BYTES:
            return False
        return _matches_digest(path) if verify else _check_digest(path, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino)
    except OSError:
        return False


def status(verify=False):
    runtime = all(importlib.util.find_spec(package) is not None for package in ('cv2', 'numpy'))
    model = _valid_model(_installed_path(), verify)
    return {
        'ready': runtime and model, 'runtime_installed': runtime, 'model_installed': model,
        'model': MODEL_NAME, 'device': 'CPU', 'model_url': MODEL_URL, 'model_path': str(MODEL_PATH),
        'setup_command': '请重新解压完整的免安装包。' if FROZEN else r'.\.venv\Scripts\python.exe -m pip install -r requirements-audio.txt',
    }


def require_model(verify=False):
    state = status(verify=verify)
    if not state['runtime_installed']:
        raise ValueError('缺少去人声运行组件。' + state['setup_command'])
    if not state['model_installed']:
        raise ValueError('去人声模型缺失或校验失败，请安装模型，或将官方下载的模型文件放到 ' + str(MODEL_PATH))
    return _installed_path()


def install_model(ctx):
    """Download verified weights to the user data directory without touching any existing model on failure."""
    state = status()
    if state['ready']:
        return state
    if not state['runtime_installed']:
        raise ValueError('缺少去人声运行组件。' + state['setup_command'])
    MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    ctx.update('连接模型下载站点', 0)
    request = urllib.request.Request(MODEL_URL, headers={'User-Agent': 'FenghuoClip'})
    digest = hashlib.sha256()
    size = 0
    partial = None
    try:
        with urllib.request.urlopen(request, timeout=20) as response, tempfile.NamedTemporaryFile(
            dir=MODEL_PATH.parent, prefix=MODEL_NAME + '.', suffix='.part', delete=False,
        ) as output:
            partial = Path(output.name)
            while True:
                ctx.check()
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MODEL_BYTES:
                    raise ValueError('下载的模型文件大小不符，请重新安装。')
                output.write(chunk)
                digest.update(chunk)
                ctx.update('下载去人声模型', 98 * size / MODEL_BYTES, f'{size / 1048576:.1f} / {MODEL_BYTES / 1048576:.1f} MiB')
        if size != MODEL_BYTES or digest.hexdigest() != MODEL_SHA256:
            raise ValueError('下载的模型文件不完整或校验失败，请重新安装。')
        ctx.check()
        os.replace(partial, MODEL_PATH)
    except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException) as exc:
        raise ValueError('下载去人声模型失败，请检查网络后重试，或将官方下载的模型放到 ' + str(MODEL_PATH)) from exc
    finally:
        if partial is not None:
            partial.unlink(missing_ok=True)
    return status()
