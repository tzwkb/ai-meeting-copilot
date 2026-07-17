#!/usr/bin/env bash
set -euo pipefail

app=""
profile="${AMC_NOTARY_PROFILE:-}"
submission_zip=""
output_zip=""

usage() {
    printf 'usage: %s --app PATH [--keychain-profile NAME] --submission-zip PATH --output-zip PATH\n' "$0" >&2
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
        --keychain-profile) [ "$#" -ge 2 ] || { usage; exit 2; }; profile="$2"; shift 2 ;;
        --submission-zip) [ "$#" -ge 2 ] || { usage; exit 2; }; submission_zip="$2"; shift 2 ;;
        --output-zip) [ "$#" -ge 2 ] || { usage; exit 2; }; output_zip="$2"; shift 2 ;;
        *) usage; exit 2 ;;
    esac
done

for value in "$app" "$submission_zip" "$output_zip"; do
    [ -n "$value" ] || { usage; exit 2; }
done
[ -n "$profile" ] || blocked
[ -d "$app" ] && [ ! -L "$app" ] || fail "application unavailable"
[ ! -e "$submission_zip" ] || fail "submission ZIP already exists"
[ ! -e "$output_zip" ] || fail "output ZIP already exists"
mkdir -p "$(dirname "$submission_zip")" "$(dirname "$output_zip")"

script_dir="$(cd "$(dirname "$0")" && pwd)"
audit="$script_dir/../validation/audit-macho.sh"
bash "$audit" "$app" --require-arch arm64 --max-minos 14.2
/usr/bin/codesign --verify --deep --strict --verbose=2 "$app"
/usr/bin/ditto -c -k --keepParent "$app" "$submission_zip"

notary_result="$(mktemp "${TMPDIR:-/tmp}/meeting-copilot-notary.XXXXXX.plist")"
trap 'rm -f "$notary_result" "$output_zip.partial"' EXIT
xcrun notarytool submit "$submission_zip" \
    --keychain-profile "$profile" \
    --wait \
    --output-format plist > "$notary_result"
status="$(/usr/libexec/PlistBuddy -c 'Print :status' "$notary_result" 2>/dev/null)"
submission_id="$(/usr/libexec/PlistBuddy -c 'Print :id' "$notary_result" 2>/dev/null)"
[ "$status" = "Accepted" ] || fail "notarization was not accepted"
printf '%s' "$submission_id" | grep -Eq '^[0-9A-Fa-f-]{36}$' || \
    fail "notary submission ID unavailable"

xcrun stapler staple "$app"
xcrun stapler validate "$app"
/usr/sbin/spctl --assess --type execute --verbose=2 "$app"
/usr/bin/codesign --verify --deep --strict --verbose=2 "$app"
bash "$audit" "$app" --require-arch arm64 --max-minos 14.2
/usr/bin/ditto -c -k --keepParent "$app" "$output_zip.partial"
mv "$output_zip.partial" "$output_zip"
final_sha256="$(/usr/bin/shasum -a 256 "$output_zip" | awk '{print $1}')"
printf '%s' "$final_sha256" | grep -Eq '^[0-9a-f]{64}$' || fail "final ZIP hash unavailable"

evidence="$script_dir/../../docs/validation/release-evidence.json"
temporary_evidence="$evidence.partial"
printf '{"schema_version":1,"status":"notarized","submission_id":"%s","notarized_zip_sha256":"%s"}\n' \
    "$submission_id" "$final_sha256" > "$temporary_evidence"
mv "$temporary_evidence" "$evidence"
