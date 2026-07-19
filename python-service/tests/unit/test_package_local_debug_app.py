from __future__ import annotations

import json
from pathlib import Path
import plistlib
import stat
import subprocess


REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPOSITORY_ROOT / "scripts" / "dev" / "package-local-debug-app.py"
MARKER_KEY = "AIMeetingCopilotDebugRepositoryRootV1"


def make_source_app(root: Path, *, marker: str | None = None) -> Path:
    app = root / "MeetingCopilot.app"
    executable = app / "Contents" / "MacOS" / "MeetingCopilot"
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    executable.chmod(executable.stat().st_mode | stat.S_IXUSR)
    info = {
        "CFBundleExecutable": "MeetingCopilot",
        "CFBundleIdentifier": "invalid.meeting-copilot.test",
        "CFBundleName": "MeetingCopilot",
        "CFBundlePackageType": "APPL",
    }
    if marker is not None:
        info[MARKER_KEY] = marker
    with (app / "Contents" / "Info.plist").open("wb") as destination:
        plistlib.dump(info, destination)
    return app


def run_packager(
    source_app: Path,
    delivery: Path,
    backup_root: Path,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            str(REPOSITORY_ROOT / "python-service" / ".venv" / "bin" / "python"),
            "-I",
            "-B",
            str(SCRIPT),
            "--source-app",
            str(source_app),
            "--repository-root",
            str(REPOSITORY_ROOT),
            "--delivery-directory",
            str(delivery),
            "--backup-root",
            str(backup_root),
        ],
        check=False,
        capture_output=True,
        text=True,
    )


def test_packages_signed_debug_app_with_repository_marker(tmp_path: Path) -> None:
    source_app = make_source_app(tmp_path / "source")
    delivery = tmp_path / "delivery"
    backup_root = tmp_path / "backups"
    delivery.mkdir()
    backup_root.mkdir()

    result = run_packager(source_app, delivery, backup_root)

    assert result.returncode == 0
    assert result.stderr == ""
    assert json.loads(result.stdout) == {
        "backup": None,
        "destination": str(delivery / "MeetingCopilot-Debug.app"),
    }
    delivered = delivery / "MeetingCopilot-Debug.app"
    with (delivered / "Contents" / "Info.plist").open("rb") as source:
        info = plistlib.load(source)
    assert info[MARKER_KEY] == str(REPOSITORY_ROOT.resolve())
    assert list(delivery.glob("*.app")) == [delivered]
    assert subprocess.run(
        ["codesign", "--verify", "--deep", "--strict", str(delivered)],
        check=False,
    ).returncode == 0


def test_accepts_uv_symlinked_repository_python(tmp_path: Path) -> None:
    assert (REPOSITORY_ROOT / "python-service" / ".venv" / "bin" / "python").is_symlink()
    delivery = tmp_path / "delivery"
    backup_root = tmp_path / "backups"
    delivery.mkdir()
    backup_root.mkdir()

    result = run_packager(
        make_source_app(tmp_path / "source"),
        delivery,
        backup_root,
    )

    assert result.returncode == 0


def test_existing_destination_moves_to_supplied_backup_root(tmp_path: Path) -> None:
    delivery = tmp_path / "delivery"
    backup_root = tmp_path / "backups"
    delivery.mkdir()
    backup_root.mkdir()
    existing = make_source_app(delivery / "existing", marker="previous-root")
    existing.rename(delivery / "MeetingCopilot-Debug.app")

    result = run_packager(make_source_app(tmp_path / "source"), delivery, backup_root)

    assert result.returncode == 0
    backup = Path(json.loads(result.stdout)["backup"])
    assert backup.parent == backup_root
    with (backup / "Contents" / "Info.plist").open("rb") as source:
        assert plistlib.load(source)[MARKER_KEY] == "previous-root"
    assert (delivery / "MeetingCopilot-Debug.app").is_dir()


def test_unrelated_top_level_app_fails_without_mutating_delivery(tmp_path: Path) -> None:
    delivery = tmp_path / "delivery"
    backup_root = tmp_path / "backups"
    delivery.mkdir()
    backup_root.mkdir()
    unrelated = make_source_app(delivery / "unrelated")
    unrelated.rename(delivery / "Other.app")

    result = run_packager(make_source_app(tmp_path / "source"), delivery, backup_root)

    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == "local_debug_package_failed\n"
    assert list(delivery.glob("*.app")) == [delivery / "Other.app"]
    assert list(backup_root.iterdir()) == []
