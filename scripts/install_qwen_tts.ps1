<#
.SYNOPSIS
    Portable GPU installer for Qwen3-TTS-12Hz-1.7B-VoiceDesign (Windows PowerShell).
    Creates an isolated Python 3.12 venv under <plugin_dir>\.models\qwen-tts\.venv
    and auto-installs GPU PyTorch (NVIDIA CUDA / AMD ROCm 7.2.1 / CPU fallback).
#>
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PluginDir = Split-Path -Parent $ScriptDir
$TargetDir = Join-Path $PluginDir ".models\qwen-tts"
$VenvDir   = Join-Path $TargetDir ".venv"
$VenvPy    = Join-Path $VenvDir "Scripts\python.exe"

Write-Host "=== Installing Qwen3-TTS Voice Design Runtime ===" -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path $TargetDir | Out-Null

$uv = Get-Command uv -ErrorAction SilentlyContinue
$pyLauncher = Get-Command py -ErrorAction SilentlyContinue

if (-not (Test-Path $VenvPy)) {
    Write-Host "Creating isolated Python 3.12 venv at $VenvDir ..." -ForegroundColor Cyan
    if ($uv) {
        & uv venv --python 3.12 --seed $VenvDir
    } elseif ($pyLauncher) {
        & py -3.12 -m venv $VenvDir
    } else {
        Write-Error "Neither 'uv' nor 'py -3.12' was found. Install uv (https://docs.astral.sh/uv/) or Python 3.12."
    }
}

$Constraints = Join-Path $TargetDir "torch_constraints.txt"
$FindLinksFile = Join-Path $TargetDir "torch_find_links.txt"
& (Join-Path $ScriptDir "_install_torch_gpu.ps1") -VenvPy $VenvPy -ConstraintsOut $Constraints -FindLinksOut $FindLinksFile

$extraArgs = @("-c", $Constraints)
$fl = (Get-Content $FindLinksFile -Raw).Trim()
if ($fl) { $extraArgs = @("-f", $fl) + $extraArgs }

Write-Host "Installing qwen-tts + soundfile..." -ForegroundColor Cyan
if ($uv) {
    & uv pip install --python $VenvPy @extraArgs qwen-tts soundfile
} else {
    & $VenvPy -m pip install @extraArgs qwen-tts soundfile
}
if ($LASTEXITCODE -ne 0) { throw "Failed to install qwen-tts" }

& $VenvPy -c "import torch, qwen_tts, soundfile; print('[OK] qwen-tts ready:', torch.__version__, 'cuda:', torch.cuda.is_available())"
