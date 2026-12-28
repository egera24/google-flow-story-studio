"""
Google Flow Story Studio — Persistent Chatterbox-Turbo Session Bridge
Manages the isolated Python 3.12 Chatterbox-Turbo loopback HTTP worker
(<plugin_dir>/.models/chatterbox/.venv) so the model loads ONCE per episode
onto GPU (CUDA / AMD ROCm / MPS / CPU) and releases 100% of VRAM on exit.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path


def get_chatterbox_paths(plugin_dir: Path | None = None) -> tuple[Path, Path, Path]:
    root = Path(plugin_dir).resolve() if plugin_dir else Path(__file__).resolve().parent.parent
    cb_dir = root / ".models" / "chatterbox"
    worker_py = root / "scripts" / "_chatterbox_worker.py"
    if os.name == "nt":
        venv_py = cb_dir / ".venv" / "Scripts" / "python.exe"
    else:
        venv_py = cb_dir / ".venv" / "bin" / "python"
    return cb_dir, worker_py, venv_py


def is_chatterbox_installed(plugin_dir: Path | None = None) -> bool:
    _, worker_py, venv_py = get_chatterbox_paths(plugin_dir)
    return worker_py.exists() and venv_py.exists()


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class ChatterboxLocalSession:
    """Starts _chatterbox_worker.py once on an ephemeral loopback port and stops it cleanly on exit."""

    def __init__(self, plugin_dir: Path | None = None, startup_timeout_s: int = 180):
        self.plugin_dir = Path(plugin_dir).resolve() if plugin_dir else Path(__file__).resolve().parent.parent
        self.startup_timeout_s = startup_timeout_s
        self.port: int | None = None
        self.proc: subprocess.Popen | None = None
        self._stderr_file = None
        self.device_name: str = "unknown"

    def __enter__(self) -> "ChatterboxLocalSession":
        cb_dir, worker_py, venv_py = get_chatterbox_paths(self.plugin_dir)
        if not venv_py.exists():
            installer = (
                self.plugin_dir / "scripts" / "install_chatterbox.ps1"
                if os.name == "nt"
                else self.plugin_dir / "scripts" / "install_chatterbox.sh"
            )
            hint = (
                f'powershell -ExecutionPolicy Bypass -File "{installer}"'
                if os.name == "nt"
                else f'bash "{installer}"'
            )
            raise RuntimeError(
                "Chatterbox-Turbo voice cloning runtime is not installed yet.\n"
                f"Expected isolated Python 3.12 venv under: {cb_dir}\n"
                f"Install it once with:\n  {hint}"
            )

        self.port = _find_free_port()
        env = os.environ.copy()
        env.setdefault("TORCH_ROCM_AOTRITON_ENABLE_EXPERIMENTAL", "1")
        print(f"Starting local Chatterbox-Turbo GPU worker on port {self.port}...")
        # Use a temp file (not subprocess.PIPE) so verbose MIOpen/ROCm stderr logs never deadlock the OS pipe buffer
        self._stderr_file = tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace")
        self.proc = subprocess.Popen(
            [str(venv_py), str(worker_py), "--port", str(self.port)],
            stdout=subprocess.DEVNULL,
            stderr=self._stderr_file,
            env=env,
        )

        deadline = time.time() + self.startup_timeout_s
        while time.time() < deadline:
            if self.proc.poll() is not None:
                err = ""
                if self._stderr_file is not None:
                    self._stderr_file.flush()
                    self._stderr_file.seek(0)
                    err = self._stderr_file.read()[-800:]
                self.__exit__(None, None, None)
                raise RuntimeError(f"Chatterbox-Turbo worker exited early (code {self.proc.returncode if self.proc else '?'}):\n{err}")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=2.0) as resp:
                    if resp.status == 200:
                        info = json.loads(resp.read().decode("utf-8"))
                        self.device_name = str(info.get("device_name", "unknown"))
                        print(f"  [OK] Chatterbox-Turbo ready on {self.device_name} (@ {info.get('sr', 24000)}Hz).")
                        return self
            except Exception:
                time.sleep(0.5)

        self.__exit__(None, None, None)
        raise RuntimeError(f"Timed out waiting {self.startup_timeout_s}s for Chatterbox-Turbo worker.")

    def synthesize(self, text: str, ref_audio: Path | str, out_wav: Path | str, timeout_s: int = 120) -> dict:
        if self.port is None:
            raise RuntimeError("ChatterboxLocalSession is not active (use as a context manager).")
        payload = json.dumps(
            {
                "text": text,
                "ref_audio": str(Path(ref_audio).resolve()),
                "out_wav": str(Path(out_wav).resolve()),
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/synthesize",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="ignore")
            raise RuntimeError(f"Chatterbox-Turbo HTTP {exc.code}: {body}") from exc
        if not data.get("ok"):
            raise RuntimeError(f"Chatterbox-Turbo synthesis failed: {data.get('error', 'unknown error')}")
        return data

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.port is not None:
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{self.port}/shutdown", data=b"{}", method="POST")
                urllib.request.urlopen(req, timeout=2.0).close()
            except Exception:
                pass
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self._stderr_file is not None:
            try:
                self._stderr_file.close()
            except Exception:
                pass
            self._stderr_file = None
        self.proc = None
        self.port = None
