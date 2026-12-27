#!/usr/bin/env bash
set -euo pipefail

# Google Colab and Linux VM launcher for the same headless repair engine.
# Run with: bash run.sh

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="${PYTHON_BIN:-python3}"

if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "Python was not found. Set PYTHON_BIN to a Python 3 executable."
  exit 2
fi

install_linux_dependencies() {
  [[ "${INSTALL_DEPS:-1}" == "1" ]] || return 0
  command -v apt-get >/dev/null 2>&1 || return 0
  local apt_prefix=()
  if [[ "$(id -u)" != "0" ]]; then
    command -v sudo >/dev/null 2>&1 || return 0
    apt_prefix=(sudo)
  fi
  echo "Installing or checking FFmpeg and native decoder libraries..."
  # Colab images may contain an optional r2u source entry that emits a
  # harmless source-index warning. Continue because binary package indexes
  # are still usable.
  "${apt_prefix[@]}" apt-get update -qq || true
  "${apt_prefix[@]}" apt-get install -y -qq ffmpeg libde265-0 libde265-dev ocl-icd-libopencl1 >/dev/null
}

install_python_dependencies() {
  if ! "$PYTHON_BIN" -c 'import numpy' >/dev/null 2>&1; then
    echo "Installing NumPy..."
    "$PYTHON_BIN" -m pip install -q numpy
  fi
}

install_linux_dependencies
install_python_dependencies

read -r -p "Full input folder path: " INPUT_DIR
read -r -p "Full output folder path: " OUTPUT_DIR

if [[ ! -d "$INPUT_DIR" ]]; then
  echo "Input folder does not exist: $INPUT_DIR"
  exit 2
fi
mkdir -p "$OUTPUT_DIR"

WORKERS="${REPAIR_WORKERS:-$(nproc 2>/dev/null || echo 4)}"
GPU="${REPAIR_GPU:-distributed-accurate}"
MODE="${REPAIR_MODE:-deep}"

echo ""
echo "FTP Repair Studio headless mode"
echo "Input:  $INPUT_DIR"
echo "Output: $OUTPUT_DIR"
echo "Mode:   $MODE"
echo "GPU:    $GPU"
echo "CPU threads: $WORKERS"
echo ""

exec "$PYTHON_BIN" "$SCRIPT_DIR/app/headless.py" \
  --input "$INPUT_DIR" \
  --output "$OUTPUT_DIR" \
  --recursive \
  --mode "$MODE" \
  --gpu "$GPU" \
  --workers "$WORKERS" \
  "$@"
