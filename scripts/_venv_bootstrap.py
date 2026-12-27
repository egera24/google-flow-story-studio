"""
Google Flow Story Studio — Shared Plugin .venv Auto-Bootstrap Helper
If a script is invoked with system Python instead of the plugin's bundled .venv,
re-execs seamlessly under <plugin_dir>/.venv so moderngl, pillow, faster-whisper,
kokoro-onnx, and snac are always available.
"""

from __future__ import annotations

import os
import platform
import sys
from pathlib import Path


def ensure_plugin_venv() -> None:
    if os.environ.get("FLOW_STUDIO_SKIP_VENV_REEXEC") == "1":
        return
    plugin_dir = Path(__file__).resolve().parent.parent
    venv_dir = plugin_dir / ".venv"
    if platform.system().lower().startswith("win"):
        venv_py = venv_dir / "Scripts" / "python.exe"
    else:
        venv_py = venv_dir / "bin" / "python"

    if not venv_py.exists():
        return

    try:
        if Path(sys.prefix).resolve() == venv_dir.resolve():
            return
    except Exception:
        return

    os.environ["FLOW_STUDIO_SKIP_VENV_REEXEC"] = "1"
    os.execv(str(venv_py), [str(venv_py), *sys.argv])
