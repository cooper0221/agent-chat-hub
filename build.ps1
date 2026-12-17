# Build the Windows desktop app with PyInstaller.
# Output: dist\AgentChatHub\AgentChatHub.exe          (folder build, starts fastest)
#         dist\AgentChatHub.exe                       (with -OneFile: a single portable exe)
#
# Usage (PowerShell, from the repo folder):
#   .\build.ps1
#   .\build.ps1 -OneFile         # single-file exe (unpacks to a temp folder on each start)
#   .\build.ps1 -InstallDeps     # also pip-install requirements + PyInstaller first

param([switch]$InstallDeps, [switch]$OneFile)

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
$mode = if ($OneFile) { "--onefile" } else { "--onedir" }
python -m PyInstaller --noconfirm --clean --windowed $mode `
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
if ($OneFile) { Write-Host "Done: $root\dist\AgentChatHub.exe" }
else { Write-Host "Done: $root\dist\AgentChatHub\AgentChatHub.exe" }
