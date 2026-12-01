# -*- mode: python ; coding: utf-8 -*-
"""Windows x64, one-directory application; writable data stays outside this tree."""
from pathlib import Path
import json
import os
import ssl
from PyInstaller.utils.hooks import collect_all, copy_metadata

root = Path(SPECPATH)
config = json.loads((root / 'scripts' / 'windows-dependencies.json').read_text(encoding='utf-8'))['ffmpeg']
build_resources = Path(os.environ.get('VIDEOCUT_BUILD_RESOURCES', root / 'build'))
ffmpeg = root / '.tools' / 'ffmpeg' / config['directory']
datas = [
    (str(root / 'web'), 'web'),
    (str(root / 'scripts' / 'apply-update.ps1'), 'scripts'),
    (str(build_resources / 'licenses'), 'licenses'),
]
# Some Python distributions load a local distrust list in SSLContext.__new__.
# PyInstaller collects ssl.py but does not collect this companion resource.
tls_policy = Path(ssl.__file__).with_name('codex-rejected-cas.pem')
if tls_policy.is_file():
    datas.append((str(tls_policy), '.'))
for relative in config['files']:
    datas.append((str(ffmpeg / relative), str(Path('.tools/ffmpeg') / config['directory'] / Path(relative).parent)))
for package in ('pywebview', 'pythonnet', 'clr-loader'):
    datas += copy_metadata(package)
webview_datas, webview_binaries, webview_imports = collect_all('webview', filter_submodules=lambda name: not any(value in name for value in ('android', 'cocoa', 'gtk', 'qt', '__pyinstaller')))
datas += webview_datas
hiddenimports = webview_imports + [
    'webview.platforms.winforms', 'webview.platforms.edgechromium',
    'clr', 'pythonnet', 'clr_loader',
]
a = Analysis(
    [str(root / 'scripts' / 'desktop_entry.py')],
    pathex=[str(root)], binaries=webview_binaries, datas=datas,
    hiddenimports=hiddenimports, hookspath=[], hooksconfig={}, runtime_hooks=[],
    excludes=['cv2', 'numpy', 'onnxruntime', 'rapidocr_onnxruntime', 'tkinter', 'matplotlib', 'scipy', 'pytest', 'IPython', 'PyQt5', 'PyQt6', 'PySide2', 'PySide6'],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [], exclude_binaries=True, name='FenghuoClip',
    debug=False, bootloader_ignore_signals=False, strip=False, upx=False,
    console=False, disable_windowed_traceback=False, contents_directory='_internal',
    version=str(build_resources / 'windows-version.txt'),
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name='FenghuoClip')
