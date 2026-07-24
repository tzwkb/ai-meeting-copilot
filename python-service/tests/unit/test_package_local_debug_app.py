from __future__ import annotations

import importlib.util
import fcntl
import json
import os
from pathlib import Path
import plistlib
import shutil
import stat
import subprocess
import sys
from types import ModuleType

import pytest


REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPOSITORY_ROOT / "scripts" / "dev" / "package-local-debug-app.py"
MARKER_KEY = "AIMeetingCopilotDebugRepositoryRootV1"
AUDIO_CAPTURE_USAGE = "Capture meeting audio for live suggestions."
MICROPHONE_USAGE = "Capture your microphone as meeting context."
MICROPHONE_ENTITLEMENT = "com.apple.security.device.audio-input"


def load_packager() -> ModuleType:
    spec = importlib.util.spec_from_file_location("package_local_debug_app", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_source_app(root: Path, *, marker: str | None = None) -> Path:
    app = root / "MeetingCopilot.app"
    executable = app / "Contents" / "MacOS" / "MeetingCopilot"
    executable.parent.mkdir(parents=True)
    shutil.copyfile("/usr/bin/true", executable)
    executable.chmod(0o755)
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


def make_runtime_root(root: Path) -> Path:
    runtime_python = root / "python-service/.venv/bin/python"
    runtime_python.parent.mkdir(parents=True)
    base_python = Path(sys.executable).resolve()
    runtime_python.symlink_to(base_python)
    python_version = f"{sys.version_info.major}.{sys.version_info.minor}"
    (root / "python-service/.venv/pyvenv.cfg").write_text(
        "\n".join(
            (
                f"home = {base_python.parent}",
                "include-system-site-packages = true",
                f"version = {python_version}",
                f"executable = {base_python}",
                "",
            )
        ),
        encoding="utf-8",
    )
    runtime_profile = root / "config/debug-runtime-profile.json"
    runtime_profile.parent.mkdir(parents=True)
    runtime_profile.write_text(
        json.dumps({"schema_version": 1, "artifacts": {"fixture": True}}) + "\n",
        encoding="utf-8",
    )
    runtime_schema = root / "config/debug-runtime-profile.schema.json"
    runtime_schema.write_text("{}\n", encoding="utf-8")
    calibration = root / "packaging/adaptive-quality-calibration.json"
    calibration.parent.mkdir(parents=True)
    calibration.write_text(
        json.dumps({"status": "provisional"}) + "\n",
        encoding="utf-8",
    )
    package = root / "python-service/src/copilot_service"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(
        '__version__ = "runtime-fixture-v1"\n', encoding="utf-8"
    )
    (package / "__main__.py").write_text(
        """import sys
from copilot_service import __version__


if sys.argv[1:] != ["--version"]:
    raise SystemExit(2)
print(__version__)
""",
        encoding="utf-8",
    )
    (package / "config.py").write_text(
        """import json
from pathlib import Path


def load_debug_runtime_profile(path, *, project_root):
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    assert document == {"schema_version": 1, "artifacts": {"fixture": True}}
    return {"root": Path(project_root)}


def load_quality_calibration(path, *, require_final):
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    assert document == {"status": "provisional"}
    assert require_final is False
    return document
""",
        encoding="utf-8",
    )
    (package / "debug_runtime.py").write_text(
        """from pathlib import Path


def verify_debug_source_artifacts(selection):
    root = selection["root"]
    assert (Path(root) / "config/debug-runtime-profile.json").is_file()
    return (), ()
""",
        encoding="utf-8",
    )
    site_packages = (
        root
        / f"python-service/.venv/lib/python{python_version}/site-packages"
    )
    site_packages.mkdir(parents=True)
    (site_packages / "_editable_runtime_fixture.pth").write_text(
        f"{root / 'python-service/src'}\n", encoding="utf-8"
    )
    return root


def make_incomplete_runtime_root(root: Path) -> Path:
    runtime_python = root / "python-service/.venv/bin/python"
    runtime_python.parent.mkdir(parents=True)
    runtime_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    runtime_python.chmod(runtime_python.stat().st_mode | stat.S_IXUSR)
    runtime_profile = root / "config/debug-runtime-profile.json"
    runtime_profile.parent.mkdir(parents=True)
    runtime_profile.write_text("{}\n", encoding="utf-8")
    (root / "config/debug-runtime-profile.schema.json").write_text(
        "{}\n", encoding="utf-8"
    )
    calibration = root / "packaging/adaptive-quality-calibration.json"
    calibration.parent.mkdir(parents=True)
    calibration.write_text("{}\n", encoding="utf-8")
    package = root / "python-service/src/copilot_service"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "config.py").write_text("", encoding="utf-8")
    (package / "debug_runtime.py").write_text("", encoding="utf-8")
    return root


