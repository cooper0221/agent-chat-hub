# Build the Windows desktop app with PyInstaller.
# Output: dist\AgentChatHub\AgentChatHub.exe
#
# Usage (PowerShell, from the repo folder):
#   .\build.ps1
#   .\build.ps1 -InstallDeps     # also pip-install requirements + PyInstaller first

param([switch]$InstallDeps)

$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
Set-Location $root

if ($InstallDeps) {
    python -m pip install -r requirements.txt pyinstaller
    if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
}

if (-not (Test-Path "$root\icon.ico")) {
    python make_icon.py
}

# Absolute paths: PyInstaller resolves --add-data relative to --specpath.
python -m PyInstaller --noconfirm --clean --windowed `
    --name AgentChatHub `
    --icon "$root\icon.ico" `
    --add-data "$root\hub_page.html;." `
    --add-data "$root\icon.ico;." `
    --hidden-import zstandard `
    --distpath "$root\dist" `
    --workpath "$root\build_out\work" `
    --specpath "$root\build_out" `
    app.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }

Write-Host ""
Write-Host "Done: $root\dist\AgentChatHub\AgentChatHub.exe"
