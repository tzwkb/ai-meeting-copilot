#!/usr/bin/env python3
from __future__ import annotations

import argparse
from collections.abc import Iterator
from contextlib import contextmanager
import ctypes
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import NamedTuple, Never
import uuid


APP_NAME = "MeetingCopilot-Debug.app"
MARKER_KEY = "AIMeetingCopilotDebugRepositoryRootV1"
AUDIO_CAPTURE_USAGE = "Capture meeting audio for live suggestions."
MICROPHONE_USAGE = "Capture your microphone as meeting context."
MICROPHONE_ENTITLEMENT = "com.apple.security.device.audio-input"
RENAME_SWAP = 0x00000002
RUNTIME_PROBE_TIMEOUT_SECONDS = 30.0
XATTR_TIMEOUT_SECONDS = 30.0
RUNTIME_PROBE_SENTINEL = b"amc_debug_runtime_verified_v1\n"
_ALLOWED_SYSTEM_XATTRS = frozenset({"com.apple.provenance"})
_ALLOWED_RUNTIME_SYMLINKS = frozenset(
    {
        Path("python-service/.venv/bin/python"),
        Path("python-service/.venv/bin/python3"),
        Path("python-service/.venv/bin/python3.12"),
    }
)
_SENSITIVE_VALUE = re.compile(
    rb"(?:AMC_API_KEY_CANARY_[A-Za-z0-9_-]+|"
    rb"AMC_RAW_PCM_CANARY_[A-Za-z0-9_-]+|"
    rb"AMC_(?:TRANSCRIPT|SUGGESTION|SOURCE)_CANARY_[A-Za-z0-9_-]+|"
    rb"\bsk-(?:proj-[A-Za-z0-9_-]{20,}|[A-Za-z0-9]{20,})|"
    rb"\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}|"
    rb"\bglpat-[A-Za-z0-9_-]{20,}|\bAKIA[0-9A-Z]{16}|"
    rb"-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)
_RUNTIME_PROBE_SOURCE = """import sys
from pathlib import Path

root = Path(sys.argv[1])
source_root = (root / "python-service/src").resolve(strict=True)
import copilot_service
from copilot_service.config import load_debug_runtime_profile, load_quality_calibration
from copilot_service.debug_runtime import verify_debug_source_artifacts

package_file = Path(copilot_service.__file__).resolve(strict=True)
package_file.relative_to(source_root)

selection = load_debug_runtime_profile(
    root / "config/debug-runtime-profile.json",
    project_root=root,
)
verify_debug_source_artifacts(selection)
load_quality_calibration(
    root / "packaging/adaptive-quality-calibration.json",
    require_final=False,
)
sys.stdout.buffer.write(b"amc_debug_runtime_verified_v1\\n")
"""


class PackageError(Exception):
    pass


class ContentFreeArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        del message
        raise PackageError


class DirectoryIdentity(NamedTuple):
    device: int
    inode: int


class LockHandle(NamedTuple):
    descriptor: int
    path: Path
    identity: DirectoryIdentity


def validate_regular_directory(path: Path) -> None:
    try:
        mode = path.lstat().st_mode
    except OSError as error:
        raise PackageError from error
    if not stat.S_ISDIR(mode):
        raise PackageError


def validate_regular_file(path: Path) -> None:
    try:
        mode = path.lstat().st_mode
    except OSError as error:
        raise PackageError from error
    if not stat.S_ISREG(mode):
        raise PackageError


def validate_executable(path: Path) -> None:
    if not path.is_file():
        raise PackageError
    if not os.access(path, os.X_OK):
        raise PackageError


def ensure_only_expected_app(delivery_directory: Path, expected_name: str) -> None:
    for app in delivery_directory.glob("*.app"):
        if app.name != expected_name:
            raise PackageError


def _directory_identity(path: Path) -> DirectoryIdentity:
    validate_regular_directory(path)
    status = path.lstat()
    return DirectoryIdentity(status.st_dev, status.st_ino)


def _followed_directory_identity(path: Path) -> DirectoryIdentity:
    try:
        status = path.stat()
    except OSError as error:
        raise PackageError from error
    if not stat.S_ISDIR(status.st_mode):
        raise PackageError
    return DirectoryIdentity(status.st_dev, status.st_ino)


def _is_same_or_descendant(candidate: Path, ancestor: Path) -> bool:
    ancestor_identity = _followed_directory_identity(ancestor)
    current = candidate.resolve(strict=True)
    while True:
        if _followed_directory_identity(current) == ancestor_identity:
            return True
        parent = current.parent
        if parent == current:
            return False
        current = parent


def ensure_runtime_is_staged(repository_root: Path, runtime_root: Path) -> None:
    if _is_same_or_descendant(runtime_root, repository_root):
        raise PackageError


def _contains_path(parent: Path, child: Path) -> bool:
    try:
        child.relative_to(parent)
    except ValueError:
        return False
    return True


def _existing_ancestor(path: Path) -> Path:
    current = path
    while not os.path.lexists(current):
        parent = current.parent
        if parent == current:
            raise PackageError
        current = parent
    return current


def _backup_overlaps(backup_root: Path, protected: Path) -> bool:
    backup = backup_root.resolve(strict=False)
    target = protected.resolve(strict=False)
    if _contains_path(backup, target) or _contains_path(target, backup):
        return True
    if not os.path.lexists(protected):
        return False
    target = protected.resolve(strict=True)
    existing_backup = _existing_ancestor(backup_root).resolve(strict=True)
    if _is_same_or_descendant(existing_backup, target):
        return True
    if os.path.lexists(backup_root) and _is_same_or_descendant(target, backup_root):
        return True
    return False


def _existing_paths_overlap(first: Path, second: Path) -> bool:
    first_resolved = first.resolve(strict=True)
    second_resolved = second.resolve(strict=True)
    if _contains_path(first_resolved, second_resolved) or _contains_path(
        second_resolved, first_resolved
    ):
        return True
    return _is_same_or_descendant(first, second) or _is_same_or_descendant(
        second, first
    )


def _validate_backup_location(
    backup_root: Path,
    source_app: Path,
    runtime_root: Path,
    delivery_directory: Path,
    destination: Path,
) -> None:
    if os.path.lexists(backup_root):
        validate_regular_directory(backup_root)
    backup = backup_root.resolve(strict=False)
    delivery = delivery_directory.resolve(strict=True)
    if backup == delivery:
        raise PackageError
    if os.path.lexists(backup_root) and (
        _followed_directory_identity(backup_root)
        == _followed_directory_identity(delivery_directory)
    ):
        raise PackageError
    if any(
        _backup_overlaps(backup_root, protected)
        for protected in (source_app, runtime_root, destination)
    ):
        raise PackageError


def _destination_identity(path: Path) -> DirectoryIdentity | None:
    if not os.path.lexists(path):
        return None
    return _directory_identity(path)


def _validate_destination_identity(
    path: Path,
    expected: DirectoryIdentity | None,
) -> None:
    if expected is None:
        if os.path.lexists(path):
            raise PackageError
        return
    if _destination_identity(path) != expected:
        raise PackageError


def _path_traverses_directory(path: Path, directory: Path) -> bool:
    directory_identity = _followed_directory_identity(directory)
    absolute = path if path.is_absolute() else Path.cwd() / path
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        current /= part
        try:
            status = current.stat()
        except OSError:
            return False
        if (
            stat.S_ISDIR(status.st_mode)
            and DirectoryIdentity(status.st_dev, status.st_ino) == directory_identity
        ):
            return True
    return False


def _is_allowed_runtime_interpreter_path(path: Path, runtime_root: Path) -> bool:
    try:
        status = path.lstat()
    except OSError:
        return False
    identity = DirectoryIdentity(status.st_dev, status.st_ino)
    for relative in _ALLOWED_RUNTIME_SYMLINKS:
        allowed = runtime_root / relative
        try:
            allowed_status = allowed.lstat()
        except OSError:
            continue
        if DirectoryIdentity(allowed_status.st_dev, allowed_status.st_ino) == identity:
            return True
    return False


def _validate_runtime_python_chain(
    python: Path,
    repository_root: Path,
    runtime_root: Path,
) -> None:
    current = python
    seen: set[DirectoryIdentity] = set()
    for _ in range(64):
        if _path_traverses_directory(current, repository_root) or (
            _path_traverses_directory(current, runtime_root)
            and not _is_allowed_runtime_interpreter_path(current, runtime_root)
        ):
            raise PackageError
        try:
            status = current.lstat()
        except OSError as error:
            raise PackageError from error
        if stat.S_ISLNK(status.st_mode):
            identity = DirectoryIdentity(status.st_dev, status.st_ino)
            if identity in seen:
                raise PackageError
            seen.add(identity)
            target = Path(os.readlink(current))
            current = target if target.is_absolute() else current.parent / target
            continue
        if not stat.S_ISREG(status.st_mode) or not os.access(current, os.X_OK):
            raise PackageError
        return
    raise PackageError


def _validate_runtime_layout(repository_root: Path, runtime_root: Path) -> None:
    seen_python = False
    for current, directories, files in os.walk(runtime_root, followlinks=False):
        current_root = Path(current)
        for name in directories:
            path = current_root / name
            try:
                mode = path.lstat().st_mode
            except OSError as error:
                raise PackageError from error
            if not stat.S_ISDIR(mode):
                raise PackageError
        for name in files:
            path = current_root / name
            try:
                status = path.lstat()
            except OSError as error:
                raise PackageError from error
            relative = path.relative_to(runtime_root)
            if stat.S_ISLNK(status.st_mode):
                if status.st_nlink != 1 or relative not in _ALLOWED_RUNTIME_SYMLINKS:
                    raise PackageError
                _validate_runtime_python_chain(path, repository_root, runtime_root)
                if relative == Path("python-service/.venv/bin/python"):
                    seen_python = True
            elif not stat.S_ISREG(status.st_mode) or status.st_nlink != 1:
                raise PackageError
    if not seen_python:
        raise PackageError


def validate_staged_runtime(repository_root: Path, runtime_root: Path) -> None:
    runtime_identity = _directory_identity(runtime_root)
    python = runtime_root / "python-service/.venv/bin/python"
    _validate_runtime_layout(repository_root, runtime_root)
    for relative in (
        "config/debug-runtime-profile.json",
        "config/debug-runtime-profile.schema.json",
        "packaging/adaptive-quality-calibration.json",
        "python-service/src/copilot_service/config.py",
        "python-service/src/copilot_service/debug_runtime.py",
        "python-service/src/copilot_service/__main__.py",
    ):
        validate_regular_file(runtime_root / relative)
    try:
        result = subprocess.run(
            [str(python), "-I", "-B", "-c", _RUNTIME_PROBE_SOURCE, str(runtime_root)],
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd="/",
            env={
                "LANG": "C",
                "LC_ALL": "C",
                "PATH": "/usr/bin:/bin",
                "PYTHONHASHSEED": "0",
            },
            timeout=RUNTIME_PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise PackageError from error
    if (
        result.returncode != 0
        or result.stdout != RUNTIME_PROBE_SENTINEL
        or _directory_identity(runtime_root) != runtime_identity
    ):
        raise PackageError
    try:
        launch = subprocess.run(
            [str(python), "-I", "-B", "-m", "copilot_service", "--version"],
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd="/",
            env={
                "LANG": "C",
                "LC_ALL": "C",
                "PATH": "/usr/bin:/bin",
                "PYTHONHASHSEED": "0",
            },
            timeout=RUNTIME_PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise PackageError from error
    if (
        launch.returncode != 0
        or not launch.stdout
        or len(launch.stdout) > 256
        or b"\x00" in launch.stdout
        or _directory_identity(runtime_root) != runtime_identity
    ):
        raise PackageError


def run(command: list[str], *, require_zero_findings: bool = False) -> None:
    result = subprocess.run(
        command,
        check=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        if require_zero_findings:
            raise PackageError
        raise PackageError


def _run_xattr(path: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            ["/usr/bin/xattr", *arguments, str(path)],
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=XATTR_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise PackageError from error
    if result.returncode != 0:
        raise PackageError
    return result


def _validate_extended_attributes(path: Path) -> None:
    if sys.platform != "darwin":
        return
    result = _run_xattr(path, "-rs")
    for line in result.stdout.splitlines():
        _, separator, attribute = line.rpartition(": ")
        if not separator or attribute not in _ALLOWED_SYSTEM_XATTRS:
            raise PackageError


def _strip_extended_attributes(path: Path) -> None:
    if sys.platform != "darwin":
        return
    _run_xattr(path, "-crs")
    _validate_extended_attributes(path)


def _has_control_characters(value: str) -> bool:
    return any(ord(character) < 32 or 127 <= ord(character) <= 159 for character in value)


def _scan_entry_names(app: Path) -> None:
    for current, directories, files in os.walk(app, followlinks=False):
        current_root = Path(current)
        for name in (*directories, *files):
            relative = (current_root / name).relative_to(app).as_posix()
            if (
                _has_control_characters(relative)
                or _SENSITIVE_VALUE.search(os.fsencode(relative)) is not None
            ):
                raise PackageError


def _atomic_swap_directories(first: Path, second: Path) -> None:
    if sys.platform != "darwin":
        raise OSError(errno.ENOTSUP, "atomic directory exchange unavailable")
    library = ctypes.CDLL(None, use_errno=True)
    try:
        renamex = library.renamex_np
    except AttributeError as error:
        raise OSError(
            errno.ENOTSUP, "atomic directory exchange unavailable"
        ) from error
    renamex.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    renamex.restype = ctypes.c_int
    result = int(renamex(os.fsencode(first), os.fsencode(second), RENAME_SWAP))
    if result != 0:
        code = ctypes.get_errno() or errno.EIO
        raise OSError(code, os.strerror(code))


def _validate_lock_handle(handle: LockHandle) -> None:
    try:
        descriptor_status = os.fstat(handle.descriptor)
        path_status = handle.path.lstat()
    except OSError as error:
        raise PackageError from error
    if (
        not stat.S_ISREG(descriptor_status.st_mode)
        or not stat.S_ISREG(path_status.st_mode)
        or descriptor_status.st_nlink != 1
        or path_status.st_nlink != 1
        or stat.S_IMODE(descriptor_status.st_mode) != 0o600
        or stat.S_IMODE(path_status.st_mode) != 0o600
        or DirectoryIdentity(descriptor_status.st_dev, descriptor_status.st_ino)
        != handle.identity
        or DirectoryIdentity(path_status.st_dev, path_status.st_ino)
        != handle.identity
    ):
        raise PackageError


@contextmanager
def _package_lock(destination: Path) -> Iterator[LockHandle]:
    lock_path = destination.parent / f".{destination.name}.package.lock"
    flags = (
        os.O_RDWR
        | os.O_CREAT
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        descriptor = os.open(lock_path, flags, 0o600)
    except OSError as error:
        raise PackageError from error
    locked = False
    try:
        descriptor_status = os.fstat(descriptor)
        handle = LockHandle(
            descriptor,
            lock_path,
            DirectoryIdentity(descriptor_status.st_dev, descriptor_status.st_ino),
        )
        _validate_lock_handle(handle)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError) as error:
            raise PackageError from error
        locked = True
        _validate_lock_handle(handle)
        yield handle
    finally:
        if locked:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(descriptor)


def update_plist(path: Path, runtime_root: Path) -> None:
    validate_regular_file(path)
    with path.open("rb") as source:
        info = plistlib.load(source)
    if not isinstance(info, dict) or MARKER_KEY in info:
        raise PackageError
    info[MARKER_KEY] = str(runtime_root)
    info["NSAudioCaptureUsageDescription"] = AUDIO_CAPTURE_USAGE
    info["NSMicrophoneUsageDescription"] = MICROPHONE_USAGE
    with path.open("wb") as destination:
        plistlib.dump(info, destination)


def validate_audio_input_entitlements(path: Path) -> None:
    validate_regular_file(path)
    with path.open("rb") as source:
        entitlements = plistlib.load(source)
    if entitlements != {MICROPHONE_ENTITLEMENT: True}:
        raise PackageError


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _attest_app(
    app: Path,
    expected_identity: DirectoryIdentity,
) -> dict[str, tuple[object, ...]]:
    if _directory_identity(app) != expected_identity:
        raise PackageError
    root_status = app.lstat()
    inventory: dict[str, tuple[object, ...]] = {
        ".": (
            "directory",
            root_status.st_dev,
            root_status.st_ino,
            stat.S_IMODE(root_status.st_mode),
        )
    }
    for current, directories, files in os.walk(app, followlinks=False):
        current_root = Path(current)
        for name in sorted(directories):
            path = current_root / name
            relative = path.relative_to(app).as_posix()
            status = path.lstat()
            if stat.S_ISLNK(status.st_mode):
                if status.st_nlink != 1:
                    raise PackageError
                inventory[relative] = (
                    "symlink",
                    status.st_dev,
                    status.st_ino,
                    status.st_nlink,
                    stat.S_IMODE(status.st_mode),
                    os.readlink(path),
                )
            elif stat.S_ISDIR(status.st_mode):
                inventory[relative] = (
                    "directory",
                    status.st_dev,
                    status.st_ino,
                    stat.S_IMODE(status.st_mode),
                )
            else:
                raise PackageError
        for name in sorted(files):
            path = current_root / name
            relative = path.relative_to(app).as_posix()
            status = path.lstat()
            if stat.S_ISLNK(status.st_mode):
                if status.st_nlink != 1:
                    raise PackageError
                inventory[relative] = (
                    "symlink",
                    status.st_dev,
                    status.st_ino,
                    status.st_nlink,
                    stat.S_IMODE(status.st_mode),
                    os.readlink(path),
                )
            elif stat.S_ISREG(status.st_mode):
                if status.st_nlink != 1:
                    raise PackageError
                inventory[relative] = (
                    "file",
                    status.st_dev,
                    status.st_ino,
                    status.st_nlink,
                    stat.S_IMODE(status.st_mode),
                    status.st_size,
                    _sha256_file(path),
                )
            else:
                raise PackageError
    return inventory


def _prepare_staged_app(
    source_app: Path,
    staged_app: Path,
    repository_root: Path,
    runtime_root: Path,
    expected_identity: DirectoryIdentity,
) -> None:
    entitlements = repository_root / "native/Config/MeetingCopilot.entitlements"
    validate_audio_input_entitlements(entitlements)
    run(["/usr/bin/ditto", str(source_app), str(staged_app)])
    if _directory_identity(staged_app) != expected_identity:
        raise PackageError
    update_plist(staged_app / "Contents/Info.plist", runtime_root.resolve())
    _strip_extended_attributes(staged_app)
    _scan_entry_names(staged_app)
    run(
        [
            "/usr/bin/codesign",
            "--force",
            "--deep",
            "--sign",
            "-",
            "--entitlements",
            str(entitlements),
            str(staged_app),
        ]
    )
    run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(staged_app)])
    _validate_extended_attributes(staged_app)
    before_scan = _attest_app(staged_app, expected_identity)
    run(
        [
            str(repository_root / "python-service/.venv/bin/python"),
            "-I",
            "-B",
            str(repository_root / "scripts/validation/scan-sensitive-artifacts.py"),
            str(staged_app),
        ],
        require_zero_findings=True,
    )
    after_scan = _attest_app(staged_app, expected_identity)
    run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(staged_app)])
    if after_scan != before_scan:
        raise PackageError
    _validate_extended_attributes(staged_app)
    _scan_entry_names(staged_app)


def _remove_owned_app(path: Path, identity: DirectoryIdentity) -> None:
    if not os.path.lexists(path):
        return
    try:
        owned = _directory_identity(path) == identity
    except PackageError:
        owned = False
    if owned:
        shutil.rmtree(path, ignore_errors=True)


def _replacement_did_not_happen(
    staged_app: Path,
    destination: Path,
    staged_identity: DirectoryIdentity,
    expected_destination: DirectoryIdentity,
) -> bool:
    try:
        return (
            _destination_identity(staged_app) == staged_identity
            and _destination_identity(destination) == expected_destination
        )
    except PackageError:
        return False


def _package_with_existing_destination(
    source_app: Path,
    repository_root: Path,
    runtime_root: Path,
    destination: Path,
    backup_root: Path,
    lock_handle: LockHandle,
    expected_destination: DirectoryIdentity,
) -> tuple[Path, Path]:
    backup_root.mkdir(parents=True, exist_ok=True)
    validate_regular_directory(backup_root)
    if backup_root.stat().st_dev != destination.parent.stat().st_dev:
        raise PackageError
    backup = backup_root / f"MeetingCopilot-Debug-{uuid.uuid4().hex}.app"
    if os.path.lexists(backup):
        raise PackageError
    staged_identity: DirectoryIdentity | None = None
    stage_is_disposable = True
    try:
        backup.mkdir(mode=0o700)
        staged_identity = _directory_identity(backup)
        _prepare_staged_app(
            source_app,
            backup,
            repository_root,
            runtime_root,
            staged_identity,
        )
        _validate_lock_handle(lock_handle)
        _validate_destination_identity(destination, expected_destination)
        try:
            _atomic_swap_directories(backup, destination)
        except BaseException:
            stage_is_disposable = _replacement_did_not_happen(
                backup,
                destination,
                staged_identity,
                expected_destination,
            )
            raise
        if (
            _destination_identity(destination) != staged_identity
            or _destination_identity(backup) != expected_destination
        ):
            stage_is_disposable = _replacement_did_not_happen(
                backup,
                destination,
                staged_identity,
                expected_destination,
            )
            raise PackageError
        stage_is_disposable = False
        return destination, backup
    finally:
        if stage_is_disposable and staged_identity is not None:
            _remove_owned_app(backup, staged_identity)


def _package_without_existing_destination(
    source_app: Path,
    repository_root: Path,
    runtime_root: Path,
    destination: Path,
    lock_handle: LockHandle,
) -> tuple[Path, None]:
    stage_parent = Path(
        tempfile.mkdtemp(prefix=".meeting-copilot-local-", dir=destination.parent)
    )
    stage_parent_identity = _directory_identity(stage_parent)
    staged_app = stage_parent / APP_NAME
    staged_identity: DirectoryIdentity | None = None
    try:
        staged_app.mkdir(mode=0o700)
        staged_identity = _directory_identity(staged_app)
        _prepare_staged_app(
            source_app,
            staged_app,
            repository_root,
            runtime_root,
            staged_identity,
        )
        _validate_lock_handle(lock_handle)
        _validate_destination_identity(destination, None)
        os.replace(staged_app, destination)
        if _destination_identity(destination) != staged_identity:
            raise PackageError
        return destination, None
    finally:
        if staged_identity is not None:
            _remove_owned_app(staged_app, staged_identity)
        try:
            owned_parent = _directory_identity(stage_parent) == stage_parent_identity
        except PackageError:
            owned_parent = False
        if owned_parent:
            shutil.rmtree(stage_parent, ignore_errors=True)


def package_local_debug_app(
    source_app: Path,
    repository_root: Path,
    runtime_root: Path,
    delivery_directory: Path,
    backup_root: Path,
) -> tuple[Path, Path | None]:
    if any(
        _has_control_characters(os.fspath(path))
        for path in (
            source_app,
            repository_root,
            runtime_root,
            delivery_directory,
            backup_root,
        )
    ):
        raise PackageError
    validate_regular_directory(source_app)
    validate_regular_directory(repository_root)
    validate_regular_directory(runtime_root)
    ensure_runtime_is_staged(repository_root, runtime_root)
    validate_executable(repository_root / "python-service/.venv/bin/python")
    validate_regular_file(
        repository_root / "scripts/validation/scan-sensitive-artifacts.py"
    )
    validate_regular_directory(delivery_directory)
    destination = delivery_directory / APP_NAME
    if _existing_paths_overlap(source_app, runtime_root):
        raise PackageError
    if os.path.lexists(destination):
        validate_regular_directory(destination)
        if _existing_paths_overlap(source_app, destination) or _existing_paths_overlap(
            runtime_root, destination
        ):
            raise PackageError
    validate_staged_runtime(repository_root, runtime_root)
    _validate_backup_location(
        backup_root,
        source_app,
        runtime_root,
        delivery_directory,
        destination,
    )
    with _package_lock(destination) as lock_handle:
        ensure_only_expected_app(delivery_directory, APP_NAME)
        expected_destination = _destination_identity(destination)
        if expected_destination is None:
            return _package_without_existing_destination(
                source_app,
                repository_root,
                runtime_root,
                destination,
                lock_handle,
            )
        return _package_with_existing_destination(
            source_app,
            repository_root,
            runtime_root,
            destination,
            backup_root,
            lock_handle,
            expected_destination,
        )


def parser() -> argparse.ArgumentParser:
    result = ContentFreeArgumentParser(add_help=True)
    result.add_argument("--source-app", required=True, type=Path)
    result.add_argument("--repository-root", required=True, type=Path)
    result.add_argument("--runtime-root", required=True, type=Path)
    result.add_argument("--delivery-directory", required=True, type=Path)
    result.add_argument("--backup-root", type=Path)
    return result


def main(argv: list[str] | None = None) -> int:
    try:
        args = parser().parse_args(argv)
        backup_root = args.backup_root or args.delivery_directory / ".debug-app-backups"
        destination, backup = package_local_debug_app(
            args.source_app,
            args.repository_root,
            args.runtime_root,
            args.delivery_directory,
            backup_root,
        )
    except (OSError, plistlib.InvalidFileException, PackageError):
        print("local_debug_package_failed", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {"destination": str(destination), "backup": str(backup) if backup else None},
            ensure_ascii=True,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
