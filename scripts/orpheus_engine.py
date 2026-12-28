"""
Google Flow Story Studio — Local Orpheus 3B Expressive TTS Engine (100% Offline, 0 Credits)
Uses llama-server (Vulkan GPU acceleration on AMD/NVIDIA/Intel) + SNAC 24kHz audio decoder.
Supports inline emotion tags: <gasp>, <sigh>, <chuckle>, <laugh>, <groan>, <sniffle>, <cough>, <yawn>.
Voices: tara, leah, jess, mia, zoe (female), leo, dan, zac (male).
"""

from __future__ import annotations

import json
import platform
import re
import shutil
import socket
import subprocess
import time
import urllib.request
import zipfile
from pathlib import Path

ORPHEUS_GGUF_URL = (
    "https://huggingface.co/isaiahbjork/orpheus-3b-0.1-ft-Q4_K_M-GGUF/"
    "resolve/main/orpheus-3b-0.1-ft-q4_k_m.gguf"
)
ORPHEUS_GGUF_NAME = "orpheus-3b-0.1-ft-q4_k_m.gguf"
LLAMA_RELEASES_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=15"
DEFAULT_PORT = 5006

CUSTOM_TOKEN_RE = re.compile(r"<custom_token_(\d+)>")
INTRA_WORD_HYPHEN_RE = re.compile(r"(?<=[A-Za-z])-(?=[A-Za-z])")


def ensure_llama_server(orpheus_dir: Path) -> Path:
    """Finds llama-server on PATH or downloads the official Vulkan binary into orpheus_dir/llama-bin/."""
    bin_dir = orpheus_dir / "llama-bin"
    exe_name = "llama-server.exe" if platform.system().lower().startswith("win") else "llama-server"
    for p in bin_dir.rglob(exe_name):
        if p.is_file():
            return p

    on_path = shutil.which("llama-server")
    if on_path:
        return Path(on_path)

    bin_dir.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(LLAMA_RELEASES_API, headers={"User-Agent": "google-flow-story-studio"})
    rels = json.loads(urllib.request.urlopen(req, timeout=20).read().decode("utf-8"))

    sys_name = platform.system().lower()
    if sys_name.startswith("win"):
        match_key = "win-vulkan-x64"
    elif "darwin" in sys_name:
        match_key = "macos-arm64"
    else:
        match_key = "ubuntu-vulkan-x64"

    zip_url = None
    for rel in rels:
        for asset in rel.get("assets", []):
            name = asset["name"].lower()
            if match_key in name and name.endswith(".zip"):
                zip_url = asset["browser_download_url"]
                break
        if zip_url:
            break

    if not zip_url:
        raise RuntimeError(f"Could not find llama.cpp release matching '{match_key}'. Install llama-server manually.")

    zip_path = bin_dir / "llama_vulkan.zip"
    print(f"Downloading official llama.cpp Vulkan backend ({match_key}) — one-time download...")
    urllib.request.urlretrieve(zip_url, str(zip_path))
    with zipfile.ZipFile(zip_path, "r") as zf:
        zf.extractall(bin_dir)
    zip_path.unlink(missing_ok=True)

    for p in bin_dir.rglob(exe_name):
        if p.is_file():
            print(f"  [OK] llama-server ready: {p}")
            return p
    raise RuntimeError("llama-server executable not found after extracting zip.")


def ensure_orpheus_gguf(orpheus_dir: Path) -> Path:
    orpheus_dir.mkdir(parents=True, exist_ok=True)
    gguf_path = orpheus_dir / ORPHEUS_GGUF_NAME
    if gguf_path.exists() and gguf_path.stat().st_size > 1_500_000_000:
        return gguf_path
    print(f"Downloading Orpheus 3B Q4_K_M GGUF (~2.2 GB) — one-time download...")
    tmp = gguf_path.with_suffix(".gguf.part")
    urllib.request.urlretrieve(ORPHEUS_GGUF_URL, str(tmp))
    tmp.replace(gguf_path)
    print(f"  [OK] Saved {gguf_path} ({gguf_path.stat().st_size / (1024**3):.2f} GB)")
    return gguf_path


def _server_healthy(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1.5) as r:
            return r.status == 200
    except Exception:
        return False


def _is_orpheus_server(port: int) -> bool:
    """Returns True only if the healthy server on `port` is actually serving an Orpheus model."""
    if not _server_healthy(port):
        return False
    for endpoint in ("/v1/models", "/props"):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{endpoint}", timeout=1.5) as r:
                body = r.read().decode("utf-8", errors="ignore").lower()
                if "orpheus" in body:
                    return True
        except Exception:
            continue
    return False


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _trim_silence(samples, sr: int = 24000, threshold_db: float = -42.0, pad_start_ms: int = 30, pad_end_ms: int = 140):
    """Trim dead leading/trailing silence while keeping natural breath/decay padding."""
    import numpy as np

    if samples.size < sr // 10:
        return samples
    frame_len = max(1, int(sr * 0.025))  # 25ms windows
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


