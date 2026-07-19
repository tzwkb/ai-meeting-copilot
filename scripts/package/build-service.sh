#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd "$(dirname "$0")" && pwd)"
repository_root="$(cd "$script_dir/../.." && pwd)"
runtime_manifest=""
source_manifest=""
model_manifest="$repository_root/packaging/model-assets.lock.json"
runtime_profile="$repository_root/config/runtime-profile.json"
quality_calibration="$repository_root/packaging/adaptive-quality-calibration.json"
dist_root="$repository_root/dist"

fail() {
    printf 'error: %s\n' "$1" >&2
    exit 2
}

usage() {
    printf 'usage: %s --runtime-manifest PATH --source-manifest PATH [--model-manifest PATH] [--runtime-profile PATH] [--quality-calibration PATH] [--dist PATH]\n' "$0" >&2
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --runtime-manifest) [ "$#" -ge 2 ] || { usage; exit 2; }; runtime_manifest="$2"; shift 2 ;;
        --source-manifest) [ "$#" -ge 2 ] || { usage; exit 2; }; source_manifest="$2"; shift 2 ;;
        --model-manifest) [ "$#" -ge 2 ] || { usage; exit 2; }; model_manifest="$2"; shift 2 ;;
        --runtime-profile) [ "$#" -ge 2 ] || { usage; exit 2; }; runtime_profile="$2"; shift 2 ;;
        --quality-calibration) [ "$#" -ge 2 ] || { usage; exit 2; }; quality_calibration="$2"; shift 2 ;;
        --dist) [ "$#" -ge 2 ] || { usage; exit 2; }; dist_root="$2"; shift 2 ;;
        *) usage; exit 2 ;;
    esac
done

[ -n "$runtime_manifest" ] || { usage; exit 2; }
[ -n "$source_manifest" ] || { usage; exit 2; }
for path in "$runtime_manifest" "$source_manifest" "$model_manifest" "$runtime_profile" \
    "$quality_calibration" \
    "$repository_root/python-service/uv.lock"; do
    [ -f "$path" ] && [ ! -L "$path" ] || fail "release input unavailable"
done

cd "$repository_root"
for path in "$runtime_profile" "$runtime_manifest" "$source_manifest" "$model_manifest" \
    "$quality_calibration" \
    "$repository_root/python-service/uv.lock"; do
    relative="${path#"$repository_root/"}"
    git ls-files --error-unmatch "$relative" >/dev/null 2>&1 || fail "release input is untracked"
    git diff --quiet -- "$relative" || fail "release input is dirty"
    git diff --cached --quiet HEAD -- "$relative" || fail "release input is dirty"
done

if quality_calibration_status="$(python3 - "$quality_calibration" "$runtime_profile" <<'PY'
import json
import math
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as source:
        value = json.load(source)
    with open(sys.argv[2], encoding="utf-8") as source:
        runtime_profile = json.load(source)
    if set(value) != {
        "schema_version",
        "validation_status",
        "comparator_version",
        "material_change_threshold",
    }:
        raise ValueError
    threshold = value["material_change_threshold"]
    if (
        value["schema_version"] != 1
        or value["validation_status"] not in {
            "final_validated",
            "provisional_unvalidated",
        }
        or not isinstance(value["comparator_version"], str)
        or not value["comparator_version"]
        or len(value["comparator_version"]) > 512
        or ":" not in value["comparator_version"]
        or "@" not in value["comparator_version"]
        or isinstance(threshold, bool)
        or not isinstance(threshold, (int, float))
        or not math.isfinite(threshold)
        or not 0 <= threshold <= 1
    ):
        raise ValueError
    embedding = runtime_profile["embedding"]
    model_id = embedding["model_id"]
    revision = embedding["revision"]
    if (
        not isinstance(model_id, str)
        or not model_id
        or not isinstance(revision, str)
        or not revision
    ):
        raise ValueError
except (OSError, UnicodeError, ValueError, KeyError, TypeError):
    raise SystemExit(2)
expected_comparator = f"normalized_answer_cosine_v1:{model_id}@{revision}"
if value["comparator_version"] != expected_comparator:
    raise SystemExit(3)
print(value["validation_status"])
PY
)"; then
    :
else
    validation_status="$?"
    [ "$validation_status" -ne 3 ] || \
        fail "quality calibration does not match runtime profile"
    fail "quality calibration is invalid"
fi
[ "$quality_calibration_status" = "final_validated" ] || \
    fail "quality calibration is not final"

export MACOSX_DEPLOYMENT_TARGET=14.2
export AMC_REPOSITORY_ROOT="$repository_root"
export AMC_RUNTIME_PROFILE="$runtime_profile"
export AMC_QUALITY_CALIBRATION="$quality_calibration"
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
