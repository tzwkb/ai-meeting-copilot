#!/usr/bin/env bash
set -euo pipefail

lock=""
output=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --lock) lock="$2"; shift 2 ;;
        --output) output="$2"; shift 2 ;;
        *) printf 'usage: %s --lock FILE --output DIR\n' "$0" >&2; exit 2 ;;
    esac
done
[ -n "$lock" ] && [ -n "$output" ] || { printf 'usage: %s --lock FILE --output DIR\n' "$0" >&2; exit 2; }

missing=false
for tool in cmake ninja; do
    command -v "$tool" >/dev/null 2>&1 || missing=true
done
if [ "$missing" = true ]; then
    printf 'missing build prerequisites; install with: brew install cmake ninja\n' >&2
    exit 2
fi
xcode-select -p >/dev/null 2>&1 || { printf 'Xcode command-line tools are required\n' >&2; exit 2; }

script_dir="$(cd "$(dirname "$0")" && pwd)"
project_root="$(cd "$script_dir/../.." && pwd)"
lock="$(cd "$(dirname "$lock")" && pwd)/$(basename "$lock")"
mkdir -p "$(dirname "$output")"
output_parent="$(cd "$(dirname "$output")" && pwd)"
output="$output_parent/$(basename "$output")"
[ ! -e "$output" ] || { printf 'output already exists\n' >&2; exit 2; }

revision="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["sources"]["whisper_cpp"]["revision"])' "$lock")"
repository="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["sources"]["whisper_cpp"]["repository"])' "$lock")"
temporary="$(mktemp -d)"
trap 'rm -rf "$temporary"' EXIT
git clone --filter=blob:none --no-checkout "$repository" "$temporary/source" >/dev/null 2>&1
git -C "$temporary/source" checkout --detach "$revision" >/dev/null 2>&1
[ "$(git -C "$temporary/source" rev-parse HEAD)" = "$revision" ] || { printf 'source revision mismatch\n' >&2; exit 2; }

build_runtime() {
    variant="$1"
    coreml="$2"
    build="$temporary/build-$variant"
    runtime="$temporary/runtime-$variant"
    cmake -S "$temporary/source" -B "$build" -G Ninja \
        -DCMAKE_BUILD_TYPE=Release \
        -DCMAKE_OSX_ARCHITECTURES=arm64 \
        -DCMAKE_OSX_DEPLOYMENT_TARGET=14.2 \
        -DBUILD_SHARED_LIBS=ON \
        -DGGML_METAL=ON \
        -DWHISPER_COREML="$coreml" \
        -DWHISPER_COREML_ALLOW_FALLBACK=OFF \
        -DWHISPER_BUILD_EXAMPLES=OFF \
        -DWHISPER_BUILD_TESTS=OFF >/dev/null
    cmake --build "$build" --target whisper >/dev/null

    mkdir -p "$runtime"
    find "$build" \( -type f -o -type l \) -name '*.dylib' -exec cp -L {} "$runtime/" \;
    clang++ -std=c++17 -O2 -dynamiclib -arch arm64 -mmacosx-version-min=14.2 \
        -I"$temporary/source/include" \
        -I"$temporary/source/ggml/include" \
        "$script_dir/whisper_bridge.cpp" \
        -L"$runtime" -lwhisper \
        -Wl,-rpath,@loader_path \
        -o "$runtime/libamc_whisper_bridge.dylib"
}

build_runtime metal OFF
build_runtime coreml ON

python3 "$script_dir/_artifact.py" package-whisper \
    --lock "$lock" \
    --metal-runtime-root "$temporary/runtime-metal" \
    --metal-cmake-cache "$temporary/build-metal/CMakeCache.txt" \
    --coreml-runtime-root "$temporary/runtime-coreml" \
    --coreml-cmake-cache "$temporary/build-coreml/CMakeCache.txt" \
    --output "$output" \
    --project-root "$project_root"
