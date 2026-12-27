<#
.SYNOPSIS
    One-click installer / updater for Google Flow Story Studio (Windows PowerShell).
    Syncs the plugin into %USERPROFILE%\.gemini\config\plugins\google-flow-story-studio\
    and sets up an isolated Python .venv with edge-tts + checks ffmpeg.
#>
$ErrorActionPreference = "Stop"

$SourceDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$TargetDir = Join-Path $env:USERPROFILE ".gemini\config\plugins\google-flow-story-studio"

Write-Host "=== Installing Google Flow Story Studio ===" -ForegroundColor Cyan
Write-Host "Source: $SourceDir"
Write-Host "Target: $TargetDir"

New-Item -ItemType Directory -Force -Path $TargetDir | Out-Null

# Sync plugin contents (excluding .git and .venv so existing venv stays intact)
$ItemsToCopy = @("plugin.json", "README.md", "LICENSE", "assets", "agents", "rules", "skills", "scripts", "templates")
foreach ($item in $ItemsToCopy) {
    $src = Join-Path $SourceDir $item
    $dst = Join-Path $TargetDir $item
    if (Test-Path $src) {
        if (Test-Path $dst) { Remove-Item -Recurse -Force $dst }
        Copy-Item -Path $src -Destination $dst -Recurse -Force
    }
}
Write-Host "[OK] Plugin files synced to Antigravity global plugins directory." -ForegroundColor Green

# Check Python & set up isolated .venv with edge-tts
$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) {
    Write-Host "[WARN] Python 3.10+ not found on PATH. Install Python from https://python.org to use narration & export scripts." -ForegroundColor Yellow
} else {
    $venvPy = Join-Path $TargetDir ".venv\Scripts\python.exe"
    if (-not (Test-Path $venvPy)) {
        Write-Host "Creating isolated Python virtual environment (.venv)..." -ForegroundColor Cyan
        & python -m venv (Join-Path $TargetDir ".venv")
    }
    Write-Host "Installing/updating CPU PyTorch + full audio/media/GPU stack in plugin .venv..." -ForegroundColor Cyan
    & $venvPy -m pip install --quiet --upgrade torch --index-url https://download.pytorch.org/whl/cpu
    & $venvPy -m pip install --quiet --upgrade pillow faster-whisper kokoro-onnx soundfile edge-tts moderngl snac
    Write-Host "[OK] Python .venv ready (Pillow, faster-whisper, Kokoro-82M, Orpheus SNAC, edge-tts, moderngl GPU)." -ForegroundColor Green
}

# Check FFmpeg
$ff = Get-Command ffmpeg -ErrorAction SilentlyContinue
if ($ff) {
    Write-Host "[OK] FFmpeg found: $($ff.Source)" -ForegroundColor Green
} else {
    Write-Host "[WARN] FFmpeg not found on PATH. For YouTube MP4 export, install it with:" -ForegroundColor Yellow
    Write-Host "       winget install Gyan.FFmpeg" -ForegroundColor White
}

Write-Host ""
Write-Host "READY! Open any folder in Antigravity and type:" -ForegroundColor Green
Write-Host '  "Start a new Google Flow story project about ..."' -ForegroundColor White
