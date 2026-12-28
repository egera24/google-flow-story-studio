<#
.SYNOPSIS
    Optional installer for Seed-VC zero-shot voice cloning (Windows PowerShell).
    Clones https://github.com/Plachtaa/seed-vc.git into <plugin_dir>\.models\seed-vc
    and creates an isolated Python 3.12 virtual environment so it never conflicts
    with the plugin's main Python 3.14 .venv.
#>
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PluginDir = Split-Path -Parent $ScriptDir
$ModelsDir = Join-Path $PluginDir ".models"
$SeedVcDir = Join-Path $ModelsDir "seed-vc"
$VenvDir   = Join-Path $SeedVcDir ".venv"
$VenvPy    = Join-Path $VenvDir "Scripts\python.exe"

Write-Host "=== Installing Optional Seed-VC Voice Cloning Runtime ===" -ForegroundColor Cyan
Write-Host "Target: $SeedVcDir"

$git = Get-Command git -ErrorAction SilentlyContinue
if (-not $git) {
    Write-Error "git is required to clone Seed-VC. Install Git for Windows and retry."
}

New-Item -ItemType Directory -Force -Path $ModelsDir | Out-Null

if (-not (Test-Path (Join-Path $SeedVcDir "inference.py"))) {
    Write-Host "Cloning https://github.com/Plachtaa/seed-vc.git ..." -ForegroundColor Cyan
    & git clone https://github.com/Plachtaa/seed-vc.git $SeedVcDir
} else {
    Write-Host "[OK] Seed-VC repository already present at $SeedVcDir" -ForegroundColor Green
}

$uv = Get-Command uv -ErrorAction SilentlyContinue
$pyLauncher = Get-Command py -ErrorAction SilentlyContinue

if (-not (Test-Path $VenvPy)) {
    Write-Host "Creating isolated Python 3.12 virtual environment at $VenvDir ..." -ForegroundColor Cyan
    if ($uv) {
        & uv venv --python 3.12 --seed $VenvDir
    } elseif ($pyLauncher) {
        & py -3.12 -m venv $VenvDir
    } else {
        Write-Error "Neither 'uv' nor 'py -3.12' was found. Install uv (https://docs.astral.sh/uv/) or Python 3.12 and retry."
    }
}

if (-not (Test-Path $VenvPy)) {
    Write-Error "Failed to create Python 3.12 virtual environment at $VenvDir"
}

Write-Host "Installing PyTorch + Seed-VC requirements into isolated Python 3.12 venv..." -ForegroundColor Cyan
$ReqFile = Join-Path $SeedVcDir "requirements.txt"

if ($uv) {
    & uv pip install --python $VenvPy torch torchaudio
    if (Test-Path $ReqFile) {
        & uv pip install --python $VenvPy -r $ReqFile
    }
} else {
    & $VenvPy -m pip install --upgrade pip
    & $VenvPy -m pip install torch torchaudio
    if (Test-Path $ReqFile) {
        & $VenvPy -m pip install -r $ReqFile
    }
}

Write-Host ""
Write-Host "[OK] Seed-VC is ready!" -ForegroundColor Green
Write-Host "Configure any speaker in story_config.json with:" -ForegroundColor White
Write-Host '  "voiceCloneRef": "assets/voice_anchors/<char>.wav", "voiceCloneSteps": 25' -ForegroundColor White