def replace_external_tools(
    packager: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(command: list[str], *, require_zero_findings: bool = False) -> None:
        del require_zero_findings
        if command[0] == "/usr/bin/ditto":
            shutil.copytree(
                command[1], command[2], symlinks=True, dirs_exist_ok=True
            )

    monkeypatch.setattr(packager, "run", fake_run)


def fake_swap(first: Path, second: Path) -> None:
    temporary = first.with_name(f".{first.name}.exchange")
    first.rename(temporary)
    second.rename(first)
    temporary.rename(second)


def run_packager(
    source_app: Path,
    delivery: Path,
    backup_root: Path,
    runtime_root: Path,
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
            "--runtime-root",
            str(runtime_root),
            "--delivery-directory",
            str(delivery),
            "--backup-root",
            str(backup_root),
        ],
        check=False,
        capture_output=True,
        text=True,
    )


def test_packages_signed_debug_app_with_runtime_marker(tmp_path: Path) -> None:
    source_app = make_source_app(tmp_path / "source")
    delivery = tmp_path / "delivery"
    backup_root = tmp_path / "backups"
    delivery.mkdir()
    backup_root.mkdir()

    runtime_root = make_runtime_root(tmp_path / "Application Support/DebugRuntime")
    result = run_packager(source_app, delivery, backup_root, runtime_root)

    assert result.returncode == 0
    assert result.stderr == ""
    assert json.loads(result.stdout) == {
        "backup": None,
        "destination": str(delivery / "MeetingCopilot-Debug.app"),
    }
    delivered = delivery / "MeetingCopilot-Debug.app"
    with (delivered / "Contents" / "Info.plist").open("rb") as source:
        info = plistlib.load(source)
    assert info[MARKER_KEY] == str(runtime_root.resolve())
    assert info["NSAudioCaptureUsageDescription"] == AUDIO_CAPTURE_USAGE
    assert info["NSMicrophoneUsageDescription"] == MICROPHONE_USAGE
    assert list(delivery.glob("*.app")) == [delivered]
    assert subprocess.run(
        ["codesign", "--verify", "--deep", "--strict", str(delivered)],
        check=False,
    ).returncode == 0
    entitlements = subprocess.run(
        ["codesign", "-d", "--entitlements", ":-", str(delivered)],
        check=True,
        capture_output=True,
    )
    assert plistlib.loads(entitlements.stdout) == {MICROPHONE_ENTITLEMENT: True}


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
        make_runtime_root(tmp_path / "Application Support/DebugRuntime"),
    )

    assert result.returncode == 0


def test_marker_uses_runtime_root_instead_of_desktop_repository(tmp_path: Path) -> None:
    runtime_root = make_runtime_root(tmp_path / "Application Support/DebugRuntime")
    delivery = tmp_path / "delivery"
    backup_root = tmp_path / "backups"
    delivery.mkdir()
    backup_root.mkdir()

    result = run_packager(
        make_source_app(tmp_path / "source"),
        delivery,
        backup_root,
        runtime_root,
    )

    assert result.returncode == 0
    with (delivery / "MeetingCopilot-Debug.app/Contents/Info.plist").open("rb") as source:
        info = plistlib.load(source)
    assert info[MARKER_KEY] == str(runtime_root.resolve())
    assert info[MARKER_KEY] != str(REPOSITORY_ROOT.resolve())


def test_existing_destination_moves_to_supplied_backup_root(tmp_path: Path) -> None:
    delivery = tmp_path / "delivery"
    backup_root = tmp_path / "backups"
    delivery.mkdir()
    backup_root.mkdir()
    existing = make_source_app(delivery / "existing", marker="previous-root")
    existing.rename(delivery / "MeetingCopilot-Debug.app")

    result = run_packager(
        make_source_app(tmp_path / "source"),
        delivery,
        backup_root,
        make_runtime_root(tmp_path / "Application Support/DebugRuntime"),
    )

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

    result = run_packager(
        make_source_app(tmp_path / "source"),
        delivery,
        backup_root,
        make_runtime_root(tmp_path / "Application Support/DebugRuntime"),
    )

    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == "local_debug_package_failed\n"
    assert list(delivery.glob("*.app")) == [delivery / "Other.app"]
    assert list(backup_root.iterdir()) == []


