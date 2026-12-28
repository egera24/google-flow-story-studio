#!/usr/bin/env bash
# Shared portable GPU PyTorch installer for Linux & macOS (CUDA / ROCm / MPS / CPU).
set -euo pipefail

VENV_PY="$1"
CONSTRAINTS_OUT="${2:-}"

install_pkgs() {
  if command -v uv >/dev/null 2>&1; then
    uv pip install --python "$VENV_PY" "$@"
  else
    "$VENV_PY" -m pip install "$@"
  fi
}

OS="$(uname -s)"
BACKEND="cpu"

if [[ "$OS" == "Darwin" ]]; then
  BACKEND="mps"
elif command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi >/dev/null 2>&1; then
  BACKEND="cuda"
elif [[ -e /dev/kfd ]] || command -v rocminfo >/dev/null 2>&1; then
  BACKEND="rocm"
fi

echo "Detected PyTorch backend: $BACKEND ($OS)"

case "$BACKEND" in
  cuda)
    install_pkgs --index-url https://download.pytorch.org/whl/cu128 torch torchvision torchaudio
    ;;
  rocm)
    install_pkgs --index-url https://download.pytorch.org/whl/rocm6.4 torch torchvision torchaudio
    ;;
  *)
    install_pkgs torch torchvision torchaudio
    ;;
esac

if [[ -n "$CONSTRAINTS_OUT" ]]; then
  "$VENV_PY" -c "import torch, torchvision, torchaudio; print(f'torch=={torch.__version__}\ntorchvision=={torchvision.__version__}\ntorchaudio=={torchaudio.__version__}')" > "$CONSTRAINTS_OUT"
fi

"$VENV_PY" -c "import torch; print('[VERIFY] torch:', torch.__version__, 'cuda:', torch.cuda.is_available(), 'mps:', getattr(torch.backends, 'mps', None) and torch.backends.mps.is_available())"
