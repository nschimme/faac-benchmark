#!/usr/bin/env bash
#
# Build the fdkdec CLI (decodes MP4/M4A or raw ADTS AAC via libfdk-aac)
# for compare_codecs.py.
#
# The decoder comes from the pinned AOSP sources that build_fdkenc.sh takes the
# encoder from, not from the system: it scores xHE-AAC, and a package update
# must not move those scores.
#
# Requires: a FAAC checkout (path via $FAAC_SRC, default ../faac next to this
# faac-benchmark checkout).
#

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BENCH_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

BIN_DIR="$BENCH_ROOT/bin"
TARGET_BIN="$BIN_DIR/fdkdec"

FAAC_SRC="${FAAC_SRC:-$BENCH_ROOT/../faac}"
if [[ ! -f "$FAAC_SRC/include/faam.h" ]]; then
    echo "error: faam.h not found under $FAAC_SRC/include (set FAAC_SRC to a faac checkout)" >&2
    exit 1
fi

# fdkdec uses FAAM for MP4 sample and gapless metadata. Prefer the standard
# sibling build, while allowing callers to select another FAAC build with
# FAAM_LIB.
FAAM_LIB="${FAAM_LIB:-}"
if [[ -z "$FAAM_LIB" ]]; then
    FAAM_LIB="$FAAC_SRC/build/libfaam/libfaam.a"
fi
if [[ -z "$FAAM_LIB" || ! -f "$FAAM_LIB" ]]; then
    echo "error: libfaam.a not found at $FAAM_LIB (build FAAC in $FAAC_SRC/build, or set FAAM_LIB)" >&2
    exit 1
fi

source "$SCRIPT_DIR/aosp_aac.sh"
fetch_aosp_aac cpp

mkdir -p "$BIN_DIR"
INC_DIR="$FDK_AOSP_DIR/include-dec"
mkdir -p "$INC_DIR"

# fdkdec.c includes the public headers as an installed libfdk-aac has them.
rm -f "$INC_DIR/fdk-aac"
ln -s "$AOSP_AAC_SRC/cpp/libAACdec/include" "$INC_DIR/fdk-aac"

echo "==> Building the FDK decoder library..." >&2
LIB_DEC="$FDK_AOSP_DIR/libfdkaacdec.a"
build_fdk_lib "$LIB_DEC" libAACdec libArithCoding libDRCdec libFDK libMpegTPDec libPCMutils libSACdec libSBRdec libSYS

echo "==> Compiling fdkdec..." >&2
gcc -O2 -DFDK_AOSP_DATE="\"$AOSP_AAC_DATE\"" -c "$SCRIPT_DIR/fdkdec/fdkdec.c" -o "$FDK_AOSP_DIR/fdkdec.o" \
    -I "$FAAC_SRC/include" -I "$INC_DIR" -I "$AOSP_AAC_SRC/cpp/libSYS/include" >&2
g++ -o "$TARGET_BIN" "$FDK_AOSP_DIR/fdkdec.o" "$FAAM_LIB" "$LIB_DEC" -lm >&2

chmod +x "$TARGET_BIN"
# utils.fdkdec_stale compares this with the sources.
cat "$SCRIPT_DIR/fdkdec/fdkdec.c" "$SCRIPT_DIR/build_fdkdec.sh" "$SCRIPT_DIR/aosp_aac.sh" |
    python3 -c 'import hashlib, sys; print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())' > "$TARGET_BIN.src"
echo "$TARGET_BIN"
