#!/usr/bin/env bash
# One-click installer / updater for Google Flow Story Studio (macOS / Linux)
set -euo pipefail

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_DIR="${HOME}/.gemini/config/plugins/google-flow-story-studio"

echo "=== Installing Google Flow Story Studio ==="
echo "Source: ${SOURCE_DIR}"
echo "Target: ${TARGET_DIR}"

mkdir -p "${TARGET_DIR}"

for item in plugin.json README.md LICENSE assets agents rules skills scripts templates; do
  if [ -e "${SOURCE_DIR}/${item}" ]; then
    rm -rf "${TARGET_DIR:?}/${item}"
    cp -R "${SOURCE_DIR}/${item}" "${TARGET_DIR}/${item}"
  fi
done
echo "[OK] Plugin files synced to Antigravity global plugins directory."

if command -v python3 >/dev/null 2>&1; then
  if [ ! -x "${TARGET_DIR}/.venv/bin/python" ]; then
    echo "Creating isolated Python virtual environment (.venv)..."
    python3 -m venv "${TARGET_DIR}/.venv"
  fi
  echo "Installing/updating CPU PyTorch + full audio/media/GPU stack in plugin .venv..."
  "${TARGET_DIR}/.venv/bin/python" -m pip install --quiet --upgrade torch --index-url https://download.pytorch.org/whl/cpu
  "${TARGET_DIR}/.venv/bin/python" -m pip install --quiet --upgrade pillow faster-whisper kokoro-onnx soundfile edge-tts moderngl snac
  echo "[OK] Python .venv ready (Pillow, faster-whisper, Kokoro-82M, Orpheus SNAC, edge-tts, moderngl GPU)."
else
  echo "[WARN] python3 not found on PATH. Install Python 3.10+ to use narration & export scripts."
fi

if command -v ffmpeg >/dev/null 2>&1; then
  echo "[OK] FFmpeg found: $(command -v ffmpeg)"
else
  echo "[WARN] FFmpeg not found on PATH. For YouTube MP4 export, install it with:"
  echo "       macOS: brew install ffmpeg"
  echo "       Linux: sudo apt install ffmpeg"
fi

echo ""
echo "READY! Open any folder in Antigravity and type:"
echo '  "Start a new Google Flow story project about ..."'
