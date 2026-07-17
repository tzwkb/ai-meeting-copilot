#!/usr/bin/env bash
set -euo pipefail

app=""
identity="${AMC_CODESIGN_IDENTITY:-}"

usage() {
    printf 'usage: %s --app PATH [--identity NAME]\n' "$0" >&2
}

blocked() {
    script_dir="$(cd "$(dirname "$0")" && pwd)"
    blocked_root="$script_dir/../../docs/validation/blocked"
    mkdir -p "$blocked_root"
    printf '%s\n' \
        '{"schema_version":1,"status":"blocked","error_code":"blocked_signing_credentials"}' \
        > "$blocked_root/signing.json"
    exit 2
}

fail() {
    printf 'error: %s\n' "$1" >&2
    exit 2
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --app) [ "$#" -ge 2 ] || { usage; exit 2; }; app="$2"; shift 2 ;;
        --identity) [ "$#" -ge 2 ] || { usage; exit 2; }; identity="$2"; shift 2 ;;
        *) usage; exit 2 ;;
    esac
done

[ -n "$app" ] || { usage; exit 2; }
[ -n "$identity" ] || blocked
[ -d "$app" ] && [ ! -L "$app" ] || fail "application unavailable"
script_dir="$(cd "$(dirname "$0")" && pwd)"
audit="$script_dir/../validation/audit-macho.sh"
bash "$audit" "$app" --require-arch arm64 --max-minos 14.2

entitlements="$script_dir/../../native/Config/MeetingCopilot.entitlements"
[ -f "$entitlements" ] || fail "release entitlements unavailable"
grep -q 'com.apple.security.cs.disable-library-validation' "$entitlements" && \
    fail "forbidden library-validation entitlement"

executable_name="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleExecutable' \
    "$app/Contents/Info.plist" 2>/dev/null)" || fail "bundle executable unavailable"
main_executable="$app/Contents/MacOS/$executable_name"
[ -f "$main_executable" ] || fail "bundle executable unavailable"

while IFS= read -r -d '' path; do
    [ "$path" = "$main_executable" ] && continue
    if file -b "$path" | grep -q 'Mach-O'; then
        /usr/bin/codesign --force --sign "$identity" --options runtime --timestamp "$path"
    fi
done < <(find "$app/Contents" -type f -print0)

/usr/bin/codesign --force --sign "$identity" --options runtime --timestamp \
    "$main_executable"
/usr/bin/codesign --force --sign "$identity" --options runtime --timestamp \
    --entitlements "$entitlements" "$app"
/usr/bin/codesign --verify --deep --strict --verbose=2 "$app"

entitlement_dump="$(mktemp "${TMPDIR:-/tmp}/meeting-copilot-entitlements.XXXXXX")"
trap 'rm -f "$entitlement_dump"' EXIT
/usr/bin/codesign -d --entitlements :- "$app" > "$entitlement_dump" 2>/dev/null
grep -q 'com.apple.security.cs.disable-library-validation' "$entitlement_dump" && \
    fail "forbidden library-validation entitlement"
team_id="$(/usr/bin/codesign -dv --verbose=4 "$app" 2>&1 | \
    sed -n 's/^TeamIdentifier=//p')"
[ -n "$team_id" ] || fail "signed app has no Team ID"
while IFS= read -r -d '' path; do
    if file -b "$path" | grep -q 'Mach-O'; then
        nested_team="$(/usr/bin/codesign -dv --verbose=4 "$path" 2>&1 | \
            sed -n 's/^TeamIdentifier=//p')"
        [ "$nested_team" = "$team_id" ] || fail "nested code Team ID mismatch"
    fi
done < <(find "$app/Contents" -type f -print0)
bash "$audit" "$app" --require-arch arm64 --max-minos 14.2
