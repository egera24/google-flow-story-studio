#!/usr/bin/env bash
# Portable GPU installer for Qwen3-TTS-12Hz-1.7B-VoiceDesign (macOS & Linux).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_DIR="$(dirname "$SCRIPT_DIR")"
TARGET_DIR="$PLUGIN_DIR/.models/qwen-tts"
VENV_DIR="$TARGET_DIR/.venv"
VENV_PY="$VENV_DIR/bin/python"

mkdir -p "$TARGET_DIR"

if [[ ! -x "$VENV_PY" ]]; then
  if command -v uv >/dev/null 2>&1; then
    uv venv --python 3.12 --seed "$VENV_DIR"
  else
    python3.12 -m venv "$VENV_DIR"
  fi
fi

CONSTRAINTS="$TARGET_DIR/torch_constraints.txt"
bash "$SCRIPT_DIR/_install_torch_gpu.sh" "$VENV_PY" "$CONSTRAINTS"

if command -v uv >/dev/null 2>&1; then
  uv pip install --python "$VENV_PY" -c "$CONSTRAINTS" qwen-tts soundfile
else
  "$VENV_PY" -m pip install -c "$CONSTRAINTS" qwen-tts soundfile
fi

"$VENV_PY" -c "import torch, qwen_tts, soundfile; print('[OK] qwen-tts ready:', torch.__version__, 'cuda:', torch.cuda.is_available())"
