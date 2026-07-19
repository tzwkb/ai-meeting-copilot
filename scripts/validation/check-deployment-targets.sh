#!/usr/bin/env bash
set -euo pipefail

target="14.2"
root=""
self_test=false
script_path="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"

fail() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

usage() {
    printf 'usage: %s [--root ROOT] [--self-test]\n' "$0" >&2
}

single_value() {
    local values="$1"
    [ -n "$values" ] || return 1
    [ "$(printf '%s\n' "$values" | wc -l | tr -d ' ')" = "1" ] || return 1
    printf '%s\n' "$values"
}

validate_entitlements() {
    local entitlements="$1/native/Config/MeetingCopilot.entitlements"
    local keys
    [ -f "$entitlements" ] || fail "missing $entitlements"
    keys="$(sed -nE 's|^[[:space:]]*<key>([^<]+)</key>[[:space:]]*$|\1|p' "$entitlements")"
    [ "$(single_value "$keys")" = "com.apple.security.device.audio-input" ] || \
        fail "entitlements must grant only audio input"
    grep -A1 'com.apple.security.device.audio-input' "$entitlements" | grep -q '<true/>' || \
        fail "audio input entitlement must be true"
}

validate_root() {
    local input_root="$1"
    local package="$input_root/native/Packages/MeetingCopilotKit/Package.swift"
    local project="$input_root/native/project.yml"
    local base="$input_root/native/Config/Base.xcconfig"
    local package_version project_version base_version release_architecture
    local release_config architecture_assignments include_directives build_settings
    [ -f "$package" ] || fail "missing $package"
    [ -f "$project" ] || fail "missing $project"
    [ -f "$base" ] || fail "missing $base"
    package_version="$(single_value "$(sed -nE 's/.*\.macOS\("([0-9.]+)"\).*/\1/p' "$package")")" || \
        fail "Package.swift must declare one macOS deployment target"
    project_version="$(single_value "$(sed -nE 's/^[[:space:]]*MACOSX_DEPLOYMENT_TARGET:[[:space:]]*([0-9.]+)[[:space:]]*$/\1/p' "$project")")" || \
        fail "project.yml must declare one deployment target"
    base_version="$(single_value "$(sed -nE 's/^[[:space:]]*MACOSX_DEPLOYMENT_TARGET[[:space:]]*=[[:space:]]*([0-9.]+)[[:space:]]*$/\1/p' "$base")")" || \
        fail "Base.xcconfig must declare one deployment target"
    [ "$package_version" = "$target" ] || fail "Package.swift target is $package_version, expected $target"
    [ "$project_version" = "$target" ] || fail "project.yml target is $project_version, expected $target"
    [ "$base_version" = "$target" ] || fail "Base.xcconfig target is $base_version, expected $target"
    grep -qx 'SWIFT_VERSION = 6.0' "$base" || fail "Base.xcconfig must pin Swift 6.0"
    grep -qx 'CODE_SIGN_INJECT_BASE_ENTITLEMENTS = NO' "$base" || \
        fail "Base.xcconfig must disable injected base entitlements"
    grep -qx '#include "Base.xcconfig"' "$input_root/native/Config/Debug.xcconfig" || \
        fail "Debug.xcconfig must include Base.xcconfig"
    grep -qx '#include "Base.xcconfig"' "$input_root/native/Config/Release.xcconfig" || \
        fail "Release.xcconfig must include Base.xcconfig"
    grep -qx 'ENABLE_HARDENED_RUNTIME = YES' "$input_root/native/Config/Release.xcconfig" || \
        fail "Release.xcconfig must enable the hardened runtime"
    release_config="$input_root/native/Config/Release.xcconfig"
    architecture_assignments="$(find "$input_root/native/Config" -type f -name '*.xcconfig' \
        -exec sed -nE '/^[[:space:]]*ARCHS([[:space:]]*|\[[^]]+\][[:space:]]*)=/p' {} +)"
    [ "$architecture_assignments" = "ARCHS = arm64" ] || \
        fail "xcconfig files must contain only one unconditional ARCHS = arm64 assignment"
    include_directives="$(sed -nE '/^[[:space:]]*#include/p' "$release_config")"
    [ "$include_directives" = '#include "Base.xcconfig"' ] || \
        fail "Release.xcconfig must include only Base.xcconfig"
    if grep -Eq '^[[:space:]]*(ARCHS|EXCLUDED_ARCHS)(\[[^]]+\])?[[:space:]]*:' \
        "$project"; then
        fail "project.yml must not override architecture settings"
    fi
    release_architecture="$(single_value "$(sed -nE \
        's/^[[:space:]]*ARCHS[[:space:]]*=[[:space:]]*([^[:space:]]+)[[:space:]]*$/\1/p' \
        "$release_config")")" || \
        fail "Release.xcconfig must declare one architecture"
    [ "$release_architecture" = "arm64" ] || \
        fail "Release.xcconfig must produce arm64-only archives"
    [ -d "$input_root/native/MeetingCopilot.xcodeproj" ] || \
        fail "missing generated Xcode project"
    command -v xcodebuild >/dev/null 2>&1 || fail "xcodebuild is required"
    build_settings="$(xcodebuild \
        -project "$input_root/native/MeetingCopilot.xcodeproj" \
        -target MeetingCopilot \
        -configuration Release \
        -showBuildSettings 2>/dev/null)" || fail "unable to resolve Release build settings"
    release_architecture="$(single_value "$(printf '%s\n' "$build_settings" | sed -nE \
        's/^[[:space:]]*ARCHS[[:space:]]*=[[:space:]]*(.*[^[:space:]])[[:space:]]*$/\1/p')")" || \
        fail "effective Release ARCHS must resolve once"
    [ "$release_architecture" = "arm64" ] || \
        fail "effective Release ARCHS is $release_architecture, expected arm64"
    validate_entitlements "$input_root"
}