def decode_orpheus_token_frames(raw: str) -> tuple[list[int], list[int], list[int]]:
    """
    Converts Orpheus <custom_token_N> output into aligned SNAC (l0, l1, l2) code lists.
    Groups tokens into 7-token frames BEFORE range validation so a single out-of-range
    glitched token drops only its own 7-token frame instead of shifting all subsequent
    frames across SNAC hierarchy levels.
    """
    token_nums = [int(m.group(1)) for m in CUSTOM_TOKEN_RE.finditer(raw) if int(m.group(1)) >= 10]
    l0: list[int] = []
    l1: list[int] = []
    l2: list[int] = []
    for base in range(0, (len(token_nums) // 7) * 7, 7):
        frame = [token_nums[base + slot] - 10 - (slot * 4096) for slot in range(7)]
        if all(0 <= c < 4096 for c in frame):
            l0.append(frame[0])
            l1.append(frame[1])
            l2.append(frame[2])
            l2.append(frame[3])
            l1.append(frame[4])
            l2.append(frame[5])
            l2.append(frame[6])
    return l0, l1, l2


class OrpheusLocalSession:
    """Manages llama-server (Vulkan GPU) + SNAC (CPU) lifecycle cleanly so VRAM is freed on exit."""

    def __init__(self, models_root: Path, port: int = DEFAULT_PORT, allow_reuse: bool = True):
        self.orpheus_dir = models_root / "orpheus"
        self.port = port
        self.allow_reuse = allow_reuse
        self.proc: subprocess.Popen | None = None
        self.snac_model = None

    def __enter__(self) -> "OrpheusLocalSession":
        # Load SNAC decoder on CPU (with PyTorch 2.16+ jit.script shim)
        import torch

        if not hasattr(torch.jit, "script"):
            torch.jit.script = lambda fn, *a, **kw: fn
        from snac import SNAC

        self.snac_model = SNAC.from_pretrained("hubertsiuzdak/snac_24khz").eval().to("cpu")

        reuse_existing = self.allow_reuse and _is_orpheus_server(self.port)
        if not reuse_existing:
            if _server_healthy(self.port):
                # Another service (or external server when we need strict VRAM release) holds self.port
                self.port = _find_free_port()
            server_exe = ensure_llama_server(self.orpheus_dir)
            gguf_path = ensure_orpheus_gguf(self.orpheus_dir)
            print(f"Starting local Orpheus 3B Vulkan server on port {self.port}...")
            self.proc = subprocess.Popen(
                [
                    str(server_exe),
                    "-m", str(gguf_path),
                    "-ngl", "99",
                    "-c", "4096",
                    "--host", "127.0.0.1",
                    "--port", str(self.port),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            for _ in range(90):
                if _server_healthy(self.port):
                    print("  [OK] Orpheus 3B Vulkan server ready.")
                    break
                if self.proc.poll() is not None:
                    raise RuntimeError(f"llama-server exited early with code {self.proc.returncode}")
                time.sleep(0.5)
            else:
                raise RuntimeError("Timed out waiting for Orpheus llama-server to start.")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def synthesize(
        self,
        text: str,
        voice: str = "dan",
        temperature: float = 0.6,
        top_p: float = 0.9,
        repeat_penalty: float = 1.1,
        max_tokens: int = 1600,
    ):
        """Returns (numpy_float32_audio, 24000) for a single line of expressive text."""
        import numpy as np
        import torch

        clean_text = INTRA_WORD_HYPHEN_RE.sub(" ", text.strip())
        # Scale max_tokens to text length (~84 tokens/sec of audio; generous 2.5x headroom + 400 tokens)
        est_max = max(500, min(max_tokens, int(len(clean_text) * 14 + 400)))
        # Official Orpheus 3B turn template: <|eot_id|> closes text turn so model emits <custom_token_2> cleanly
        prompt = f"<custom_token_3>{voice}: {clean_text}<|eot_id|><custom_token_4><custom_token_5><custom_token_1>"

        raw = ""
        for attempt in range(2):
            cur_temp = temperature if attempt == 0 else max(0.40, temperature - 0.12)
            cur_rep = repeat_penalty if attempt == 0 else max(1.15, repeat_penalty + 0.05)
            payload = json.dumps(
                {
                    "prompt": prompt,
                    "temperature": cur_temp,
                    "top_p": top_p,
                    "repeat_penalty": cur_rep,
                    "n_predict": est_max,
                    "stop": ["<custom_token_2>", "<|eot_id|>"],
                }
            ).encode("utf-8")

            req = urllib.request.Request(
                f"http://127.0.0.1:{self.port}/completion",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = json.loads(resp.read().decode("utf-8"))

            raw = data.get("content", "")
            # llama-server uses stop_type == "limit" when n_predict is reached without a stop token
            if data.get("stop_type") != "limit":
                break

        # Filter out control tokens (< 10) and decode strictly aligned 7-token SNAC frames
        l0, l1, l2 = decode_orpheus_token_frames(raw)
        if len(l0) < 2:
            raise RuntimeError(f"Orpheus produced too few audio frames ({len(l0)}) for text: {clean_text[:60]}")

        with torch.inference_mode():
            t_codes = [
                torch.tensor([l0], dtype=torch.int32),
                torch.tensor([l1], dtype=torch.int32),
                torch.tensor([l2], dtype=torch.int32),
            ]
            audio = self.snac_model.decode(t_codes)
            samples = audio.squeeze().cpu().numpy().astype(np.float32)

        samples = _trim_silence(samples, sr=24000)
        return samples, 24000
