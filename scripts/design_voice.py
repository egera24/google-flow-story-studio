"""
Google Flow Story Studio — Custom Character Voice Anchor Designer
Generates clean ~10s character voice anchors from plain-English descriptions using
Qwen3-TTS-12Hz-1.7B-VoiceDesign (in isolated .models/qwen-tts/.venv), lets the user
audition candidates, and locks the chosen .wav permanently into:
  - <project_dir>/assets/voice_anchors/<character>.wav (+ .meta.json)
  - <project_dir>/story_config.json -> audio.orpheusCast.<character>.voiceCloneRef

Or reverts any character back to their default Orpheus preset voice via --use-default.

Usage:
    # 1. Generate 2 candidate voice anchors for a character:
    python design_voice.py <project_dir> --character crumb --instruction "Elderly gravelly male..." --text "Lower your voice..." --variants 2

    # 2. Lock the winning candidate permanently into the project & story_config.json:
    python design_voice.py <project_dir> --character crumb --select assets/voice_anchors/candidates/crumb_v1.wav

    # 3. Revert a character back to their default Orpheus preset voice:
    python design_voice.py <project_dir> --character crumb --use-default
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


def _get_qwen_venv_py(plugin_dir: Path) -> Path:
    qdir = plugin_dir / ".models" / "qwen-tts"
    return qdir / ".venv" / "Scripts" / "python.exe" if os.name == "nt" else qdir / ".venv" / "bin" / "python"


_QWEN_RUNNER_CODE = r"""
import json, os, sys, time
from pathlib import Path

os.environ.setdefault("TORCH_ROCM_AOTRITON_ENABLE_EXPERIMENTAL", "1")

import numpy as np
import soundfile as sf
import torch
from qwen_tts import Qwen3TTSModel

req = json.loads(sys.argv[1])
out_dir = Path(req["out_dir"])
out_dir.mkdir(parents=True, exist_ok=True)

if torch.cuda.is_available():
    device_map = "cuda:0"
    dtype = torch.bfloat16
elif getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
    device_map = "mps"
    dtype = torch.float32
else:
    device_map = "cpu"
    dtype = torch.float32

t0 = time.perf_counter()
model = Qwen3TTSModel.from_pretrained(
    "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign",
    device_map=device_map,
    dtype=dtype,
    attn_implementation="sdpa",
)
print(f"Loaded Qwen3-TTS-12Hz-1.7B-VoiceDesign on {device_map} in {time.perf_counter() - t0:.2f}s", flush=True)

def trim_and_normalize(wav: np.ndarray, sr: int, max_sec: float) -> np.ndarray:
    wav = np.asarray(wav, dtype=np.float32).squeeze()
    frame = max(1, int(sr * 0.025))
    n_frames = wav.size // frame
    if n_frames >= 2:
        rms = np.sqrt(np.mean(wav[: n_frames * frame].reshape(n_frames, frame) ** 2, axis=1) + 1e-12)
        peak = float(np.max(rms))
        if peak > 1e-5:
            active = np.where(rms >= max(10 ** (-42.0 / 20.0), peak * 0.015))[0]
            if active.size > 0:
                s = max(0, int(active[0] * frame - sr * 0.03))
                e = min(wav.size, int((active[-1] + 1) * frame + sr * 0.12))
                wav = wav[s:e]
    max_samples = int(max_sec * sr)
    if max_samples > 0 and wav.size > max_samples:
        wav = wav[:max_samples]
        fade = min(int(sr * 0.05), wav.size)
        if fade > 0:
            wav[-fade:] *= np.linspace(1.0, 0.0, fade, dtype=np.float32)
    peak_val = float(np.max(np.abs(wav))) if wav.size else 0.0
    if peak_val > 1e-5:
        wav = wav * (0.891 / peak_val)  # -1.0 dBFS peak normalization
    return wav

results = []
for idx in range(1, int(req["variants"]) + 1):
    seed = int(req["seed"]) + idx - 1
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)
    ts = time.perf_counter()
    wavs, sr = model.generate_voice_design(
        text=req["text"],
        language=req.get("language", "English"),
        instruct=req["instruction"],
    )
    dt = time.perf_counter() - ts
    wav = trim_and_normalize(wavs[0], int(sr), float(req["max_sec"]))
    wav_path = out_dir / f"{req['character']}_v{idx}.wav"
    meta_path = out_dir / f"{req['character']}_v{idx}.meta.json"
    sf.write(str(wav_path), wav, int(sr), subtype="PCM_16")
    meta = {
        "character": req["character"],
        "model": "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign",
        "instruction": req["instruction"],
        "refText": req["text"],
        "language": req.get("language", "English"),
        "seed": seed,
        "sampleRate": int(sr),
        "durationSec": round(len(wav) / int(sr), 2),
        "createdAt": req["created_at"],
    }
    meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"  [OK] {wav_path.name} ({meta['durationSec']}s, seed={seed}) in {dt:.2f}s", flush=True)
    results.append(str(wav_path))