run_self_test() {
    local temporary_root case_root
    temporary_root="$(mktemp -d)"
    trap "rm -rf '$temporary_root'" EXIT

    case_root="$temporary_root/baseline"
    mkdir -p "$case_root"
    cp -R "$root/native" "$case_root/native"
    validate_root "$case_root"

    case_root="$temporary_root/package"
    mkdir -p "$case_root"
    cp -R "$root/native" "$case_root/native"
    perl -0pi -e 's/\.macOS\("14\.2"\)/.macOS("15.0")/' \
        "$case_root/native/Packages/MeetingCopilotKit/Package.swift"
    if "$script_path" --root "$case_root"; then fail "Package.swift mutation unexpectedly passed"; fi

    case_root="$temporary_root/project"
    mkdir -p "$case_root"
    cp -R "$root/native" "$case_root/native"
    perl -0pi -e 's/MACOSX_DEPLOYMENT_TARGET: 14\.2/MACOSX_DEPLOYMENT_TARGET: 15.0/' \
        "$case_root/native/project.yml"
    if "$script_path" --root "$case_root"; then fail "project.yml mutation unexpectedly passed"; fi

    case_root="$temporary_root/base"
    mkdir -p "$case_root"
    cp -R "$root/native" "$case_root/native"
    perl -0pi -e 's/MACOSX_DEPLOYMENT_TARGET = 14\.2/MACOSX_DEPLOYMENT_TARGET = 15.0/' \
        "$case_root/native/Config/Base.xcconfig"
    if "$script_path" --root "$case_root"; then fail "Base.xcconfig mutation unexpectedly passed"; fi

    case_root="$temporary_root/release-architecture"
    mkdir -p "$case_root"
    cp -R "$root/native" "$case_root/native"
    sed -i '' '/^ARCHS = arm64$/d' "$case_root/native/Config/Release.xcconfig"
    if "$script_path" --root "$case_root"; then fail "Release architecture mutation unexpectedly passed"; fi

    case_root="$temporary_root/release-architecture-conflict"
    mkdir -p "$case_root"
    cp -R "$root/native" "$case_root/native"
    printf 'ARCHS = x86_64\n' >> "$case_root/native/Config/Release.xcconfig"
    if "$script_path" --root "$case_root"; then
        fail "conflicting Release architecture mutation unexpectedly passed"
    fi

    case_root="$temporary_root/release-architecture-conditional"
    mkdir -p "$case_root"
    cp -R "$root/native" "$case_root/native"
    printf 'ARCHS[sdk=macosx*] = x86_64\n' >> "$case_root/native/Config/Release.xcconfig"
    if "$script_path" --root "$case_root"; then
        fail "conditional Release architecture mutation unexpectedly passed"
    fi

    case_root="$temporary_root/release-architecture-include"
    mkdir -p "$case_root"
    cp -R "$root/native" "$case_root/native"
    printf 'ARCHS = x86_64\n' > "$case_root/native/Config/Override.xcconfig"
    printf '#include "Override.xcconfig"\n' >> "$case_root/native/Config/Release.xcconfig"
    if "$script_path" --root "$case_root"; then
        fail "included Release architecture mutation unexpectedly passed"
    fi

    case_root="$temporary_root/project-architecture"
    mkdir -p "$case_root"
    cp -R "$root/native" "$case_root/native"
    perl -0pi -e \
        's/(PRODUCT_BUNDLE_IDENTIFIER: com\.tzwkb\.meetingcopilot\n)/$1        ARCHS: x86_64\n/' \
        "$case_root/native/project.yml"
    if "$script_path" --root "$case_root"; then
        fail "project architecture mutation unexpectedly passed"
    fi
    printf 'deployment target self-test passed\n'
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --root) [ "$#" -ge 2 ] || { usage; exit 2; }; root="$2"; shift 2 ;;
        --self-test) self_test=true; shift ;;
        *) usage; exit 2 ;;
    esac
done
root="${root:-.}"
[ -d "$root" ] || fail "root does not exist: $root"
if [ "$self_test" = true ]; then
    run_self_test
else
    validate_root "$root"
    printf 'deployment targets validated: %s\n' "$target"
fi
