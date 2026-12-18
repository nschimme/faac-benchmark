#!/usr/bin/env bash
#
# Build the appledec CLI (decodes faac AAC-ELD MP4/M4A streams via Apple
# AudioToolbox) for the decoder comparison pipeline.
#
# Requires: macOS with the AudioToolbox framework (macOS 10.6+).
# No FAAC checkout or external decoder libraries are required.
#

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BENCH_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

BIN_DIR="$BENCH_ROOT/bin"
TARGET_BIN="$BIN_DIR/appledec"

if [[ "$(uname -s)" != "Darwin" ]]; then
    echo "error: appledec requires macOS (AudioToolbox)" >&2
    exit 1
fi

mkdir -p "$BIN_DIR"

echo "==> Compiling appledec..." >&2
cc -O2 -std=c11 -framework AudioToolbox -framework CoreAudio \
    -o "$TARGET_BIN" "$SCRIPT_DIR/appledec/appledec.c" >&2

chmod +x "$TARGET_BIN"
echo "$TARGET_BIN"