def test_repository_cannot_be_used_as_runtime_root(tmp_path: Path) -> None:
    delivery = tmp_path / "delivery"
    backup_root = tmp_path / "backups"
    delivery.mkdir()
    backup_root.mkdir()

    result = run_packager(
        make_source_app(tmp_path / "source"),
        delivery,
        backup_root,
        REPOSITORY_ROOT,
    )

    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == "local_debug_package_failed\n"
    assert list(delivery.glob("*.app")) == []
    assert list(backup_root.iterdir()) == []


def test_exit_zero_with_empty_profile_is_not_a_staged_runtime(tmp_path: Path) -> None:
    delivery = tmp_path / "delivery"
    backup_root = tmp_path / "backups"
    delivery.mkdir()
    backup_root.mkdir()

    result = run_packager(
        make_source_app(tmp_path / "source"),
        delivery,
        backup_root,
        make_incomplete_runtime_root(tmp_path / "incomplete-runtime"),
    )

    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == "local_debug_package_failed\n"
    assert list(delivery.glob("*.app")) == []
    assert list(backup_root.iterdir()) == []


@pytest.mark.parametrize("missing", ["editable_pth", "module_entrypoint"])
def test_runtime_must_be_naturally_importable_and_module_launchable(
    tmp_path: Path,
    missing: str,
) -> None:
    runtime = make_runtime_root(tmp_path / "Application Support/DebugRuntime")
    if missing == "editable_pth":
        next(runtime.rglob("_editable_runtime_fixture.pth")).unlink()
    else:
        (runtime / "python-service/src/copilot_service/__main__.py").unlink()
    delivery = tmp_path / "delivery"
    backup_root = tmp_path / "backups"
    delivery.mkdir()
    backup_root.mkdir()

    result = run_packager(
        make_source_app(tmp_path / "source"),
        delivery,
        backup_root,
        runtime,
    )

    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == "local_debug_package_failed\n"
    assert list(delivery.glob("*.app")) == []
    assert list(backup_root.iterdir()) == []


def test_backup_root_equal_to_delivery_is_rejected_without_mutation(
    tmp_path: Path,
) -> None:
    delivery = tmp_path / "delivery"
    delivery.mkdir()
    existing = make_source_app(delivery / "existing", marker="previous-root")
    existing.rename(delivery / "MeetingCopilot-Debug.app")

    result = run_packager(
        make_source_app(tmp_path / "source"),
        delivery,
        delivery,
        make_runtime_root(tmp_path / "Application Support/DebugRuntime"),
    )

    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == "local_debug_package_failed\n"
    assert list(delivery.glob("*.app")) == [
        delivery / "MeetingCopilot-Debug.app"
    ]
    with (
        delivery / "MeetingCopilot-Debug.app/Contents/Info.plist"
    ).open("rb") as source:
        assert plistlib.load(source)[MARKER_KEY] == "previous-root"


@pytest.mark.parametrize(
    "alias_name",
    ["cAFÉrEPOSITORY", "Cafe\N{COMBINING ACUTE ACCENT}Repository"],
)
def test_runtime_inside_repository_via_filesystem_alias_is_rejected(
    tmp_path: Path,
    alias_name: str,
) -> None:
    packager = load_packager()
    repository = tmp_path / "CaféRepository"
    runtime = repository / "DebugRuntime"
    runtime.mkdir(parents=True)
    alias = tmp_path / alias_name / "DebugRuntime"
    if not alias.exists() or not os.path.samefile(alias, runtime):
        pytest.skip("filesystem does not provide this macOS alias behavior")

    with pytest.raises(packager.PackageError):
        packager.ensure_runtime_is_staged(repository, alias)


