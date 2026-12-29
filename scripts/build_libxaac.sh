#!/usr/bin/env bash
#
# Build libxaac encoder and decoder for compare_codecs.py
# Clones https://github.com/ittiam-systems/libxaac into build/libxaac
# and builds static libraries with CMake, then compiles standalone C frontends
# linked directly with libxaac and libfaam (in-process, no subprocess forks).
#

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BENCH_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

BUILD_DIR="${XAAC_BUILD_DIR:-$BENCH_ROOT/build/libxaac}"
FAAC_DIR="${FAAC_DIR:-$BENCH_ROOT/build/faac/src}"
BIN_DIR="$BENCH_ROOT/bin"

mkdir -p "$BIN_DIR" "$BUILD_DIR"

# Ensure FAAC / libfaam is checked out and built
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

# Clone and build libxaac static libraries. A fixed release, so that an update
# cannot move scores unnoticed.
XAAC_VERSION="0.1.14"
XAAC_COMMIT="2fbadd57bca46693b7a077bcf1513131106d960c"
XAAC_SRC="$BUILD_DIR/src"
if [[ ! -d "$XAAC_SRC" ]]; then
    echo "==> Cloning libxaac..." >&2
    git clone --depth 1 --branch "v$XAAC_VERSION" https://github.com/ittiam-systems/libxaac.git "$XAAC_SRC" >&2
fi
if [[ "$(git -C "$XAAC_SRC" rev-parse HEAD)" != "$XAAC_COMMIT" ]]; then
    git -C "$XAAC_SRC" fetch --depth 1 origin "$XAAC_COMMIT" >&2
    git -C "$XAAC_SRC" checkout -f "$XAAC_COMMIT" >&2
fi

# Patch ixheaace_testbench.c to support WAV files with LIST/INFO metadata chunks
if grep -q "count > 40" "$XAAC_SRC/test/encoder/ixheaace_testbench.c" 2>/dev/null; then
    sed -i.bak 's/count > 40/count > 65536/g' "$XAAC_SRC/test/encoder/ixheaace_testbench.c"
    rm -f "$XAAC_SRC/test/encoder/ixheaace_testbench.c.bak"
fi

# Clang on Apple Silicon defines __ARM_NEON__, which compiles out libxaac's
# generic C fallback, while its CMake picks the AArch64 assembly only for a
# "aarch64" processor and macOS reports "arm64". Build the generic C code there.
# The frontends below are built from libxaac's own test sources, which behave
# differently without the definitions its CMake gives them (test/decoder/xaacdec.cmake
# and test/encoder/xaacenc.cmake): HE-AAC output came out 2048 samples late.
DEC_DEFS=(-UARM_PROFILE_HW -UARM_PROFILE_BOARD -DDRC_ENABLE -DMULTICHANNEL_ENABLE
          -DECLIPSE -DWIN32 -DLOUDNESS_LEVELING_SUPPORT)
ENC_DEFS=(-D_X86_ -DLOUDNESS_LEVELING_SUPPORT)
CMAKE_ARGS=()
NEON_UNDEFS=()
if [[ "$(uname -s)" == "Darwin" && "$(uname -m)" == "arm64" ]]; then
    NEON_UNDEFS=(-U__ARM_NEON__ -U__ARM_NEON)
    CMAKE_ARGS+=(-DCMAKE_C_FLAGS="${CFLAGS:-} ${NEON_UNDEFS[*]}"
                 -DCMAKE_CXX_FLAGS="${CXXFLAGS:-} ${NEON_UNDEFS[*]}")
fi

echo "==> Building libxaac static libraries with CMake..." >&2
mkdir -p "$BUILD_DIR/build"
(
    cd "$BUILD_DIR/build"
    cmake "$XAAC_SRC" ${CMAKE_ARGS[@]+"${CMAKE_ARGS[@]}"} >&2
    make -j"$(nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo 4)" libxaacenc libxaacdec >&2
)

# Compile testbench support objects with renamed main to avoid symbol collisions
echo "==> Compiling in-process frontends linked with libxaac and libfaam..." >&2
gcc -O3 ${ENC_DEFS[@]} ${NEON_UNDEFS[@]+"${NEON_UNDEFS[@]}"} -c \
    -I"$XAAC_SRC/encoder" \
    -I"$XAAC_SRC/encoder/drc_src" \
    -I"$XAAC_SRC/common" \
    -I"$XAAC_SRC/test/encoder" \
    -Dmain=libxaac_enc_testbench_main \
    "$XAAC_SRC/test/encoder/ixheaace_testbench.c" \
    -o "$BUILD_DIR/build/ixheaace_testbench.o"

gcc -O3 ${ENC_DEFS[@]} ${NEON_UNDEFS[@]+"${NEON_UNDEFS[@]}"} \
    -I"$XAAC_SRC/encoder" \
    -I"$XAAC_SRC/encoder/drc_src" \
    -I"$XAAC_SRC/common" \
    -I"$XAAC_SRC/test/encoder" \
    -I"$FAAC_DIR/include" -DXAAC_VERSION="\"$XAAC_VERSION\"" \
    "$BENCH_ROOT/scripts/xaacenc/xaacenc.c" \
    "$BUILD_DIR/build/ixheaace_testbench.o" \
    "$XAAC_SRC/test/encoder/ixheaace_error.c" \
    "$XAAC_SRC/test/encoder/impd_drc_user_config.c" \
    "$LIBFAAM_A" \
    "$BUILD_DIR/build/libxaacenc.a" \
    -lm -lpthread \
    -o "$BIN_DIR/xaacenc"

gcc -O3 ${DEC_DEFS[@]} ${NEON_UNDEFS[@]+"${NEON_UNDEFS[@]}"} -c \
    -I"$XAAC_SRC/decoder" \
    -I"$XAAC_SRC/decoder/drc_src" \
    -I"$XAAC_SRC/common" \
    -I"$XAAC_SRC/test/decoder" \
    -Dmain=libxaac_dec_testbench_main \
    "$XAAC_SRC/test/decoder/ixheaacd_main.c" \
    -o "$BUILD_DIR/build/ixheaacd_main.o"

gcc -O3 ${DEC_DEFS[@]} ${NEON_UNDEFS[@]+"${NEON_UNDEFS[@]}"} \
    -I"$XAAC_SRC/decoder" \
    -I"$XAAC_SRC/decoder/drc_src" \
    -I"$XAAC_SRC/common" \
    -I"$XAAC_SRC/test/decoder" \
    -I"$FAAC_DIR/include" -DXAAC_VERSION="\"$XAAC_VERSION\"" \
    "$BENCH_ROOT/scripts/xaacdec/xaacdec.c" \
    "$BUILD_DIR/build/ixheaacd_main.o" \
    "$XAAC_SRC/test/decoder/ixheaacd_error.c" \
    "$XAAC_SRC/test/decoder/ixheaacd_fileifc.c" \
    "$XAAC_SRC/test/decoder/ixheaacd_metadata_read.c" \
    "$LIBFAAM_A" \
    "$BUILD_DIR/build/libxaacdec.a" \
    -lm -lpthread \
    -o "$BIN_DIR/xaacdec"

chmod +x "$BIN_DIR/xaacenc" "$BIN_DIR/xaacdec"

# Clean up any leftover helper binaries
rm -f "$BIN_DIR/xaacenc_core" "$BIN_DIR/xaacdec_core"

echo "$BIN_DIR/xaacenc"
echo "$BIN_DIR/xaacdec"
