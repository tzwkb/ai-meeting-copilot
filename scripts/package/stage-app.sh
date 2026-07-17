#!/usr/bin/env bash
set -euo pipefail

archive=""
service=""
runtime_manifest=""
source_manifest=""
model_manifest=""
output=""

usage() {
    printf 'usage: %s --archive PATH --service PATH --runtime-manifest PATH --source-manifest PATH --model-manifest PATH --output PATH\n' "$0" >&2
}

fail() {
    printf 'error: %s\n' "$1" >&2
    exit 2
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --archive) [ "$#" -ge 2 ] || { usage; exit 2; }; archive="$2"; shift 2 ;;
        --service) [ "$#" -ge 2 ] || { usage; exit 2; }; service="$2"; shift 2 ;;
        --runtime-manifest) [ "$#" -ge 2 ] || { usage; exit 2; }; runtime_manifest="$2"; shift 2 ;;
        --source-manifest) [ "$#" -ge 2 ] || { usage; exit 2; }; source_manifest="$2"; shift 2 ;;
        --model-manifest) [ "$#" -ge 2 ] || { usage; exit 2; }; model_manifest="$2"; shift 2 ;;
        --output) [ "$#" -ge 2 ] || { usage; exit 2; }; output="$2"; shift 2 ;;
        *) usage; exit 2 ;;
    esac
done

for value in "$archive" "$service" "$runtime_manifest" "$source_manifest" \
    "$model_manifest" "$output"; do
    [ -n "$value" ] || { usage; exit 2; }
done
source_app="$archive/Products/Applications/MeetingCopilot.app"
[ -d "$source_app" ] && [ ! -L "$source_app" ] || fail "archive application unavailable"
[ -x "$service/copilot-service" ] && [ ! -L "$service" ] || fail "service bundle unavailable"
for manifest in "$runtime_manifest" "$source_manifest" "$model_manifest"; do
    [ -f "$manifest" ] && [ ! -L "$manifest" ] || fail "provenance manifest unavailable"
done
[ -f "$service/runtime-artifacts.lock.json" ] || fail "service runtime lock missing"
[ -f "$service/bundled-sources.lock.json" ] || fail "service source lock missing"
[ -f "$service/model-assets.lock.json" ] || fail "service model lock missing"
/usr/bin/cmp -s "$runtime_manifest" "$service/runtime-artifacts.lock.json" || \
    fail "runtime manifest differs from bundled service lock"
/usr/bin/cmp -s "$source_manifest" "$service/bundled-sources.lock.json" || \
    fail "source manifest differs from bundled service lock"
/usr/bin/cmp -s "$model_manifest" "$service/model-assets.lock.json" || \
    fail "model manifest differs from bundled service lock"
[ ! -e "$output" ] || fail "output already exists"

output_parent="$(dirname "$output")"
mkdir -p "$output_parent"
stage_root="$(mktemp -d "$output_parent/.meeting-copilot-stage.XXXXXX")"
trap 'rm -rf "$stage_root"' EXIT
staged_app="$stage_root/MeetingCopilot.app"
/usr/bin/ditto "$source_app" "$staged_app"
resources="$staged_app/Contents/Resources"
mkdir -p "$resources"
/usr/bin/ditto "$service" "$resources/copilot-service"
/usr/bin/ditto "$runtime_manifest" "$resources/runtime-artifacts.lock.json"
/usr/bin/ditto "$source_manifest" "$resources/bundled-sources.lock.json"
/usr/bin/ditto "$model_manifest" "$resources/model-assets.lock.json"

if grep -Rqs 'com.apple.security.cs.disable-library-validation' "$staged_app/Contents"; then
    fail "forbidden library-validation entitlement"
fi
script_dir="$(cd "$(dirname "$0")" && pwd)"
bash "$script_dir/../validation/audit-macho.sh" "$staged_app" \
    --require-arch arm64 --max-minos 14.2
mv "$staged_app" "$output"