"""


def _update_story_config(project_dir: Path, character: str, rel_wav: str | None) -> None:
    cfg_path = project_dir / "story_config.json"
    if not cfg_path.exists():
        print(f"  [WARN] {cfg_path} not found; skipped config update.")
        return
    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    audio = cfg.setdefault("audio", {})
    audio["engine"] = "orpheus"
    cast = audio.setdefault("orpheusCast", {})
    key = character.strip().lower()
    prof = cast.setdefault(key, {"voice": "dan", "temperature": 0.6})

    if rel_wav:
        prof["voiceCloneRef"] = rel_wav.replace("\\", "/")
        prof.pop("tapeSpeed", None)
        print(f"  [CONFIG] Locked '{key}' -> voiceCloneRef='{prof['voiceCloneRef']}' (Chatterbox-Turbo 1-stage)")
    else:
        prof.pop("voiceCloneRef", None)
        print(f"  [CONFIG] Reverted '{key}' -> default Orpheus preset voice='{prof.get('voice', 'dan')}'")

    cfg_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Design or lock a custom character voice anchor")
    parser.add_argument("project_dir", help="Path to story project containing story_config.json")
    parser.add_argument("--character", required=True, help="Speaker ID in story_config.json (e.g. crumb, clara, steve)")
    parser.add_argument("--instruction", default="", help="Plain-English voice description for Qwen3-TTS VoiceDesign")
    parser.add_argument("--text", default="", help="Sample ~25-40 word spoken line (~9-11s clip)")
    parser.add_argument("--language", default="English", help="Spoken language (default: English)")
    parser.add_argument("--variants", type=int, default=2, help="Number of candidate clips to generate (default: 2)")
    parser.add_argument("--max-sec", type=float, default=10.5, help="Max duration in seconds (default: 10.5s, optimal for Chatterbox-Turbo)")
    parser.add_argument("--seed", type=int, default=42, help="Base RNG seed (default: 42)")
    parser.add_argument("--select", default="", help="Lock an existing candidate/external .wav as the permanent anchor")
    parser.add_argument("--use-default", action="store_true", help="Remove voiceCloneRef and revert speaker to default Orpheus voice")
    args = parser.parse_args()

    project_dir = Path(args.project_dir).resolve()
    char = re.sub(r"[^a-z0-9_]+", "_", args.character.strip().lower()).strip("_")
    if not char:
        print("[ERROR] Invalid --character name.")
        sys.exit(2)

    anchors_dir = project_dir / "assets" / "voice_anchors"
    anchors_dir.mkdir(parents=True, exist_ok=True)

    if args.use_default:
        _update_story_config(project_dir, char, None)
        return

    if args.select:
        src = Path(args.select)
        if not src.is_absolute():
            src = (project_dir / src).resolve()
        if not src.is_file():
            print(f"[ERROR] Selected audio file not found: {src}")
            sys.exit(2)
        dst = anchors_dir / f"{char}{src.suffix.lower()}"
        shutil.copy2(src, dst)
        src_meta = src.with_suffix(".meta.json")
        if src_meta.is_file():
            shutil.copy2(src_meta, anchors_dir / f"{char}.meta.json")
        rel = f"assets/voice_anchors/{dst.name}"
        print(f"[OK] Locked voice anchor: {dst}")
        _update_story_config(project_dir, char, rel)
        return

    if not args.instruction.strip() or not args.text.strip():
        print("[ERROR] Provide --instruction and --text to generate candidates (or --select / --use-default).")
        sys.exit(2)

    plugin_dir = Path(__file__).resolve().parent.parent
    qwen_py = _get_qwen_venv_py(plugin_dir)
    if not qwen_py.exists():
        installer = plugin_dir / "scripts" / ("install_qwen_tts.ps1" if os.name == "nt" else "install_qwen_tts.sh")
        hint = f'powershell -ExecutionPolicy Bypass -File "{installer}"' if os.name == "nt" else f'bash "{installer}"'
        print(f"[ERROR] Qwen3-TTS Voice Design runtime not installed.\nInstall once with:\n  {hint}")
        sys.exit(2)

    cand_dir = anchors_dir / "candidates"
    payload = {
        "character": char,
        "instruction": args.instruction.strip(),
        "text": args.text.strip(),
        "language": args.language,
        "variants": max(1, min(5, args.variants)),
        "max_sec": max(5.0, min(20.0, args.max_sec)),
        "seed": args.seed,
        "out_dir": str(cand_dir),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    proc = subprocess.run([str(qwen_py), "-c", _QWEN_RUNNER_CODE, json.dumps(payload)])
    if proc.returncode != 0:
        sys.exit(proc.returncode)

    print(f"\nCandidates saved under: {cand_dir}")
    print(f"Audition them, then lock your favorite with:")
    print(f'  python "{Path(__file__).resolve()}" "{project_dir}" --character {char} --select assets/voice_anchors/candidates/{char}_v1.wav')


import re  # noqa: E402

if __name__ == "__main__":
    main()
