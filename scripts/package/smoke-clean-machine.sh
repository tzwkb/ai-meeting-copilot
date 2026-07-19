#!/usr/bin/env bash
set -euo pipefail

app=""
notarized_zip=""
script_dir="$(cd "$(dirname "$0")" && pwd)"
evidence_out="$script_dir/../../docs/validation/clean-machine-evidence.json"

usage() {
    printf 'usage: %s --app PATH [--notarized-zip PATH] [--evidence-out PATH]\n' "$0" >&2
}

fail() {
    printf 'error: %s\n' "$1" >&2
    exit 2
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --app) [ "$#" -ge 2 ] || { usage; exit 2; }; app="$2"; shift 2 ;;
        --notarized-zip) [ "$#" -ge 2 ] || { usage; exit 2; }; notarized_zip="$2"; shift 2 ;;
        --evidence-out) [ "$#" -ge 2 ] || { usage; exit 2; }; evidence_out="$2"; shift 2 ;;
        *) usage; exit 2 ;;
    esac
done

[ -n "$app" ] || { usage; exit 2; }
[ -d "$app" ] && [ ! -L "$app" ] || fail "staged app does not exist"
resources="$app/Contents/Resources"
service="$resources/copilot-service/copilot-service"
runtime_profile="$resources/copilot-service/runtime-profile.json"
model_manifest="$resources/model-assets.lock.json"
[ -x "$service" ] || fail "bundled service missing"
[ -f "$runtime_profile" ] || fail "bundled runtime profile missing"
[ -f "$model_manifest" ] || fail "bundled model manifest missing"

for forbidden in torch pandas jupyter IPython pytest hypothesis tests __pycache__; do
    find "$app" -iname "*$forbidden*" -print -quit | grep -q . && \
        fail "forbidden bundled content"
done
find "$app" -type f \( -iname '*.wav' -o -iname '*.m4a' -o -iname '*.mp3' \
    -o -iname '*.ipynb' -o -iname '*.inprogress.md' \) -print -quit | grep -q . && \
    fail "private or development artifact bundled"
if LC_ALL=C grep -IraEq \
    'sk-[A-Za-z0-9_-]{8,}|BEGIN [A-Z ]*PRIVATE KEY|TRANSCRIPT_CANARY|AUDIO_CANARY|KNOWLEDGE_CANARY|SUGGESTION_CANARY' \
    "$app"; then
    fail "sensitive content detected"
fi
find "$app" -type f \( -iname '*.onnx' -o -iname '*.gguf' -o -iname '*.mlmodel' \
    -o -iname '*.mlpackage' \) -print -quit | grep -q . && fail "model data bundled in app"

bash "$script_dir/../validation/audit-macho.sh" --self-test \
    --require-arch arm64 --max-minos 14.2
bash "$script_dir/../validation/audit-macho.sh" "$app" \
    --require-arch arm64 --max-minos 14.2

run_root="$(mktemp -d "${TMPDIR:-/tmp}/Meeting Copilot Smoke.XXXXXX")"
service_pid=""
cleanup() {
    if [ -n "$service_pid" ] && kill -0 "$service_pid" 2>/dev/null; then
        kill "$service_pid" 2>/dev/null || true
        wait "$service_pid" 2>/dev/null || true
    fi
    chmod 0700 "$run_root/read only" 2>/dev/null || true
    rm -rf "$run_root"
}
trap cleanup EXIT
copy_app="$run_root/path with spaces/MeetingCopilot.app"
mkdir -p "$(dirname "$copy_app")" "$run_root/read only"
/usr/bin/ditto "$app" "$copy_app"
chmod 0555 "$run_root/read only"
copied_resources="$copy_app/Contents/Resources"
copied_service="$copied_resources/copilot-service/copilot-service"
copied_profile="$copied_resources/copilot-service/runtime-profile.json"
ready_file="$run_root/ready.jsonl"
error_file="$run_root/service-errors.log"
token="clean-machine-smoke-$RANDOM-$RANDOM"
debug_ready_file="$run_root/debug-ready.jsonl"
debug_error_file="$run_root/debug-errors.log"
set +e
AI_MEETING_COPILOT_SESSION_TOKEN="$token" \
    "$copied_service" --debug-source-profile "$copied_profile" \
    > "$debug_ready_file" 2> "$debug_error_file"