def test_swap_failure_before_exchange_keeps_existing_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packager = load_packager()
    replace_external_tools(packager, monkeypatch)
    delivery = tmp_path / "delivery"
    backup_root = tmp_path / "backups"
    delivery.mkdir()
    backup_root.mkdir()
    existing = make_source_app(delivery / "existing", marker="previous-root")
    destination = delivery / "MeetingCopilot-Debug.app"
    existing.rename(destination)

    def fail_swap(first: Path, second: Path) -> None:
        del first, second
        raise OSError("injected pre-swap failure")

    monkeypatch.setattr(
        packager,
        "_atomic_swap_directories",
        fail_swap,
        raising=False,
    )

    with pytest.raises(OSError, match="injected pre-swap failure"):
        packager.package_local_debug_app(
            make_source_app(tmp_path / "source"),
            REPOSITORY_ROOT,
            make_runtime_root(tmp_path / "Application Support/DebugRuntime"),
            delivery,
            backup_root,
        )

    with (destination / "Contents/Info.plist").open("rb") as source:
        assert plistlib.load(source)[MARKER_KEY] == "previous-root"
    assert list(delivery.glob("*.app")) == [destination]
    assert list(backup_root.glob("*.app")) == []


def test_interruption_after_exchange_keeps_old_app_as_recoverable_backup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packager = load_packager()
    replace_external_tools(packager, monkeypatch)
    delivery = tmp_path / "delivery"
    backup_root = tmp_path / "backups"
    delivery.mkdir()
    backup_root.mkdir()
    existing = make_source_app(delivery / "existing", marker="previous-root")
    destination = delivery / "MeetingCopilot-Debug.app"
    existing.rename(destination)
    runtime = make_runtime_root(tmp_path / "Application Support/DebugRuntime")

    def swap_then_interrupt(first: Path, second: Path) -> None:
        fake_swap(first, second)
        raise KeyboardInterrupt

    monkeypatch.setattr(
        packager,
        "_atomic_swap_directories",
        swap_then_interrupt,
        raising=False,
    )

    with pytest.raises(KeyboardInterrupt):
        packager.package_local_debug_app(
            make_source_app(tmp_path / "source"),
            REPOSITORY_ROOT,
            runtime,
            delivery,
            backup_root,
        )

    with (destination / "Contents/Info.plist").open("rb") as source:
        assert plistlib.load(source)[MARKER_KEY] == str(runtime.resolve())
    backups = list(backup_root.glob("*.app"))
    assert len(backups) == 1
    with (backups[0] / "Contents/Info.plist").open("rb") as source:
        assert plistlib.load(source)[MARKER_KEY] == "previous-root"
    assert list(delivery.glob("*.app")) == [destination]


def test_source_extended_attributes_are_not_delivered(tmp_path: Path) -> None:
    source_app = make_source_app(tmp_path / "source")
    source_executable = source_app / "Contents/MacOS/MeetingCopilot"
    subprocess.run(
        [
            "/usr/bin/xattr",
            "-w",
            "user.review-secret",
            "AMC_API_KEY_CANARY_XATTR_SOURCE",
            str(source_executable),
        ],
        check=True,
        capture_output=True,
    )
    delivery = tmp_path / "delivery"
    backup_root = tmp_path / "backups"
    delivery.mkdir()
    backup_root.mkdir()

    result = run_packager(
        source_app,
        delivery,
        backup_root,
        make_runtime_root(tmp_path / "Application Support/DebugRuntime"),
    )

    assert result.returncode == 0
    delivered_executable = (
        delivery / "MeetingCopilot-Debug.app/Contents/MacOS/MeetingCopilot"
    )
    attribute = subprocess.run(
        ["/usr/bin/xattr", "-p", "user.review-secret", str(delivered_executable)],
        check=False,
        capture_output=True,
    )
    assert attribute.returncode != 0


def test_sensitive_empty_directory_name_is_rejected(tmp_path: Path) -> None:
    source_app = make_source_app(tmp_path / "source")
    (
        source_app / "Contents/Resources/AMC_API_KEY_CANARY_EMPTY_DIRECTORY"
    ).mkdir(parents=True)
    delivery = tmp_path / "delivery"
    backup_root = tmp_path / "backups"
    delivery.mkdir()
    backup_root.mkdir()

    result = run_packager(
        source_app,
        delivery,
        backup_root,
        make_runtime_root(tmp_path / "Application Support/DebugRuntime"),
    )

    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == "local_debug_package_failed\n"
    assert list(delivery.glob("*.app")) == []
    assert list(backup_root.iterdir()) == []


