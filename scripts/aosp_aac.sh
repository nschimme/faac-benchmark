# Sourced by build_fdkenc.sh and build_fdkdec.sh, which build Fraunhofer's
# encoder and decoder from one pinned commit of AOSP's external/aac.
#
# fetch_aosp_aac SUBDIR: check that directory out under $AOSP_AAC_SRC.

FDK_AOSP_DIR="${FDK_XHE_BUILD_DIR:-$BENCH_ROOT/build/fdk-xhe-aac}"
AOSP_AAC_SRC="$FDK_AOSP_DIR/src"
AOSP_AAC_REPO="https://android.googlesource.com/platform/external/aac"
AOSP_AAC_BRANCH="android17-qpr2-release"
AOSP_AAC_COMMIT="4625099ef802cb696d217d8462259bc2a0215766"
AOSP_AAC_DATE="2026-08"   # of that commit; names the build, whose own version stays at 2.0.0

fetch_aosp_aac() {
    mkdir -p "$FDK_AOSP_DIR"
    if [[ ! -d "$AOSP_AAC_SRC/.git" ]]; then
        echo "==> Cloning AOSP external/aac (sparse)..." >&2
        git clone --filter=blob:none --sparse --branch "$AOSP_AAC_BRANCH" "$AOSP_AAC_REPO" "$AOSP_AAC_SRC" >&2
    fi
    # add, not set: the other script's directory has to stay.
    git -C "$AOSP_AAC_SRC" sparse-checkout add "$1" >&2
    if [[ "$(git -C "$AOSP_AAC_SRC" rev-parse HEAD)" != "$AOSP_AAC_COMMIT" ]]; then
        echo "==> Checking out pinned commit $AOSP_AAC_COMMIT..." >&2
        git -C "$AOSP_AAC_SRC" fetch --depth 1 origin "$AOSP_AAC_COMMIT" >&2
        git -C "$AOSP_AAC_SRC" checkout "$AOSP_AAC_COMMIT" >&2
    fi
}

# build_fdk_lib OUT.a MODULE...: compile those modules of cpp/ into a library.
# The includes are left in FDK_INCLUDES.
build_fdk_lib() {
    local out="$1" obj_dir="${1%.a}-obj" cpp="$AOSP_AAC_SRC/cpp" d
    shift
    FDK_INCLUDES=()
    for d in "$cpp"/lib*/include; do FDK_INCLUDES+=(-I"$d"); done
    rm -rf "$obj_dir" "$out"
    mkdir -p "$obj_dir"
    for d in "$@"; do find "$cpp/$d/src" -maxdepth 1 -name '*.cpp' -print0; done |
        OBJ_DIR="$obj_dir" xargs -0 -n 8 -P "$(getconf _NPROCESSORS_ONLN)" bash -c '
            includes=() ; while [[ "$1" != -- ]]; do includes+=("$1"); shift; done; shift
            for f in "$@"; do
                g++ -O2 -w -fno-exceptions -fno-rtti -fno-strict-aliasing "${includes[@]}" \
                    -c "$f" -o "$OBJ_DIR/$(basename "$(dirname "$(dirname "$f")")")_$(basename "${f%.cpp}").o" || exit 255
            done' _ "${FDK_INCLUDES[@]}" -- >&2
    ar rcs "$out" "$obj_dir"/*.o
}