debug_status=$?
set -e
[ "$debug_status" -ne 0 ] || fail "packaged service accepted a debug source profile"
[ ! -s "$debug_ready_file" ] || fail "packaged debug profile emitted a ready line"
(
    cd "$run_root/read only"
    AI_MEETING_COPILOT_SESSION_TOKEN="$token" \
        "$copied_service" \
        > "$ready_file" 2> "$error_file"
) &
service_pid=$!

ready_line=""
attempt=0
while [ "$attempt" -lt 50 ]; do
    attempt=$((attempt + 1))
    if [ -s "$ready_file" ]; then
        ready_line="$(head -n 1 "$ready_file")"
        break
    fi
    kill -0 "$service_pid" 2>/dev/null || fail "packaged service exited before ready"
    sleep 0.1
done
printf '%s' "$ready_line" | grep -Eq \
    '^\{"port":[0-9]+,"protocol_version":1,"runtime_validation_status":"final_validated","service_process_id":[1-9][0-9]*,"type":"ready"\}$' || \
    fail "packaged service ready contract invalid"
port="$(printf '%s' "$ready_line" | sed -E 's/^\{"port":([0-9]+),.*$/\1/')"
AI_MEETING_COPILOT_SESSION_TOKEN="$token" \
    "$copied_service" diagnostics heartbeat --port "$port" || \
    fail "authenticated heartbeat failed"
terminated_pid="$service_pid"
kill "$terminated_pid"
wait "$terminated_pid" || true
service_pid=""
/usr/bin/pgrep -P "$terminated_pid" >/dev/null 2>&1 && fail "orphan service process detected"
kill -0 "$terminated_pid" 2>/dev/null && fail "service process did not terminate"

app_executable="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleExecutable' \
    "$app/Contents/Info.plist")"
app_sha256="$(/usr/bin/shasum -a 256 "$app/Contents/MacOS/$app_executable" | awk '{print $1}')"
os_version="$(/usr/bin/sw_vers -productVersion)"
os_build="$(/usr/bin/sw_vers -buildVersion)"
architecture="$(/usr/bin/uname -m)"
model_sha256=""
zip_sha256=""
status="passed"

if [ -n "$notarized_zip" ]; then
    [ -f "$notarized_zip" ] || fail "notarized ZIP unavailable"
    /usr/bin/unzip -Z1 "$notarized_zip" | grep -Eq '(^|/)MeetingCopilot\.app/' || \
        fail "notarized ZIP does not contain the app"
    xcrun stapler validate "$app"
    /usr/sbin/spctl --assess --type execute --verbose=2 "$app"
    /usr/bin/codesign --verify --deep --strict --verbose=2 "$app"
    zip_sha256="$(/usr/bin/shasum -a 256 "$notarized_zip" | awk '{print $1}')"
    model_root="$HOME/Library/Application Support/AI Meeting Copilot/models"
    "$service" models verify-installed \
        --manifest "$model_manifest" \
        --destination "$model_root" || fail "installed model set invalid"
    profile_hash="$(sed -nE \
        's/.*"runtime_profile_sha256"[[:space:]]*:[[:space:]]*"([0-9a-f]{64})".*/\1/p' \
        "$model_manifest" | head -n 1)"
    model_sha256="$(sed -nE \
        's/.*"artifact_set_sha256"[[:space:]]*:[[:space:]]*"([0-9a-f]{64})".*/\1/p' \
        "$model_manifest" | head -n 1)"
    [ -n "$profile_hash" ] && [ -n "$model_sha256" ] || fail "model identity unavailable"
fi

if [ "$architecture" != "arm64" ] || ! printf '%s' "$os_version" | grep -Eq '^14\.2(?:\.[0-9]+)?$'; then
    status="blocked_min_os_validation"
fi
mkdir -p "$(dirname "$evidence_out")"
temporary_evidence="$evidence_out.partial"
printf '{"schema_version":1,"status":"%s","os_version":"%s","os_build":"%s","architecture":"%s","app_executable_sha256":"%s","model_set_sha256":"%s","notarized_zip_sha256":"%s"}\n' \
    "$status" "$os_version" "$os_build" "$architecture" "$app_sha256" \
    "$model_sha256" "$zip_sha256" > "$temporary_evidence"
mv "$temporary_evidence" "$evidence_out"
[ "$status" = "passed" ] || exit 2