def test_custom_extended_attribute_added_during_signing_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packager = load_packager()
    delivery = tmp_path / "delivery"
    backup_root = tmp_path / "backups"
    delivery.mkdir()
    backup_root.mkdir()

    def fake_run(command: list[str], *, require_zero_findings: bool = False) -> None:
        del require_zero_findings
        if command[0] == "/usr/bin/ditto":
            shutil.copytree(
                command[1], command[2], symlinks=True, dirs_exist_ok=True
            )
        elif command[:3] == ["/usr/bin/codesign", "--force", "--deep"]:
            executable = Path(command[-1]) / "Contents/MacOS/MeetingCopilot"
            subprocess.run(
                [
                    "/usr/bin/xattr",
                    "-w",
                    "user.signing-secret",
                    "AMC_API_KEY_CANARY_XATTR_SIGNING",
                    str(executable),
                ],
                check=True,
                capture_output=True,
            )

    monkeypatch.setattr(packager, "run", fake_run)

    with pytest.raises(packager.PackageError):
        packager.package_local_debug_app(
            make_source_app(tmp_path / "source"),
            REPOSITORY_ROOT,
            make_runtime_root(tmp_path / "Application Support/DebugRuntime"),
            delivery,
            backup_root,
        )

    assert not (delivery / "MeetingCopilot-Debug.app").exists()
    assert list(backup_root.iterdir()) == []


@pytest.mark.parametrize("overlap", ["source", "runtime", "destination"])
def test_dangerous_backup_overlap_is_rejected_without_mutation(
    tmp_path: Path,
    overlap: str,
) -> None:
    source_app = make_source_app(tmp_path / "source")
    runtime = make_runtime_root(tmp_path / "Application Support/DebugRuntime")
    delivery = tmp_path / "delivery"
    delivery.mkdir()
    existing = make_source_app(delivery / "existing", marker="previous-root")
    destination = delivery / "MeetingCopilot-Debug.app"
    existing.rename(destination)
    backup_root = {
        "source": source_app,
        "runtime": runtime,
        "destination": destination / "Backups",
    }[overlap]

    result = run_packager(source_app, delivery, backup_root, runtime)

    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == "local_debug_package_failed\n"
    with (destination / "Contents/Info.plist").open("rb") as source:
        assert plistlib.load(source)[MARKER_KEY] == "previous-root"
    if overlap == "destination":
        assert not backup_root.exists()
    else:
        assert list(backup_root.glob("MeetingCopilot-Debug-*.app")) == []


def test_nonblocking_package_lock_failure_does_not_mutate_destination(
    tmp_path: Path,
) -> None:
    source_app = make_source_app(tmp_path / "source")
    runtime = make_runtime_root(tmp_path / "Application Support/DebugRuntime")
    delivery = tmp_path / "delivery"
    backup_root = tmp_path / "backups"
    delivery.mkdir()
    backup_root.mkdir()
    existing = make_source_app(delivery / "existing", marker="previous-root")
    destination = delivery / "MeetingCopilot-Debug.app"
    existing.rename(destination)
    lock_path = delivery / ".MeetingCopilot-Debug.app.package.lock"
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        result = run_packager(source_app, delivery, backup_root, runtime)
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)

    assert result.returncode == 2
    with (destination / "Contents/Info.plist").open("rb") as source:
        assert plistlib.load(source)[MARKER_KEY] == "previous-root"
    assert list(backup_root.iterdir()) == []


def test_package_lock_rejects_hardlink_without_chmod_or_app_mutation(
    tmp_path: Path,
) -> None:
    source_app = make_source_app(tmp_path / "source")
    runtime = make_runtime_root(tmp_path / "Application Support/DebugRuntime")
    delivery = tmp_path / "delivery"
    backup_root = tmp_path / "backups"
    delivery.mkdir()
    backup_root.mkdir()
    existing = make_source_app(delivery / "existing", marker="previous-root")
    destination = delivery / "MeetingCopilot-Debug.app"
    existing.rename(destination)
    target = tmp_path / "shared-lock-target"
    target.write_text("owned elsewhere\n", encoding="utf-8")
    target.chmod(0o640)
    os.link(target, delivery / ".MeetingCopilot-Debug.app.package.lock")

    result = run_packager(source_app, delivery, backup_root, runtime)

    assert result.returncode == 2
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    with (destination / "Contents/Info.plist").open("rb") as source:
        assert plistlib.load(source)[MARKER_KEY] == "previous-root"
    assert list(backup_root.iterdir()) == []


