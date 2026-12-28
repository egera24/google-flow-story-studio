"""
Google Flow Story Studio — Persistent Chatterbox-Turbo Loopback HTTP Worker
Runs inside <plugin_dir>/.models/chatterbox/.venv (Python 3.12).
Loads ChatterboxTurboTTS ONCE onto GPU (CUDA / AMD ROCm / Apple MPS / CPU),
serves /health, /synthesize, and /shutdown over 127.0.0.1:<port>, and exits
cleanly so 100% of GPU VRAM is released when the episode finishes.
"""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import re
import threading
import time
from pathlib import Path

os.environ.setdefault("TORCH_ROCM_AOTRITON_ENABLE_EXPERIMENTAL", "1")

import librosa
import numpy as np
import perth

if perth.PerthImplicitWatermarker is None:
    perth.PerthImplicitWatermarker = perth.DummyWatermarker

_orig_librosa_load = librosa.load


def _load_f32(*args, **kwargs):
    y, sr = _orig_librosa_load(*args, **kwargs)
    return np.asarray(y, dtype=np.float32), sr


librosa.load = _load_f32

import soundfile as sf
import torch

_orig_from_numpy = torch.from_numpy


def _from_numpy_f32(arr):
    if isinstance(arr, np.ndarray) and arr.dtype == np.float64:
        arr = arr.astype(np.float32)
    return _orig_from_numpy(arr)


torch.from_numpy = _from_numpy_f32

_orig_stft = torch.stft


def _stft_f32(inp, *args, **kwargs):
    if isinstance(inp, torch.Tensor) and inp.dtype == torch.float64:
        inp = inp.float()
    return _orig_stft(inp, *args, **kwargs)


torch.stft = _stft_f32

_orig_lstm_fwd = torch.nn.LSTM.forward


def _lstm_f32(self, inp, *args, **kwargs):
    if isinstance(inp, torch.Tensor) and inp.dtype == torch.float64:
        inp = inp.float()
    return _orig_lstm_fwd(self, inp, *args, **kwargs)


torch.nn.LSTM.forward = _lstm_f32

from chatterbox.tts_turbo import ChatterboxTurboTTS

# Map Orpheus angle-bracket emotion tags -> Chatterbox-Turbo bracket tags
TAG_MAP = {
    "gasp": "[gasp]",
    "sigh": "[sigh]",
    "chuckle": "[chuckle]",
    "laugh": "[laugh]",
    "groan": "[groan]",
    "sniffle": "[sniff]",
    "sniff": "[sniff]",
    "cough": "[cough]",
    "yawn": "[sigh]",
    "clear throat": "[clear throat]",
    "shush": "[shush]",
}

ANGLE_TAG_RE = re.compile(
    r"<\s*(gasp|sigh|chuckle|laugh|groan|sniffle|sniff|cough|yawn|clear throat|shush)\s*>",
    re.IGNORECASE,
)
INTRA_WORD_HYPHEN_RE = re.compile(r"(?<=[A-Za-z])-(?=[A-Za-z])")


def normalize_text_for_chatterbox(text: str) -> str:
    def _repl(m: re.Match) -> str:
        key = m.group(1).strip().lower()
        return TAG_MAP.get(key, "")

    out = ANGLE_TAG_RE.sub(_repl, text)
    # Remove intra-word hyphens (e.g. fresh-baked -> fresh baked) to prevent mid-word pauses
    out = INTRA_WORD_HYPHEN_RE.sub(" ", out)
    return re.sub(r"\s+", " ", out).strip()


def _trim_silence(
    samples: np.ndarray,
    sr: int = 24000,
    threshold_db: float = -42.0,
    pad_start_ms: int = 30,
    pad_end_ms: int = 140,
) -> np.ndarray:
    if samples.size < sr // 10:
        return samples
    frame_len = max(1, int(sr * 0.025))
    n_frames = samples.size // frame_len
    if n_frames < 2:
        return samples
    framed = samples[: n_frames * frame_len].reshape(n_frames, frame_len)
    rms = np.sqrt(np.mean(framed * framed, axis=1) + 1e-12)
    peak = float(np.max(rms))
    if peak < 1e-5:
        return samples
    thresh = max(10.0 ** (threshold_db / 20.0), peak * 0.015)
    active = np.where(rms >= thresh)[0]
    if active.size == 0:
        return samples
    start_sample = max(0, int(active[0] * frame_len - sr * (pad_start_ms / 1000.0)))
    end_sample = min(samples.size, int((active[-1] + 1) * frame_len + sr * (pad_end_ms / 1000.0)))
    return samples[start_sample:end_sample]


def _pick_device() -> str:
    if torch.cuda.is_available():
        return "cuda"
    if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()

    device = _pick_device()
    t0 = time.perf_counter()
    model = ChatterboxTurboTTS.from_pretrained(device=device)
    load_sec = time.perf_counter() - t0
    sr = int(model.sr)
    dev_name = torch.cuda.get_device_name(0) if device == "cuda" else device
    print(f"[chatterbox-worker] Ready on {dev_name} ({device}) in {load_sec:.2f}s @ {sr}Hz", flush=True)

    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def _send_json(self, code: int, payload: dict) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            if self.path == "/health":
                self._send_json(200, {"status": "ok", "device": device, "device_name": dev_name, "sr": sr})
            else:
                self._send_json(404, {"error": "not_found"})

        def do_POST(self):  # noqa: N802
            if self.path == "/shutdown":
                self._send_json(200, {"status": "shutting_down"})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return

            if self.path != "/synthesize":
                self._send_json(404, {"error": "not_found"})
                return

            try:
                length = int(self.headers.get("Content-Length", "0"))
                req_data = json.loads(self.rfile.read(length).decode("utf-8"))
                raw_text = str(req_data["text"])
                ref_audio = str(req_data["ref_audio"])
                out_wav = Path(req_data["out_wav"])

                if not Path(ref_audio).is_file():
                    self._send_json(400, {"ok": False, "error": f"Reference audio not found: {ref_audio}"})
                    return

                clean_text = normalize_text_for_chatterbox(raw_text)
                with lock:
                    ts = time.perf_counter()
                    wav = model.generate(text=clean_text, audio_prompt_path=ref_audio)
                    dt = time.perf_counter() - ts

                arr = wav.detach().cpu().numpy().astype(np.float32)
                if arr.ndim == 2:
                    arr = arr.squeeze(0) if arr.shape[0] == 1 else arr.mean(axis=0)
                arr = _trim_silence(arr, sr=sr)
                out_wav.parent.mkdir(parents=True, exist_ok=True)
                sf.write(str(out_wav), arr, sr, subtype="PCM_16")
                dur = float(len(arr) / sr)
                self._send_json(200, {"ok": True, "duration_sec": round(dur, 3), "gen_sec": round(dt, 3), "sr": sr})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    server = HTTPServer(("127.0.0.1", args.port), Handler)
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
