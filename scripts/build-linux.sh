#!/usr/bin/env bash

set -e

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
export PYTHONPATH="$ROOT"

if [ -z "$1" ]; then
  OUTPUT_DIR="$ROOT/dist"
else
  OUTPUT_DIR="$1"
fi

mkdir -p "$OUTPUT_DIR"

# assets/uv (shipped to target machines) is machine-local and not in git;
# copy the host uv binary. It must be a real file: Nuitka embeds symlinks
# as-is, so a symlink here would dangle on target machines.
UV_BIN="$(command -v uv)" || { echo "[ERROR] uv not found in PATH"; exit 1; }
rm -f "$ROOT/agio_desk_installer/assets/uv"
cp "$UV_BIN" "$ROOT/agio_desk_installer/assets/uv"
echo "copied assets/uv <- $UV_BIN"
uv sync -P agio-core
uv sync -P agio-dev-tools

uv run --active python -m nuitka \
  --onefile \
  --standalone \
  --enable-plugin=pyside6 \
  --follow-imports \
  --include-package=agio \
  --include-package=agio.tools \
  --include-package=pyte \
  --include-qt-plugins=platforms \
  --output-dir="$OUTPUT_DIR" \
  --remove-output \
  --output-filename=agio_desk_installer \
  --include-data-dir=agio_desk_installer/assets=assets \
  agio_desk_installer/main.py

echo
echo "Output file: $OUTPUT_DIR/agio_desk_installer"
