#!/usr/bin/env python3
import argparse
import json
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Iterable, Sequence

from copilot_service.bench.artifacts import SensitiveArtifactError, scan_sensitive_artifacts


_SECRET_VALUE = re.compile(
    rb"(?:AMC_API_KEY_CANARY_[A-Za-z0-9_-]+|\bsk-[A-Za-z0-9_-]{8,}|"
    rb"\bgh[pousr]_[A-Za-z0-9]{20,}|\bglpat-[A-Za-z0-9_-]{20,}|"
    rb"\bAKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)
_RAW_PCM_CANARY = re.compile(rb"AMC_RAW_PCM_CANARY_[A-Za-z0-9_-]+")
_CONTENT_CANARY = re.compile(
    rb"AMC_(?:TRANSCRIPT|SUGGESTION|SOURCE)_CANARY_[A-Za-z0-9_-]+"
)
_SENSITIVE_SERIALIZED_KEY = re.compile(
    rb"[\"'](?:api_?key|secret|password|transcript_text|suggestion_text|"
    rb"source_text|knowledge_text|audio_path|raw_pcm)[\"']\s*[:=]",
    re.IGNORECASE,
)
_SENSITIVE_ARGUMENT = re.compile(
    rb"(?:^|\s)--(?:api-?key|secret|password|credential|transcript|suggestion|"
    rb"source-text|audio-path|raw-pcm)(?:=|\s)",
    re.IGNORECASE,
)
_LEGACY_NAMES = {
    "environment.json",
    "metrics.json",
    "gate.json",
    "selected-artifact.json",
    "report.md",
}
_APP_PROCESS = re.compile(
    r"(?:MeetingCopilot|AI[- _]Meeting[- _]Copilot|copilot[-_]service|"
    r"NativeIntegrationDriver|(?:^|\s)\S*/python-service(?:/|\s)|"
    r"(?:^|\s)\S*/native/(?:App|Packages)(?:/|\s))",
    re.IGNORECASE,
)


def scan_runtime_surfaces(
    paths: Iterable[Path],
    *,
    authorized_meeting_roots: Sequence[Path] = (),
    authorized_qdrant_roots: Sequence[Path] = (),
) -> list[str]:
    findings: list[str] = []
    meeting_roots = tuple(path.resolve() for path in authorized_meeting_roots)
    qdrant_roots = tuple(path.resolve() for path in authorized_qdrant_roots)
    for path in _files(paths):
        try:
            matched = _scan_file(path)
        except OSError:
            findings.append("artifact_unreadable")
            continue
        resolved = path.resolve()
        meeting_authorized = path.suffix.casefold() == ".md" and _under(
            resolved, meeting_roots
        )
        qdrant_authorized = _under(resolved, qdrant_roots)
        if matched["secret"]:
            findings.append("api_key_or_secret_canary")
        if matched["raw_pcm"]:
            findings.append("raw_pcm_canary")
        if matched["content"] and not (
            meeting_authorized or qdrant_authorized
        ):
            findings.append("meeting_content_canary")
        if matched["serialized_key"]:
            findings.append("sensitive_serialized_field")
        if matched["argument"]:
            findings.append("sensitive_process_argument")
    return findings


def scan_environment_key_snapshots(paths: Iterable[Path]) -> list[str]:
    findings: list[str] = []
    for path in _files(paths):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            findings.append("environment_snapshot_invalid")
            continue
        if isinstance(value, dict):
            if set(value) != {"keys"}:
                findings.append("environment_snapshot_values_forbidden")
                continue
            keys = value["keys"]
        else:
            keys = value
        if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
            findings.append("environment_snapshot_values_forbidden")
    return findings


def scan_process_snapshot(lines: Iterable[str]) -> list[str]:
    findings: list[str] = []
    for line in lines:
        if not _APP_PROCESS.search(line):
            continue
        encoded = line.encode("utf-8", errors="ignore")
        if (
            _SECRET_VALUE.search(encoded)
            or _CONTENT_CANARY.search(encoded)
            or _RAW_PCM_CANARY.search(encoded)
            or _SENSITIVE_ARGUMENT.search(encoded)
        ):
            findings.append("sensitive_process_argument")
    return findings


def default_runtime_paths(root: Path) -> list[Path]:
    home = Path.home()
    candidates = [
        root / "config",
        root / "benchmarks" / "config",
        root / "benchmarks" / "reports",
        root / "docs" / "reports",
        home / "Library" / "Application Support" / "AI Meeting Copilot",
        home / "Library" / "Logs" / "AI Meeting Copilot",
    ]
    crash_root = home / "Library" / "Logs" / "DiagnosticReports"
    if crash_root.is_dir():
        candidates.extend(
            path
            for path in crash_root.iterdir()
            if _APP_PROCESS.search(path.name)
        )
    temporary = Path(tempfile.gettempdir())
    if temporary.is_dir():
        candidates.extend(
            path
            for path in temporary.iterdir()
            if _APP_PROCESS.search(path.name)
        )
    return [path for path in candidates if path.exists()]


def current_app_process_arguments() -> list[str]:
    result = subprocess.run(
        ["/bin/ps", "-axo", "command="],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
        text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise SensitiveArtifactError("process_snapshot_unavailable")
    return result.stdout.splitlines()


def run_self_test() -> bool:
    with tempfile.TemporaryDirectory(prefix="ai-meeting-copilot-scanner-") as raw:
        root = Path(raw)
        unauthorized = root / "runtime.log"
        authorized_meeting = root / "meetings" / "meeting.md"
        authorized_qdrant = root / "qdrant" / "store.bin"
        raw_audio = root / "temporary" / "capture.pcm"
        benign = root / "plan.md"
        environment_keys = root / "environment-keys.json"
        environment_values = root / "environment-values.json"
        authorized_meeting.parent.mkdir()
        authorized_qdrant.parent.mkdir()
        raw_audio.parent.mkdir()
        unauthorized.write_text("AMC_TRANSCRIPT_CANARY_BLOCKED", encoding="utf-8")
        authorized_meeting.write_text("AMC_SUGGESTION_CANARY_ALLOWED", encoding="utf-8")
        authorized_qdrant.write_bytes(b"AMC_SOURCE_CANARY_ALLOWED")
        findings = scan_runtime_surfaces(
            [root],
            authorized_meeting_roots=[authorized_meeting.parent],
            authorized_qdrant_roots=[authorized_qdrant.parent],
        )
        if findings != ["meeting_content_canary"]:
            return False
        unauthorized.write_text("AMC_API_KEY_CANARY_BLOCKED", encoding="utf-8")
        raw_audio.write_bytes(b"\x00AMC_RAW_PCM_CANARY_BLOCKED\x00")
        benign.write_text("Use a task-specific variable name.", encoding="utf-8")
        environment_keys.write_text(
            '{"keys":["PATH","OPENAI_API_KEY"]}', encoding="utf-8"
        )
        environment_values.write_text(
            '{"keys":["PATH"],"values":{"PATH":"forbidden"}}', encoding="utf-8"
        )
        return (
            scan_runtime_surfaces([unauthorized]) == ["api_key_or_secret_canary"]
            and scan_runtime_surfaces([raw_audio]) == ["raw_pcm_canary"]
            and scan_runtime_surfaces([benign]) == []
            and scan_environment_key_snapshots([environment_keys]) == []
            and scan_environment_key_snapshots([environment_values])
            == ["environment_snapshot_values_forbidden"]
            and scan_process_snapshot(
                ["MeetingCopilot --api-key=AMC_API_KEY_CANARY_BLOCKED"]
            ) == ["sensitive_process_argument"]
        )


def _files(paths: Iterable[Path]) -> Iterable[Path]:
    for path in paths:
        if path.is_file():
            yield path
            continue
        if not path.is_dir():
            continue
        for child in path.rglob("*"):
            if child.is_file():
                yield child


def _scan_file(path: Path) -> dict[str, bool]:
    patterns = {
        "secret": _SECRET_VALUE,
        "raw_pcm": _RAW_PCM_CANARY,
        "content": _CONTENT_CANARY,
        "serialized_key": _SENSITIVE_SERIALIZED_KEY,
        "argument": _SENSITIVE_ARGUMENT,
    }
    matched = {name: False for name in patterns}
    tail = b""
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            window = tail + chunk
            for name, pattern in patterns.items():
                if not matched[name] and pattern.search(window):
                    matched[name] = True
            if all(matched.values()):
                break
            tail = window[-512:]
    return matched


def _under(path: Path, roots: Sequence[Path]) -> bool:
    for root in roots:
        try:
            path.relative_to(root)
        except ValueError:
            continue
        return True
    return False


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Reject sensitive runtime artifacts")
    parser.add_argument("paths", nargs="*", type=Path)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--process-snapshot", action="append", type=Path, default=[])
    parser.add_argument("--environment-snapshot", action="append", type=Path, default=[])
    parser.add_argument("--authorized-meeting-root", action="append", type=Path, default=[])
    parser.add_argument("--authorized-qdrant-root", action="append", type=Path, default=[])
    parser.add_argument("--self-test", action="store_true")
    return parser


def main() -> int:
    args = _parser().parse_args()
    if args.self_test:
        return 0 if run_self_test() else 2
    try:
        if args.paths and all(path.name in _LEGACY_NAMES for path in args.paths):
            scan_sensitive_artifacts(args.paths)
            return 0
        paths = args.paths or default_runtime_paths(args.root.resolve())
        findings = scan_runtime_surfaces(
            paths,
            authorized_meeting_roots=args.authorized_meeting_root,
            authorized_qdrant_roots=args.authorized_qdrant_root,
        )
        environment_snapshots = list(args.environment_snapshot)
        if not environment_snapshots:
            environment_snapshots = [
                path
                for path in _files(paths)
                if path.name in {"environment-keys.json", "environment_keys.json"}
            ]
        findings.extend(scan_environment_key_snapshots(environment_snapshots))
        if args.process_snapshot:
            lines: list[str] = []
            for path in args.process_snapshot:
                lines.extend(path.read_text(encoding="utf-8").splitlines())
        else:
            lines = current_app_process_arguments()
        findings.extend(scan_process_snapshot(lines))
    except (OSError, UnicodeError, SensitiveArtifactError):
        return 2
    if findings:
        print(
            json.dumps(
                {"finding_count": len(findings), "finding_codes": sorted(set(findings))},
                ensure_ascii=True,
                sort_keys=True,
            )
        )
        return 2
    print('{"finding_count":0,"finding_codes":[]}')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
