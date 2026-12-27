#!/usr/bin/env bash
set -euo pipefail

# One-time Linux/Colab dependency installer. Safe to rerun.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="${PYTHON_BIN:-python3}"

if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "Python 3 was not found. Install Python 3 or set PYTHON_BIN."
  exit 2
fi

if command -v apt-get >/dev/null 2>&1; then
  apt_prefix=()
  if [[ "$(id -u)" != "0" ]]; then
    command -v sudo >/dev/null 2>&1 || { echo "sudo is required for apt-get."; exit 2; }
    apt_prefix=(sudo)
  fi
  echo "Checking FFmpeg, HEVC decoder, and OpenCL loader packages..."
  # Some Colab images contain an optional r2u source entry that emits a
  # harmless 'main/source/Sources' warning. It must not block installation.
  "${apt_prefix[@]}" apt-get update -qq || true
  "${apt_prefix[@]}" apt-get install -y -qq ffmpeg libde265-0 libde265-dev ocl-icd-libopencl1 clinfo >/dev/null
else
  echo "apt-get not found. Install ffmpeg, libde265, and an OpenCL loader with your distro package manager."
fi

echo "Checking Python packages..."
"$PYTHON_BIN" -m pip install --upgrade pip >/dev/null 2>&1 || true
"$PYTHON_BIN" -m pip install -q numpy

if command -v nvidia-smi >/dev/null 2>&1; then
  echo "NVIDIA GPU detected:"
  nvidia-smi --query-gpu=name,driver_version --format=csv,noheader || true
else
  echo "No NVIDIA GPU exposed. The repair runner will use CPU/OpenCL fallback."
fi

"$PYTHON_BIN" -m py_compile "$SCRIPT_DIR"/app/*.py
echo "Checking the native HEVC decoder library..."
PYTHONPATH="$SCRIPT_DIR/app${PYTHONPATH:+:$PYTHONPATH}" "$PYTHON_BIN" -c 'import engine; engine.load_library("de265"); print("Native libde265 loaded")'
echo "FTP Repair Studio dependencies are ready. Run: bash run.sh"
