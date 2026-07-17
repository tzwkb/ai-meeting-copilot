#!/usr/bin/env bash
set -euo pipefail

root=""
required_arch=""
max_minos=""
self_test=false
git_tracked=false
script_path="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"

fail() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

usage() {
    printf 'usage: %s ROOT --require-arch ARCH --max-minos VERSION\n' "$0" >&2
    printf '       %s ROOT --git-tracked --require-arch ARCH --max-minos VERSION\n' "$0" >&2
    printf '       %s --self-test --require-arch ARCH --max-minos VERSION\n' "$0" >&2
}

version_gt() {
    awk -v actual="$1" -v maximum="$2" 'BEGIN {
        split(actual, a, "."); split(maximum, b, ".");
        for (i = 1; i <= 3; i++) {
            av = (i in a ? a[i] : 0) + 0; bv = (i in b ? b[i] : 0) + 0;
            if (av > bv) exit 0; if (av < bv) exit 1;
        }
        exit 1;
    }'
}

read_minos() {
    local path="$1" values=""
    if command -v vtool >/dev/null 2>&1; then
        values="$(vtool -show-build "$path" 2>/dev/null | sed -nE 's/^[[:space:]]*minos[[:space:]]+([0-9.]+).*$/\1/p')"
    fi
    if [ -z "$values" ]; then
        values="$(otool -l "$path" 2>/dev/null | awk '
            $1 == "cmd" && ($2 == "LC_BUILD_VERSION" || $2 == "LC_VERSION_MIN_MACOSX") { command = $2; next }
            command == "LC_BUILD_VERSION" && $1 == "minos" { print $2; command = ""; next }
            command == "LC_VERSION_MIN_MACOSX" && $1 == "version" { print $2; command = ""; next }
        ')"
    fi
    printf '%s\n' "$values" | sed '/^$/d' | sort -u
}

audit_file() {
    local path="$1" architectures minos architecture
    architectures="$(lipo -archs "$path" 2>/dev/null)" || fail "cannot enumerate slices: $path"
    [ -n "$architectures" ] || fail "no slices found: $path"
    for architecture in $architectures; do
        [ "$architecture" = "$required_arch" ] || fail "unexpected $architecture slice in $path"
    done
    minos="$(read_minos "$path")"
    [ -n "$minos" ] || fail "missing minimum OS load command: $path"
    [ "$(printf '%s\n' "$minos" | wc -l | tr -d ' ')" = "1" ] || \
        fail "ambiguous minimum OS load command: $path"
    version_gt "$minos" "$max_minos" && fail "$path minos $minos exceeds $max_minos"
    printf 'audited %s (arch=%s minos=%s)\n' "$path" "$required_arch" "$minos"
}

audit_root() {
    local input_root="$1" path
    [ -e "$input_root" ] || fail "path does not exist: $input_root"
    while IFS= read -r -d '' path; do
        if file -b "$path" | grep -q 'Mach-O'; then audit_file "$path"; fi
    done < <(find "$input_root" -type f -print0)
}

audit_git_tracked() {
    local input_root="$1" relative path
    [ -d "$input_root/.git" ] || git -C "$input_root" rev-parse --is-inside-work-tree \
        >/dev/null 2>&1 || fail "not a Git worktree: $input_root"
    while IFS= read -r -d '' relative; do
        path="$input_root/$relative"
        [ -f "$path" ] || continue
        if file -b "$path" | grep -q 'Mach-O'; then audit_file "$path"; fi
    done < <(git -C "$input_root" ls-files -co --exclude-standard -z)
}

run_self_test() {
    local temporary_root compiler tracked_root
    temporary_root="$(mktemp -d)"
    trap "rm -rf '$temporary_root'" EXIT
    compiler="${CC:-clang}"
    command -v "$compiler" >/dev/null 2>&1 || fail "C compiler is required for self-test"
    mkdir -p "$temporary_root/pass/nested" "$temporary_root/fail"
    printf 'int protocol_version(void) { return 1; }\n' > "$temporary_root/test.c"
    "$compiler" -dynamiclib -arch arm64 -mmacosx-version-min=14.2 "$temporary_root/test.c" \
        -o "$temporary_root/pass/nested/renamed-extension.fixture"
    "$compiler" -dynamiclib -arch arm64 -mmacosx-version-min=15.0 "$temporary_root/test.c" \
        -o "$temporary_root/fail/opaque.bin"
    "$script_path" "$temporary_root/pass" --require-arch "$required_arch" --max-minos "$max_minos"
    if "$script_path" "$temporary_root/fail" --require-arch "$required_arch" --max-minos "$max_minos"; then
        fail "high-minimum-OS fixture unexpectedly passed"
    fi
    tracked_root="$temporary_root/tracked"
    mkdir -p "$tracked_root"
    git -C "$tracked_root" init -q
    printf '.build/\n' > "$tracked_root/.gitignore"
    cp "$temporary_root/pass/nested/renamed-extension.fixture" "$tracked_root/pass.fixture"
    mkdir -p "$tracked_root/.build"
    cp "$temporary_root/fail/opaque.bin" "$tracked_root/.build/ignored-cache.bin"
    git -C "$tracked_root" add .gitignore pass.fixture
    "$script_path" "$tracked_root" --git-tracked \
        --require-arch "$required_arch" --max-minos "$max_minos"
    cp "$temporary_root/fail/opaque.bin" "$tracked_root/fail.bin"
    git -C "$tracked_root" add fail.bin
    if "$script_path" "$tracked_root" --git-tracked \
        --require-arch "$required_arch" --max-minos "$max_minos"; then
        fail "tracked high-minimum-OS fixture unexpectedly passed"
    fi
    printf 'Mach-O audit self-test passed\n'
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --self-test) self_test=true; shift ;;
        --git-tracked) git_tracked=true; shift ;;
        --require-arch) [ "$#" -ge 2 ] || { usage; exit 2; }; required_arch="$2"; shift 2 ;;
        --max-minos) [ "$#" -ge 2 ] || { usage; exit 2; }; max_minos="$2"; shift 2 ;;
        -*) usage; exit 2 ;;
        *) [ -z "$root" ] || { usage; exit 2; }; root="$1"; shift ;;
    esac
done
[ -n "$required_arch" ] || { usage; exit 2; }
[ -n "$max_minos" ] || { usage; exit 2; }
if [ "$self_test" = true ]; then
    [ -z "$root" ] && [ "$git_tracked" = false ] || { usage; exit 2; }
    run_self_test
else
    [ -n "$root" ] || { usage; exit 2; }
    if [ "$git_tracked" = true ]; then
        audit_git_tracked "$root"
    else
        audit_root "$root"
    fi
fi
