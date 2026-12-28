"""
Google Flow Story Studio — Optional Zero-Shot Voice Cloning Bridge (Seed-VC)
Invokes <plugin_dir>/.models/seed-vc/inference.py using its isolated Python 3.12
virtual environment so Seed-VC dependencies never conflict with the plugin's
main Python .venv.

Not loaded unless a character in story_config.json configures "voiceCloneRef".
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path


def get_seedvc_paths(plugin_dir: Path | None = None) -> tuple[Path, Path, Path]:
    root = Path(plugin_dir).resolve() if plugin_dir else Path(__file__).resolve().parent.parent
    seedvc_dir = root / ".models" / "seed-vc"
    inference_py = seedvc_dir / "inference.py"
    if os.name == "nt":
        venv_py = seedvc_dir / ".venv" / "Scripts" / "python.exe"
    else:
        venv_py = seedvc_dir / ".venv" / "bin" / "python"
    return seedvc_dir, inference_py, venv_py


def is_seedvc_installed(plugin_dir: Path | None = None) -> bool:
    _, inference_py, venv_py = get_seedvc_paths(plugin_dir)
    return inference_py.exists() and venv_py.exists()


def convert_voice(
    source_wav: Path | str,
    target_ref_wav: Path | str,
    out_wav: Path | str,
    diffusion_steps: int = 25,
    f0_condition: bool = False,
    plugin_dir: Path | None = None,
) -> Path:
    """
    Convert an expressive TTS WAV (e.g. Orpheus 3B) to match the timbre of target_ref_wav
    via Seed-VC running in its isolated Python 3.12 environment.
    """
    root = Path(plugin_dir).resolve() if plugin_dir else Path(__file__).resolve().parent.parent
    seedvc_dir, inference_py, venv_py = get_seedvc_paths(root)
    installer = root / "scripts" / "install_seedvc.ps1"

    if not inference_py.exists() or not venv_py.exists():
        raise RuntimeError(
            "Seed-VC zero-shot voice cloning is not installed yet.\n"
            f"Expected repo & Python 3.12 venv under: {seedvc_dir}\n"
            f"Install it once with:\n"
            f'  powershell -ExecutionPolicy Bypass -File "{installer}"'
        )

    src = Path(source_wav).resolve()
    ref = Path(target_ref_wav).resolve()
    dst = Path(out_wav).resolve()

    if not src.exists():
        raise FileNotFoundError(f"Seed-VC source WAV not found: {src}")
    if not ref.exists():
        raise FileNotFoundError(f"Seed-VC target reference audio not found: {ref}")

    steps = max(1, int(diffusion_steps))

    with tempfile.TemporaryDirectory(prefix="seedvc_out_") as tmp_out_str:
        tmp_out = Path(tmp_out_str)
        cmd = [
            str(venv_py),
            str(inference_py),
            "--source",
            str(src),
            "--target",
            str(ref),
            "--output",
            str(tmp_out),
            "--diffusion-steps",
            str(steps),
            "--length-adjust",
            "1.0",
            "--inference-cfg-rate",
            "0.7",
            "--f0-condition",
            "True" if f0_condition else "False",
        ]
        proc = subprocess.run(
            cmd,
            cwd=str(seedvc_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if proc.returncode != 0:
            err_tail = (proc.stderr or proc.stdout or "").strip()[-800:]
            raise RuntimeError(f"Seed-VC inference failed (exit {proc.returncode}):\n{err_tail}")

        wavs = sorted(tmp_out.glob("*.wav"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not wavs:
            raise RuntimeError(f"Seed-VC completed without producing a .wav file in {tmp_out}")

        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(wavs[0], dst)

    return dst
