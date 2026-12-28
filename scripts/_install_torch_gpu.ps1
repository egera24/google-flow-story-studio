<#
.SYNOPSIS
    Shared portable GPU PyTorch installer for Windows (NVIDIA CUDA / AMD ROCm 7.2.1 / CPU fallback).
    Auto-detects GPU hardware, installs the best matching torch/torchvision/torchaudio wheels into
    the target Python 3.12 venv, verifies GPU availability, and optionally writes a constraints file
    so downstream package installs cannot overwrite GPU PyTorch.
#>
param(
    [Parameter(Mandatory = $true)]
    [string]$VenvPy,
    [string]$ConstraintsOut = "",
    [string]$FindLinksOut = ""
)

$ErrorActionPreference = "Stop"

$uv = Get-Command uv -ErrorAction SilentlyContinue

function Invoke-PipInstall {
    param([string[]]$PipArgs)
    if ($uv) {
        & uv pip install --python $VenvPy @PipArgs
    } else {
        & $VenvPy -m pip install @PipArgs
    }
    if ($LASTEXITCODE -ne 0) {
        throw "Package installation failed (exit $LASTEXITCODE)"
    }
}

# 1. Detect GPU vendor
$backend = "cpu"
$gpuName = "CPU"

$nvsmi = Get-Command nvidia-smi -ErrorAction SilentlyContinue
if ($nvsmi) {
    try {
        $nvOut = & nvidia-smi --query-gpu=name --format=csv,noheader 2>$null
        if ($LASTEXITCODE -eq 0 -and $nvOut) {
            $backend = "cuda"
            $gpuName = ($nvOut | Select-Object -First 1).Trim()
        }
    } catch {}
}

if ($backend -eq "cpu") {
    try {
        $gpus = Get-CimInstance Win32_VideoController -ErrorAction Stop | Where-Object { $_.Name -like "*Radeon*" }
        foreach ($g in $gpus) {
            if ($g.Name -match "RX\s*(7\d{3}|9\d{3})|PRO\s*W7\d{3}|Radeon\s*8060S|Radeon\s*8050S") {
                $backend = "rocm"
                $gpuName = $g.Name
                break
            }
        }
    } catch {
        Write-Host "[WARN] Could not query Win32_VideoController; falling back to CPU PyTorch." -ForegroundColor Yellow
    }
}

Write-Host "Detected PyTorch backend: $backend ($gpuName)" -ForegroundColor Cyan

$findLinks = ""
if ($backend -eq "cuda") {
    Invoke-PipInstall @("--index-url", "https://download.pytorch.org/whl/cu128", "torch", "torchvision", "torchaudio")
} elseif ($backend -eq "rocm") {
    $findLinks = "https://repo.radeon.com/rocm/windows/rocm-rel-7.2.1/"
    Write-Host "Installing native Windows AMD ROCm 7.2.1 PyTorch wheels (requires Win11 + Adrenalin 26.2.2+)..." -ForegroundColor Cyan
    Invoke-PipInstall @("-f", $findLinks, "torch==2.9.1+rocm7.2.1", "torchvision==0.24.1+rocm7.2.1", "torchaudio==2.9.1+rocm7.2.1")
} else {
    Write-Host "No supported NVIDIA CUDA or AMD RDNA3/4 GPU detected; installing CPU PyTorch." -ForegroundColor Yellow
    Invoke-PipInstall @("torch", "torchvision", "torchaudio")
}

# Verify installation and capture exact installed versions for constraints protection
$verifyCode = @"
import torch, torchvision, torchaudio
print(f'torch=={torch.__version__}')
print(f'torchvision=={torchvision.__version__}')
print(f'torchaudio=={torchaudio.__version__}')
print(f'__META__ cuda={torch.cuda.is_available()} hip={getattr(torch.version, "hip", None)}')
"@
$outLines = & $VenvPy -c $verifyCode
if ($LASTEXITCODE -ne 0) {
    throw "PyTorch verification failed."
}

$pins = @()
foreach ($line in $outLines) {
    if ($line -like "__META__*") {
        Write-Host "  [VERIFY] $line" -ForegroundColor Green
    } else {
        $pins += $line
    }
}

if ($ConstraintsOut) {
    $pins | Set-Content -Encoding UTF8 $ConstraintsOut
}
if ($FindLinksOut) {
    $findLinks | Set-Content -Encoding UTF8 $FindLinksOut
}
