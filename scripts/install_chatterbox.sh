#!/usr/bin/env bash
# Portable GPU installer for Chatterbox-Turbo (Resemble AI, MIT License) on macOS & Linux.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_DIR="$(dirname "$SCRIPT_DIR")"
TARGET_DIR="$PLUGIN_DIR/.models/chatterbox"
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

DEPS=(
  transformers diffusers "librosa==0.11.0" s3tokenizer conformer
  resemble-perth safetensors omegaconf pykakasi spacy-pkuseg
  soundfile einops scipy pyloudnorm
)

if command -v uv >/dev/null 2>&1; then
  uv pip install --python "$VENV_PY" --no-deps chatterbox-tts
  uv pip install --python "$VENV_PY" -c "$CONSTRAINTS" "${DEPS[@]}"
else
  "$VENV_PY" -m pip install --no-deps chatterbox-tts
  "$VENV_PY" -m pip install -c "$CONSTRAINTS" "${DEPS[@]}"
fi

"$VENV_PY" -c "import torch; from chatterbox.tts_turbo import ChatterboxTurboTTS; print('[OK] chatterbox-turbo ready:', torch.__version__, 'cuda:', torch.cuda.is_available())"
