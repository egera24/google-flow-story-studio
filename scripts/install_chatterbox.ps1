<#
.SYNOPSIS
    Portable GPU installer for Chatterbox-Turbo (Resemble AI, MIT License) on Windows.
    Creates an isolated Python 3.12 venv under <plugin_dir>\.models\chatterbox\.venv
    and auto-installs GPU PyTorch (NVIDIA CUDA / AMD ROCm 7.2.1 / CPU fallback) without
    letting chatterbox-tts's torchaudio==2.6.0 pin downgrade GPU PyTorch.
#>
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PluginDir = Split-Path -Parent $ScriptDir
$TargetDir = Join-Path $PluginDir ".models\chatterbox"
$VenvDir   = Join-Path $TargetDir ".venv"
$VenvPy    = Join-Path $VenvDir "Scripts\python.exe"

Write-Host "=== Installing Chatterbox-Turbo Expressive Voice Cloning Runtime ===" -ForegroundColor Cyan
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

$deps = @(
    "transformers", "diffusers", "librosa==0.11.0", "s3tokenizer", "conformer",
    "resemble-perth", "safetensors", "omegaconf", "pykakasi", "spacy-pkuseg",
    "soundfile", "einops", "scipy", "pyloudnorm"
)

Write-Host "Installing chatterbox-tts (--no-deps) + verified runtime dependencies..." -ForegroundColor Cyan
if ($uv) {
    & uv pip install --python $VenvPy --no-deps chatterbox-tts
    & uv pip install --python $VenvPy @extraArgs @deps
} else {
    & $VenvPy -m pip install --no-deps chatterbox-tts
    & $VenvPy -m pip install @extraArgs @deps
}
if ($LASTEXITCODE -ne 0) { throw "Failed to install chatterbox-tts dependencies" }

& $VenvPy -c "import torch; from chatterbox.tts_turbo import ChatterboxTurboTTS; print('[OK] chatterbox-turbo ready:', torch.__version__, 'cuda:', torch.cuda.is_available())"
