#!/usr/bin/env bash
#
# Build bin/fdkenc, the Fraunhofer FDK AAC encoder for AAC-LC, HE-AAC and
# xHE-AAC.
#
# AOSP's external/aac has a library for xHE-AAC (xhe-aac/) and one for the other
# profiles (cpp/). Both are built from a pinned commit, and linked with
# scripts/fdkenc/fdkenc.c and libfaam (from ../faac or build/faac).
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BENCH_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

source "$SCRIPT_DIR/aosp_aac.sh"
BUILD_DIR="$FDK_AOSP_DIR"
FAAC_DIR="${FAAC_DIR:-$BENCH_ROOT/build/faac/src}"
BIN_DIR="$BENCH_ROOT/bin"
SRC="$AOSP_AAC_SRC/xhe-aac"

mkdir -p "$BIN_DIR" "$BUILD_DIR"

# libfaam for the m4a mux, same checkout and build as build_libxaac.sh
if [[ ! -d "$FAAC_DIR" && -d "$BENCH_ROOT/../faac" ]]; then
    FAAC_DIR="$BENCH_ROOT/../faac"
fi
if [[ ! -d "$FAAC_DIR" ]]; then
    echo "==> Cloning FAAC (for libfaam)..." >&2
    mkdir -p "$(dirname "$FAAC_DIR")"
    git clone --depth 1 https://github.com/FreewareAdvancedAudio/faac.git "$FAAC_DIR" >&2
fi
LIBFAAM_A="$FAAC_DIR/build/libfaam/libfaam.a"
if [[ ! -f "$LIBFAAM_A" ]]; then
    echo "==> Building libfaam..." >&2
    if command -v meson >/dev/null 2>&1 && command -v ninja >/dev/null 2>&1; then
        (
            cd "$FAAC_DIR"
            if [[ ! -d "build" ]]; then
                meson setup build -Dfrontend-static=true >&2
            else
                meson configure build -Dfrontend-static=true >&2
            fi
            ninja -C build >&2
        )
    else
        echo "==> meson/ninja not found, building libfaam.a directly with gcc..." >&2
        mkdir -p "$FAAC_DIR/build/libfaam"
        (
            cd "$FAAC_DIR/libfaam"
            gcc -O3 -c -I../include -I../common \
                -DFAAM_MUXER_VIDEO=1 -DFAAM_MUXER_FRAGMENTED=1 -DFAAM_MUXER_CHAPTERS=1 \
                demux.c mux.c metadata.c faam_util.c tag.c chapter.c atom_patch.c
            ar rcs "$LIBFAAM_A" demux.o mux.o metadata.o faam_util.o tag.o chapter.o atom_patch.o
            rm -f demux.o mux.o metadata.o faam_util.o tag.o chapter.o atom_patch.o
        )
    fi
fi

fetch_aosp_aac xhe-aac
fetch_aosp_aac cpp

# Include dirs from Android.bp's local_include_dirs plus the public API header
INCLUDES=(-I"$SRC/xHEAACEnc/include")
for d in aacfastenc applauseDetectionlib iisArithEncLib iisAudioPrerollLib \
         iisBitFrame iisDRCGainEncLib iisDRCGainGenLib iisEncoderConfig \
         iisEncoderConfigCTable iisLevelerLib iisLinkedList iisLoudnessLib \
         iisLPDComLib iisLPDEncLib iisParamList iisSigMap iisSwitchingDecision \
         iisxHEAACEncLib limiterlib mathlib mp4bitbuf mp4loaswrite mp4timebuf \
         qmflib readonlybitbuf resamplelib sbrEnclib spaceEnclib \
         statClassLib_C utillib writeonlybitbuf; do
    INCLUDES+=(-I"$SRC/$d/include")
done
INCLUDES+=(-I"$SRC/mp4ASC/include" -I"$SRC/mp4ASC/IIS_MP4ASC_Interface" -I"$SRC/mp4General"
           -I"$SRC/mp4bitmux/src/aac" -I"$SRC/utillib/include/IISutillib")

# Source globs from Android.bp's srcs list
SOURCES=()
for d in aacfastenc/src applauseDetectionlib/src iisArithEncLib/src iisAudioPrerollLib/src \
         iisBitFrame/src iisDRCGainEncLib/src iisDRCGainGenLib/src iisEncoderConfig/src \
         iisEncoderConfigCTable/src iisLevelerLib/src iisLinkedList/src iisLoudnessLib/src \
         iisLPDComLib/src iisLPDEncLib/src iisParamList/src iisSigMap/src iisSwitchingDecision/src \
         iisxHEAACEncLib/src limiterlib/src mathlib/src mp4ASC/src mp4bitbuf/src \
         mp4loaswrite/src mp4timebuf/src qmflib/src readonlybitbuf/src \
         resamplelib/src resamplelib/src/polyphase sbrEnclib/src spaceEnclib/src \
         statClassLib_C/src utillib/src writeonlybitbuf/src xHEAACEnc/src; do
    for f in "$SRC/$d"/*.c; do SOURCES+=("$f"); done
done
SOURCES+=("$SRC"/mp4ASC/IIS_MP4ASC_Interface/*.c "$SRC"/mp4bitmux/src/aac/*.c)

echo "==> Building FDK xHE-AAC static library (${#SOURCES[@]} sources)..." >&2
OBJ_DIR="$BUILD_DIR/obj"
mkdir -p "$OBJ_DIR"
OBJS=()
for f in "${SOURCES[@]}"; do
    obj="$OBJ_DIR/$(basename "${f%.c}_$(basename "$(dirname "$f")")").o"
    if [[ ! -f "$obj" || "$f" -nt "$obj" ]]; then
        gcc -O2 -std=gnu99 -fno-strict-aliasing "${INCLUDES[@]}" -c "$f" -o "$obj"
    fi
    OBJS+=("$obj")
done
LIB_XHE="$BUILD_DIR/libxheaacenc.a"
rm -f "$LIB_XHE"
ar rcs "$LIB_XHE" "${OBJS[@]}"

echo "==> Building the FDK library for AAC-LC and HE-AAC..." >&2
LIB_AAC="$BUILD_DIR/libfdkaacenc.a"
build_fdk_lib "$LIB_AAC" libAACenc libFDK libMpegTPEnc libPCMutils libSACenc libSBRenc libSYS

echo "==> Linking bin/fdkenc..." >&2
gcc -O2 -std=gnu99 -D_POSIX_C_SOURCE=200809L -DFDK_AOSP_DATE="\"$AOSP_AAC_DATE\"" \
    -I"$SRC/xHEAACEnc/include" -I"$AOSP_AAC_SRC/cpp/libAACenc/include" -I"$AOSP_AAC_SRC/cpp/libSYS/include" \
    -I"$FAAC_DIR/include" -c "$SCRIPT_DIR/fdkenc/fdkenc.c" -o "$BUILD_DIR/fdkenc.o"
g++ -o "$BIN_DIR/fdkenc" "$BUILD_DIR/fdkenc.o" "$LIB_XHE" "$LIB_AAC" "$LIBFAAM_A" -lm -lpthread
chmod +x "$BIN_DIR/fdkenc"

echo "$BIN_DIR/fdkenc"