def test_destination_identity_change_before_swap_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packager = load_packager()
    delivery = tmp_path / "delivery"
    backup_root = tmp_path / "backups"
    delivery.mkdir()
    backup_root.mkdir()
    existing = make_source_app(delivery / "existing", marker="previous-root")
    destination = delivery / "MeetingCopilot-Debug.app"
    existing.rename(destination)
    displaced = tmp_path / "displaced.app"
    changed = False

    def fake_run(command: list[str], *, require_zero_findings: bool = False) -> None:
        nonlocal changed
        if command[0] == "/usr/bin/ditto":
            shutil.copytree(
                command[1], command[2], symlinks=True, dirs_exist_ok=True
            )
        elif require_zero_findings and not changed:
            destination.rename(displaced)
            attacker = make_source_app(tmp_path / "attacker", marker="attacker-root")
            attacker.rename(destination)
            changed = True

    monkeypatch.setattr(packager, "run", fake_run)

    with pytest.raises(packager.PackageError):
        packager.package_local_debug_app(
            make_source_app(tmp_path / "source"),
            REPOSITORY_ROOT,
            make_runtime_root(tmp_path / "Application Support/DebugRuntime"),
            delivery,
            backup_root,
        )

    with (destination / "Contents/Info.plist").open("rb") as source:
        assert plistlib.load(source)[MARKER_KEY] == "attacker-root"
    with (displaced / "Contents/Info.plist").open("rb") as source:
        assert plistlib.load(source)[MARKER_KEY] == "previous-root"
    assert list(backup_root.iterdir()) == []


def test_scanner_mutation_is_rejected_by_final_signature_verification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packager = load_packager()
    delivery = tmp_path / "delivery"
    backup_root = tmp_path / "backups"
    delivery.mkdir()
    backup_root.mkdir()

    def mutating_run(
        command: list[str],
        *,
        require_zero_findings: bool = False,
    ) -> None:
        if command[0] == "/usr/bin/ditto":
            shutil.copytree(
                command[1], command[2], symlinks=True, dirs_exist_ok=True
            )
        elif command[0] == "/usr/bin/codesign":
            result = subprocess.run(command, check=False, capture_output=True)
            if result.returncode != 0:
                raise packager.PackageError
        elif require_zero_findings:
            executable = Path(command[-1]) / "Contents/MacOS/MeetingCopilot"
            executable.write_text("#!/bin/sh\nexit 9\n", encoding="utf-8")

    monkeypatch.setattr(packager, "run", mutating_run)

    with pytest.raises(packager.PackageError):
        packager.package_local_debug_app(
            make_source_app(tmp_path / "source"),
            REPOSITORY_ROOT,
            make_runtime_root(tmp_path / "Application Support/DebugRuntime"),
            delivery,
            backup_root,
        )

    assert not (delivery / "MeetingCopilot-Debug.app").exists()
    assert list(backup_root.iterdir()) == []


def test_existing_app_prepare_failure_leaves_no_staged_backup(
    tmp_path: Path,
) -> None:
    source_app = make_source_app(tmp_path / "source")
    executable = source_app / "Contents/MacOS/MeetingCopilot"
    executable.write_text(
        "#!/bin/sh\necho sk-abcdefghijklmnopqrstuvwxyz123456\nexit 0\n",
        encoding="utf-8",
    )
    delivery = tmp_path / "delivery"
    backup_root = tmp_path / "backups"
    delivery.mkdir()
    backup_root.mkdir()
    existing = make_source_app(delivery / "existing", marker="previous-root")
    destination = delivery / "MeetingCopilot-Debug.app"
    existing.rename(destination)

    result = run_packager(
        source_app,
        delivery,
        backup_root,
        make_runtime_root(tmp_path / "Application Support/DebugRuntime"),
    )

    assert result.returncode == 2
    with (destination / "Contents/Info.plist").open("rb") as source:
        assert plistlib.load(source)[MARKER_KEY] == "previous-root"
    assert list(backup_root.iterdir()) == []


