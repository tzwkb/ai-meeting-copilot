#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd "$(dirname "$0")" && pwd)"
repository_root="$(cd "$script_dir/../.." && pwd)"
runtime_manifest=""
source_manifest=""
model_manifest="$repository_root/packaging/model-assets.lock.json"
runtime_profile="$repository_root/config/runtime-profile.json"
dist_root="$repository_root/dist"

fail() {
    printf 'error: %s\n' "$1" >&2
    exit 2
}

usage() {
    printf 'usage: %s --runtime-manifest PATH --source-manifest PATH [--model-manifest PATH] [--runtime-profile PATH] [--dist PATH]\n' "$0" >&2
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --runtime-manifest) [ "$#" -ge 2 ] || { usage; exit 2; }; runtime_manifest="$2"; shift 2 ;;
        --source-manifest) [ "$#" -ge 2 ] || { usage; exit 2; }; source_manifest="$2"; shift 2 ;;
        --model-manifest) [ "$#" -ge 2 ] || { usage; exit 2; }; model_manifest="$2"; shift 2 ;;
        --runtime-profile) [ "$#" -ge 2 ] || { usage; exit 2; }; runtime_profile="$2"; shift 2 ;;
        --dist) [ "$#" -ge 2 ] || { usage; exit 2; }; dist_root="$2"; shift 2 ;;
        *) usage; exit 2 ;;
    esac
done

[ -n "$runtime_manifest" ] || { usage; exit 2; }
[ -n "$source_manifest" ] || { usage; exit 2; }
for path in "$runtime_manifest" "$source_manifest" "$model_manifest" "$runtime_profile" \
    "$repository_root/python-service/uv.lock"; do
    [ -f "$path" ] && [ ! -L "$path" ] || fail "release input unavailable"
done

cd "$repository_root"
for path in "$runtime_profile" "$runtime_manifest" "$source_manifest" "$model_manifest" \
    "$repository_root/python-service/uv.lock"; do
    relative="${path#"$repository_root/"}"
    git ls-files --error-unmatch "$relative" >/dev/null 2>&1 || fail "release input is untracked"
    git diff --quiet -- "$relative" || fail "release input is dirty"
    git diff --cached --quiet HEAD -- "$relative" || fail "release input is dirty"
done

export MACOSX_DEPLOYMENT_TARGET=14.2
export AMC_REPOSITORY_ROOT="$repository_root"
export AMC_RUNTIME_PROFILE="$runtime_profile"
export AMC_RUNTIME_MANIFEST="$runtime_manifest"
export AMC_MODEL_MANIFEST="$model_manifest"
export AMC_SOURCE_MANIFEST="$source_manifest"

uv lock --project python-service --check >/dev/null
uv run --project python-service python -m copilot_service.models.manifest verify-release-set \
    --runtime-profile "$runtime_profile" \
    --runtime-manifest "$runtime_manifest" \
    --model-manifest "$model_manifest" \
    --source-manifest "$source_manifest" \
    --repository-root "$repository_root"

build_root="$(mktemp -d "${TMPDIR:-/tmp}/meeting-copilot-service.XXXXXX")"
trap 'rm -rf "$build_root"' EXIT
export AMC_RUNTIME_STAGING="$build_root/runtime"
uv run --project python-service python -m copilot_service.models.manifest materialize-runtime \
    --runtime-manifest "$runtime_manifest" \
    --source-manifest "$source_manifest" \
    --destination "$AMC_RUNTIME_STAGING" \
    --repository-root "$repository_root"
bash scripts/validation/audit-macho.sh "$AMC_RUNTIME_STAGING" \
    --require-arch arm64 --max-minos 14.2

runtime_groups=(--group dev)
asr_provider="$(uv run --project python-service python -c \
    'import json,sys; print(json.load(open(sys.argv[1]))["asr"]["provider"])' \
    "$runtime_profile")"
vector_provider="$(uv run --project python-service python -c \
    'import json,sys; print(json.load(open(sys.argv[1]))["vector_store"]["provider"])' \
    "$runtime_profile")"
if [ "$asr_provider" = "sherpa-onnx" ]; then
    runtime_groups+=(--group asr-candidates)
fi
if [ "$vector_provider" = "qdrant-edge-py" ]; then
    runtime_groups+=(--group vector-candidates)
fi

uv run --project python-service "${runtime_groups[@]}" pyinstaller \
    --noconfirm \
    --clean \
    --distpath "$dist_root" \
    --workpath "$build_root/pyinstaller" \
    "$repository_root/packaging/MeetingCopilot.spec"

service="$dist_root/copilot-service"
[ -x "$service/copilot-service" ] || fail "packaged service missing"
bash scripts/validation/audit-macho.sh "$service" --require-arch arm64 --max-minos 14.2
while IFS= read -r -d '' native_file; do
    file -b "$native_file" | grep -q 'Mach-O' || continue
    while IFS= read -r dependency; do
        case "$dependency" in
            @rpath/*|@loader_path/*|@executable_path/*|/System/Library/*|/usr/lib/*) ;;
            *) fail "native dependency is not bundled or provided by macOS" ;;
        esac
    done < <(otool -L "$native_file" | tail -n +2 | awk '{print $1}')
done < <(find "$service" -type f -print0)
if find "$service" \( -path '*/tests/*' -o -path '*/test/*' -o \
    -path '*/private/fixtures/*' -o -iname '*.ipynb' \) -print -quit | grep -q .; then
    fail "forbidden development content in packaged service"
fi
for forbidden in torch pandas IPython jupyter pytest hypothesis; do
    find "$service" -iname "*$forbidden*" -print -quit | grep -q . && \
        fail "forbidden package in bundled service"
done
"$service/copilot-service" --version | grep -qx '0.1.0' || fail "service version mismatch"
"$service/copilot-service" models verify-manifest --manifest "$model_manifest" || \
    fail "packaged model verifier failed"
