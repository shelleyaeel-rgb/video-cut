"""Install verified FFmpeg tools in the source checkout."""
from __future__ import annotations
import hashlib
import shutil
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOWNLOADS = ROOT / 'work' / 'downloads'

def download(url, dest, expected):
    if dest.is_file():
        with dest.open('rb') as f:
            if hashlib.file_digest(f, 'sha256').hexdigest() == expected.lower():
                return expected.lower()
    temporary = dest.with_suffix(dest.suffix+'.part')
    with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'LocalVideoCut-setup'}), timeout=60) as response, temporary.open('wb') as output:
        shutil.copyfileobj(response, output, length=256*1024)
    with temporary.open('rb') as f:
        actual = hashlib.file_digest(f, 'sha256').hexdigest()
    if actual != expected.lower():
        raise RuntimeError('SHA-256 mismatch: '+dest.name)
    temporary.replace(dest)
    return actual

if __name__ == '__main__':
    sys.path.insert(0, str(ROOT))
    from scripts.build_windows import ensure_resources
    print(f'Verified FFmpeg tools in {ensure_resources()}')
