param([string]$Python = '', [switch]$SkipDownload)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $projectRoot
if (-not $Python) {
    $bundled = Join-Path $env:USERPROFILE '.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe'
    if (Test-Path -LiteralPath $bundled) { $Python = $bundled }
    elseif (Get-Command py -ErrorAction SilentlyContinue) { $Python = (& py -3.12 -c 'import sys;print(sys.executable)').Trim() }
    else { throw 'Please install Python 3.12 or pass -Python with its full path.' }
}
if (-not (Test-Path -LiteralPath '.venv\Scripts\python.exe')) {
    & $Python -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw 'Cannot create the virtual environment.' }
}
if (-not $SkipDownload) {
    & '.\.venv\Scripts\python.exe' scripts/download_tools.py
    if ($LASTEXITCODE -ne 0) { throw 'FFmpeg installation failed.' }
}
$checkTools = @'
import subprocess
from videocut.media import tool_path

for name in ('ffmpeg', 'ffprobe'):
    version = subprocess.check_output([tool_path(name), '-version'], text=True)
    print(version.splitlines()[0])
'@
& '.\.venv\Scripts\python.exe' -c $checkTools
if ($LASTEXITCODE -ne 0) { throw 'Tool verification failed.' }
Write-Host 'Environment ready. Run start.cmd.'