@pytest.mark.parametrize("field", ["source", "runtime", "delivery", "backup"])
def test_control_characters_in_cli_paths_are_rejected(
    tmp_path: Path,
    field: str,
) -> None:
    source_app = make_source_app(
        tmp_path / ("source\npoison" if field == "source" else "source")
    )
    runtime = make_runtime_root(
        tmp_path
        / (
            "Application Support/DebugRuntime\rpoison"
            if field == "runtime"
            else "Application Support/DebugRuntime"
        )
    )
    delivery = tmp_path / ("delivery\tpoison" if field == "delivery" else "delivery")
    backup_root = tmp_path / ("backups\npoison" if field == "backup" else "backups")
    delivery.mkdir()
    backup_root.mkdir()

    result = run_packager(source_app, delivery, backup_root, runtime)

    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == "local_debug_package_failed\n"
    assert list(delivery.glob("*.app")) == []


def test_runtime_python_symlink_chain_cannot_pass_through_repository_alias(
    tmp_path: Path,
) -> None:
    packager = load_packager()
    repository = tmp_path / "CaféRepository"
    repository.mkdir()
    hop = repository / "interpreter-hop"
    hop.symlink_to(Path(sys.executable).resolve())
    alias_hop = tmp_path / "cAFÉrEPOSITORY/interpreter-hop"
    if not alias_hop.exists() or not os.path.samefile(alias_hop, hop):
        pytest.skip("filesystem does not provide this macOS alias behavior")
    runtime = make_runtime_root(tmp_path / "DebugRuntime")
    runtime_python = runtime / "python-service/.venv/bin/python"
    runtime_python.unlink()
    runtime_python.symlink_to(alias_hop)

    with pytest.raises(packager.PackageError):
        packager.validate_staged_runtime(repository, runtime)


def test_runtime_source_directory_cannot_symlink_back_into_repository_alias(
    tmp_path: Path,
) -> None:
    packager = load_packager()
    repository = tmp_path / "CaféRepository"
    repository.mkdir()
    runtime = make_runtime_root(tmp_path / "DebugRuntime")
    runtime_source = runtime / "python-service/src"
    repository_source = repository / "staged-source"
    runtime_source.rename(repository_source)
    alias_source = tmp_path / "cAFÉrEPOSITORY/staged-source"
    if not alias_source.exists() or not os.path.samefile(
        alias_source, repository_source
    ):
        pytest.skip("filesystem does not provide this macOS alias behavior")
    runtime_source.symlink_to(alias_source, target_is_directory=True)

    with pytest.raises(packager.PackageError):
        packager.validate_staged_runtime(repository, runtime)


def test_scanner_external_hardlink_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packager = load_packager()
    delivery = tmp_path / "delivery"
    backup_root = tmp_path / "backups"
    delivery.mkdir()
    backup_root.mkdir()
    external_link = tmp_path / "outside-executable-link"

    def linking_run(
        command: list[str],
        *,
        require_zero_findings: bool = False,
    ) -> None:
        if command[0] == "/usr/bin/ditto":
            shutil.copytree(
                command[1], command[2], symlinks=True, dirs_exist_ok=True
            )
        elif command[0] == "/usr/bin/codesign":
            result = subprocess.run(command, check=False, capture_output=True)
            if result.returncode != 0:
                raise packager.PackageError
        elif require_zero_findings:
            executable = Path(command[-1]) / "Contents/MacOS/MeetingCopilot"
            os.link(executable, external_link)

    monkeypatch.setattr(packager, "run", linking_run)

    with pytest.raises(packager.PackageError):
        packager.package_local_debug_app(
            make_source_app(tmp_path / "source"),
            REPOSITORY_ROOT,
            make_runtime_root(tmp_path / "Application Support/DebugRuntime"),
            delivery,
            backup_root,
        )

    assert not (delivery / "MeetingCopilot-Debug.app").exists()
    assert list(backup_root.iterdir()) == []


def test_runtime_nested_in_existing_destination_is_rejected_before_swap(
    tmp_path: Path,
) -> None:
    delivery = tmp_path / "delivery"
    backup_root = tmp_path / "backups"
    delivery.mkdir()
    backup_root.mkdir()
    existing = make_source_app(delivery / "existing", marker="previous-root")
    destination = delivery / "MeetingCopilot-Debug.app"
    existing.rename(destination)
    runtime = make_runtime_root(destination / "Contents/DebugRuntime")

    result = run_packager(
        make_source_app(tmp_path / "source"),
        delivery,
        backup_root,
        runtime,
    )

    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == "local_debug_package_failed\n"
    with (destination / "Contents/Info.plist").open("rb") as source:
        assert plistlib.load(source)[MARKER_KEY] == "previous-root"
    assert runtime.is_dir()
    assert list(backup_root.iterdir()) == []
