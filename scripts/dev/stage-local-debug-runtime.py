#!/usr/bin/env python3
from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator
from contextlib import contextmanager
import ctypes
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Any, NamedTuple, Never, cast
import unicodedata


PROFILE_RELATIVE_PATH = Path("config/debug-runtime-profile.json")
PROFILE_SCHEMA_RELATIVE_PATH = Path("config/debug-runtime-profile.schema.json")
QUALITY_CALIBRATION_RELATIVE_PATH = Path(
    "packaging/adaptive-quality-calibration.json"
)
PACKAGE_RELATIVE_PATH = Path("python-service/src/copilot_service")
VENV_RELATIVE_PATH = Path("python-service/.venv")
ARTIFACT_KEYS = (
    "asr_model_manifest",
    "asr_runtime_manifest",
    "embedding_model_manifest",
)
EDITABLE_PTH_NAME = "_editable_impl_ai_meeting_copilot_service.pth"
DIST_INFO_PATTERN = "ai_meeting_copilot_service-*.dist-info"
RENAME_SWAP = 0x00000002
PROBE_TIMEOUT_SECONDS = 30.0
XATTR_TIMEOUT_SECONDS = 30.0
_ALLOWED_VENV_BIN_NAMES = {"python", "python3", "python3.12"}
_ALLOWED_SYMLINKS = {
    Path("python-service/.venv/bin/python"),
    Path("python-service/.venv/bin/python3"),
    Path("python-service/.venv/bin/python3.12"),
}
_SHA256 = re.compile(r"[0-9a-f]{64}")
_ALLOWED_SYSTEM_XATTRS = frozenset({"com.apple.provenance"})
_SENSITIVE_VALUE = re.compile(
    rb"(?:AMC_API_KEY_CANARY_[A-Za-z0-9_-]+|"
    rb"AMC_RAW_PCM_CANARY_[A-Za-z0-9_-]+|"
    rb"AMC_(?:TRANSCRIPT|SUGGESTION|SOURCE)_CANARY_[A-Za-z0-9_-]+|"
    rb"\bsk-(?:proj-[A-Za-z0-9_-]{20,}|[A-Za-z0-9]{20,})|"
    rb"\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}|"
    rb"\bglpat-[A-Za-z0-9_-]{20,}|\bAKIA[0-9A-Z]{16}|"
    rb"-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)
_PROBE_SOURCE = """import sys
from pathlib import Path

stage = Path(sys.argv[1])
sys.path.insert(0, str(stage / "python-service/src"))
from copilot_service.config import load_debug_runtime_profile, load_quality_calibration
from copilot_service.debug_runtime import verify_debug_source_artifacts

selection = load_debug_runtime_profile(
    stage / "config/debug-runtime-profile.json",
    project_root=stage,
)
verify_debug_source_artifacts(selection)
load_quality_calibration(
    stage / "packaging/adaptive-quality-calibration.json",
    require_final=False,
)
"""


class StageError(Exception):
    pass


class ContentFreeArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        del message
        raise StageError


class VerifiedCopy(NamedTuple):
    source: Path
    destination_relative: Path
    size: int
    sha256: str


class VerifiedArtifact(NamedTuple):
    manifest: VerifiedCopy
    payloads: tuple[VerifiedCopy, ...]


ProbeRunner = Callable[[Path], None]


class DirectoryIdentity(NamedTuple):
    device: int
    inode: int


class LockHandle(NamedTuple):
    descriptor: int
    path: Path
    identity: DirectoryIdentity


def _require_real_directory(path: Path) -> None:
    try:
        mode = path.lstat().st_mode
    except OSError as error:
        raise StageError from error
    if not stat.S_ISDIR(mode):
        raise StageError


def _require_real_file(path: Path) -> None:
    try:
        mode = path.lstat().st_mode
    except OSError as error:
        raise StageError from error
    if not stat.S_ISREG(mode):
        raise StageError


def _normalized_path_parts(path: Path) -> tuple[str, ...]:
    return tuple(
        unicodedata.normalize("NFD", part).casefold() for part in path.parts
    )


def _contains_path(parent: Path, child: Path) -> bool:
    parent_parts = _normalized_path_parts(parent)
    child_parts = _normalized_path_parts(child)
    if child_parts[: len(parent_parts)] == parent_parts:
        return True
    try:
        parent_status = parent.stat()
    except FileNotFoundError:
        return False
    except OSError as error:
        raise StageError from error
    parent_identity = DirectoryIdentity(parent_status.st_dev, parent_status.st_ino)
    current = child
    while True:
        try:
            status = current.stat()
        except FileNotFoundError:
            pass
        except OSError as error:
            raise StageError from error
        else:
            if DirectoryIdentity(status.st_dev, status.st_ino) == parent_identity:
                return True
        ancestor = current.parent
        if ancestor == current:
            return False
        current = ancestor


def _contains_path_lexically(parent: Path, child: Path) -> bool:
    parent_parts = _normalized_path_parts(parent)
    child_parts = _normalized_path_parts(child)
    return child_parts[: len(parent_parts)] == parent_parts


def _paths_overlap(first: Path, second: Path) -> bool:
    return (
        _contains_path(first, second)
        or _contains_path(second, first)
        or _contains_path_lexically(first, second)
        or _contains_path_lexically(second, first)
    )


def _has_control_characters(value: str) -> bool:
    return any(ord(character) < 32 or 127 <= ord(character) <= 159 for character in value)


def _canonical_paths(
    repository_root: Path,
    destination: Path,
    backup_root: Path,
) -> tuple[Path, Path, Path]:
    if any(
        _has_control_characters(os.fspath(path))
        for path in (repository_root, destination, backup_root)
    ):
        raise StageError
    _require_real_directory(repository_root)
    _require_real_directory(destination.parent)
    if destination.is_symlink() or backup_root.is_symlink():
        raise StageError
    repository = repository_root.resolve(strict=True)
    destination_parent = destination.parent.resolve(strict=True)
    canonical_destination = destination_parent / destination.name
    canonical_backup = backup_root.resolve(strict=False)
    if (
        _paths_overlap(repository, canonical_destination)
        or _paths_overlap(repository, canonical_backup)
        or _paths_overlap(canonical_destination, canonical_backup)
    ):
        raise StageError
    return repository, canonical_destination, canonical_backup


def _directory_identity(path: Path) -> DirectoryIdentity:
    _require_real_directory(path)
    status = path.lstat()
    return DirectoryIdentity(status.st_dev, status.st_ino)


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
            raise StageError
        return
    if _destination_identity(path) != expected:
        raise StageError


def _load_json_object(path: Path) -> dict[str, Any]:
    _require_real_file(path)
    value: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise StageError
    return cast(dict[str, Any], value)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _relative_path(value: object) -> PurePosixPath:
    if (
        not isinstance(value, str)
        or not value
        or "\\" in value
        or _has_control_characters(value)
    ):
        raise StageError
    relative = PurePosixPath(value)
    if (
        relative.is_absolute()
        or not relative.parts
        or relative.as_posix() != value
        or any(part in {"", ".", ".."} for part in relative.parts)
    ):
        raise StageError
    return relative


def _real_relative_file(root: Path, relative: PurePosixPath) -> Path:
    _require_real_directory(root)
    current = root
    try:
        for index, part in enumerate(relative.parts):
            current /= part
            mode = current.lstat().st_mode
            if stat.S_ISLNK(mode):
                raise StageError
            if index < len(relative.parts) - 1:
                if not stat.S_ISDIR(mode):
                    raise StageError
            elif not stat.S_ISREG(mode):
                raise StageError
        resolved_root = root.resolve(strict=True)
        resolved = current.resolve(strict=True)
        resolved.relative_to(resolved_root)
    except (OSError, ValueError) as error:
        raise StageError from error
    return current


def _verified_copy(
    source: Path,
    destination_relative: Path,
    *,
    expected_size: object,
    expected_sha256: object,
) -> VerifiedCopy:
    if (
        type(expected_size) is not int
        or expected_size < 0
        or not isinstance(expected_sha256, str)
        or _SHA256.fullmatch(expected_sha256) is None
    ):
        raise StageError
    _require_real_file(source)
    if source.stat().st_size != expected_size or _sha256_file(source) != expected_sha256:
        raise StageError
    return VerifiedCopy(
        source=source,
        destination_relative=destination_relative,
        size=expected_size,
        sha256=expected_sha256,
    )


def _load_artifacts(
    repository_root: Path,
    profile: dict[str, Any],
) -> tuple[VerifiedArtifact, ...]:
    artifacts = profile.get("artifacts")
    if not isinstance(artifacts, dict):
        raise StageError
    verified: list[VerifiedArtifact] = []
    for key in ARTIFACT_KEYS:
        entry = artifacts.get(key)
        if not isinstance(entry, dict):
            raise StageError
        manifest_relative = _relative_path(entry.get("path"))
        manifest_source = _real_relative_file(repository_root, manifest_relative)
        manifest_copy = _verified_copy(
            manifest_source,
            Path(*manifest_relative.parts),
            expected_size=manifest_source.stat().st_size,
            expected_sha256=entry.get("sha256"),
        )
        document = _load_json_object(manifest_source)
        artifact: object = (
            document if key == "embedding_model_manifest" else document.get("artifact")
        )
        if not isinstance(artifact, dict):
            raise StageError
        files = artifact.get("files")
        if not isinstance(files, list) or not files:
            raise StageError
        payload_directory_name = (
            "files" if key == "embedding_model_manifest" else "extracted"
        )
        payload_root = manifest_source.parent / payload_directory_name
        _require_real_directory(payload_root)
        payloads: list[VerifiedCopy] = []
        seen: set[str] = set()
        for raw_file in files:
            if not isinstance(raw_file, dict) or set(raw_file) != {
                "path",
                "size",
                "sha256",
            }:
                raise StageError
            payload_relative = _relative_path(raw_file.get("path"))
            payload_key = payload_relative.as_posix()
            if payload_key in seen:
                raise StageError
            seen.add(payload_key)
            payload_source = _real_relative_file(payload_root, payload_relative)
            destination_relative = (
                Path(*manifest_relative.parent.parts)
                / payload_directory_name
                / Path(*payload_relative.parts)
            )
            payloads.append(
                _verified_copy(
                    payload_source,
                    destination_relative,
                    expected_size=raw_file.get("size"),
                    expected_sha256=raw_file.get("sha256"),
                )
            )
        verified.append(
            VerifiedArtifact(manifest=manifest_copy, payloads=tuple(payloads))
        )
    return tuple(verified)


def _copy_directory(
    source: Path,
    destination: Path,
    *,
    ignore: Callable[[str, list[str]], set[str]] | None = None,
) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        source,
        destination,
        symlinks=True,
        ignore=ignore,
        copy_function=shutil.copy,
    )


def _bytecode_ignore(directory: str, names: list[str]) -> set[str]:
    del directory
    return {
        name
        for name in names
        if name == "__pycache__" or name.endswith((".pyc", ".pyo"))
    }


def _lexically_absolute(path: Path) -> Path:
    return Path(os.path.abspath(os.path.normpath(os.fspath(path))))


def _resolve_checked_symlink(
    path: Path,
    stage: Path,
    forbidden_roots: tuple[Path, ...],
) -> Path:
    try:
        initial_target_text = os.readlink(path)
    except OSError as error:
        raise StageError from error
    if _has_control_characters(initial_target_text):
        raise StageError
    initial_target = Path(initial_target_text)
    if initial_target.is_absolute() and _contains_path(stage, initial_target):
        raise StageError
    unresolved = _lexically_absolute(
        initial_target if initial_target.is_absolute() else path.parent / initial_target
    )
    current = Path(unresolved.anchor)
    pending = list(unresolved.parts[1:])
    followed = 0
    while pending:
        current /= pending.pop(0)
        try:
            status = current.lstat()
        except OSError as error:
            raise StageError from error
        is_symlink = stat.S_ISLNK(status.st_mode)
        if (
            (is_symlink or not pending)
            and not _contains_path_lexically(stage, current)
            and any(_contains_path(root, current) for root in forbidden_roots)
        ):
            raise StageError
        if not is_symlink:
            continue
        followed += 1
        if followed > 64:
            raise StageError
        try:
            target_text = os.readlink(current)
        except OSError as error:
            raise StageError from error
        if _has_control_characters(target_text):
            raise StageError
        target = Path(target_text)
        if target.is_absolute() and _contains_path(stage, target):
            raise StageError
        replacement = target if target.is_absolute() else current.parent / target
        unresolved = _lexically_absolute(replacement.joinpath(*pending))
        current = Path(unresolved.anchor)
        pending = list(unresolved.parts[1:])
    return current


def _validate_symlink_layout(
    stage: Path,
    repository_root: Path,
    forbidden_roots: tuple[Path, ...] = (),
) -> None:
    for current, directories, files in os.walk(stage, followlinks=False):
        current_root = Path(current)
        for name in directories:
            if (current_root / name).is_symlink():
                raise StageError
        for name in files:
            path = current_root / name
            if not path.is_symlink():
                continue
            relative = path.relative_to(stage)
            if relative not in _ALLOWED_SYMLINKS:
                raise StageError
            try:
                resolved = _resolve_checked_symlink(
                    path,
                    stage,
                    (repository_root, *forbidden_roots),
                )
                mode = resolved.lstat().st_mode
            except (OSError, RuntimeError) as error:
                raise StageError from error
            if (
                not stat.S_ISREG(mode)
                or not os.access(resolved, os.X_OK)
            ):
                raise StageError


def _prune_venv_bin(stage: Path) -> None:
    bin_directory = stage / VENV_RELATIVE_PATH / "bin"
    _require_real_directory(bin_directory)
    with os.scandir(bin_directory) as entries:
        for entry in entries:
            if entry.name in _ALLOWED_VENV_BIN_NAMES:
                continue
            path = Path(entry.path)
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                path.unlink()
            else:
                shutil.rmtree(path)


def _copy_verified_file(item: VerifiedCopy, stage: Path) -> None:
    _require_real_file(item.source)
    if item.source.stat().st_size != item.size or _sha256_file(item.source) != item.sha256:
        raise StageError
    destination = stage / item.destination_relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(item.source, destination, follow_symlinks=False)
    _require_real_file(destination)
    if destination.stat().st_size != item.size or _sha256_file(destination) != item.sha256:
        raise StageError


def _rewrite_editable_metadata(stage: Path, destination: Path) -> None:
    site_packages = stage / VENV_RELATIVE_PATH
    editable_candidates = list(
        site_packages.glob(f"lib/python*/site-packages/{EDITABLE_PTH_NAME}")
    )
    if len(editable_candidates) != 1:
        raise StageError
    editable = editable_candidates[0]
    _require_real_file(editable)
    editable.write_text(
        f"{(destination / 'python-service/src').resolve()}\n",
        encoding="utf-8",
    )

    direct_url_candidates = list(
        site_packages.glob(
            f"lib/python*/site-packages/{DIST_INFO_PATTERN}/direct_url.json"
        )
    )
    if len(direct_url_candidates) != 1:
        raise StageError
    direct_url = direct_url_candidates[0]
    value = _load_json_object(direct_url)
    value["url"] = (destination / "python-service").resolve().as_uri()
    direct_url.write_text(
        json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        + "\n",
        encoding="utf-8",
    )


def _iter_stage_entries(stage: Path) -> Iterator[Path]:
    for current, directories, files in os.walk(stage, followlinks=False):
        current_root = Path(current)
        for name in directories:
            candidate = current_root / name
            if candidate.is_symlink():
                yield candidate
        for name in files:
            yield current_root / name


def _iter_stage_nodes(stage: Path) -> Iterator[Path]:
    for current, directories, files in os.walk(stage, followlinks=False):
        current_root = Path(current)
        for name in directories:
            yield current_root / name
        for name in files:
            yield current_root / name


def _attest_stage(
    stage: Path,
    expected_identity: DirectoryIdentity,
) -> dict[str, tuple[object, ...]]:
    if _directory_identity(stage) != expected_identity:
        raise StageError
    root_status = stage.lstat()
    inventory: dict[str, tuple[object, ...]] = {
        ".": (
            "directory",
            root_status.st_dev,
            root_status.st_ino,
            stat.S_IMODE(root_status.st_mode),
        )
    }
    for current, directories, files in os.walk(stage, followlinks=False):
        current_root = Path(current)
        for name in sorted(directories):
            path = current_root / name
            relative = path.relative_to(stage).as_posix()
            status = path.lstat()
            if stat.S_ISLNK(status.st_mode):
                raise StageError
            if not stat.S_ISDIR(status.st_mode):
                raise StageError
            inventory[relative] = (
                "directory",
                status.st_dev,
                status.st_ino,
                stat.S_IMODE(status.st_mode),
            )
        for name in sorted(files):
            path = current_root / name
            relative = path.relative_to(stage).as_posix()
            status = path.lstat()
            if stat.S_ISLNK(status.st_mode):
                if status.st_nlink != 1:
                    raise StageError
                try:
                    resolved = path.resolve(strict=True)
                except (OSError, RuntimeError) as error:
                    raise StageError from error
                target_status = resolved.lstat()
                if not stat.S_ISREG(target_status.st_mode):
                    raise StageError
                inventory[relative] = (
                    "symlink",
                    status.st_dev,
                    status.st_ino,
                    stat.S_IMODE(status.st_mode),
                    os.readlink(path),
                    target_status.st_dev,
                    target_status.st_ino,
                    stat.S_IMODE(target_status.st_mode),
                    target_status.st_nlink,
                    target_status.st_size,
                    _sha256_file(resolved),
                )
            elif stat.S_ISREG(status.st_mode):
                if status.st_nlink != 1:
                    raise StageError
                inventory[relative] = (
                    "file",
                    status.st_dev,
                    status.st_ino,
                    stat.S_IMODE(status.st_mode),
                    status.st_size,
                    _sha256_file(path),
                )
            else:
                raise StageError
    return inventory


def _file_contains(path: Path, pattern: re.Pattern[bytes]) -> bool:
    tail = b""
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            window = tail + chunk
            if pattern.search(window) is not None:
                return True
            tail = window[-512:]
    return False


def _entry_contains_bytes(path: Path, value: bytes) -> bool:
    if path.is_symlink():
        return value in os.fsencode(os.readlink(path))
    _require_real_file(path)
    tail = b""
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            window = tail + chunk
            if value in window:
                return True
            tail = window[-max(len(value) - 1, 0) :]
    return False


def _assert_repository_path_absent(
    stage: Path,
    repository_root: Path,
) -> None:
    repository_bytes = os.fsencode(repository_root.resolve(strict=True))
    for path in _iter_stage_entries(stage):
        if _entry_contains_bytes(path, repository_bytes):
            raise StageError


def _scan_non_model_stage(
    stage: Path,
    model_payloads: frozenset[Path] = frozenset(),
) -> None:
    for path in _iter_stage_nodes(stage):
        try:
            relative = path.relative_to(stage)
        except ValueError as error:
            raise StageError from error
        encoded_relative = os.fsencode(relative.as_posix())
        if (
            _has_control_characters(relative.as_posix())
            or _SENSITIVE_VALUE.search(encoded_relative) is not None
        ):
            raise StageError
        if relative in model_payloads:
            continue
        if path.is_dir() and not path.is_symlink():
            continue
        if path.is_symlink():
            if _SENSITIVE_VALUE.search(os.fsencode(os.readlink(path))) is not None:
                raise StageError
            continue
        _require_real_file(path)
        if _file_contains(path, _SENSITIVE_VALUE):
            raise StageError


def _run_xattr(stage: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            ["/usr/bin/xattr", *arguments, str(stage)],
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=XATTR_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise StageError from error
    if result.returncode != 0:
        raise StageError
    return result


def _validate_extended_attributes(stage: Path) -> None:
    if sys.platform != "darwin":
        return
    result = _run_xattr(stage, "-rs")
    for line in result.stdout.splitlines():
        _, separator, attribute = line.rpartition(": ")
        if not separator or attribute not in _ALLOWED_SYSTEM_XATTRS:
            raise StageError


def _strip_extended_attributes(stage: Path) -> None:
    if sys.platform != "darwin":
        return
    _run_xattr(stage, "-crs")
    _validate_extended_attributes(stage)


def _run_stage_probe(stage: Path) -> None:
    python = stage / VENV_RELATIVE_PATH / "bin/python"
    if not python.is_file() or not os.access(python, os.X_OK):
        raise StageError
    try:
        result = subprocess.run(
            [str(python), "-I", "-B", "-c", _PROBE_SOURCE, str(stage)],
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd="/",
            env={
                "LANG": "C",
                "LC_ALL": "C",
                "PATH": "/usr/bin:/bin",
                "PYTHONHASHSEED": "0",
            },
            timeout=PROBE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as error:
        raise StageError from error
    if result.returncode != 0:
        raise StageError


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
        raise StageError from error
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
        raise StageError


@contextmanager
def _stage_lock(destination: Path) -> Iterator[LockHandle]:
    lock_path = destination.parent / f".{destination.name}.stage.lock"
    flags = (
        os.O_RDWR
        | os.O_CREAT
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        descriptor = os.open(lock_path, flags, 0o600)
    except OSError as error:
        raise StageError from error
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
            raise StageError from error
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


def _stage_local_debug_runtime_locked(
    repository_root: Path,
    destination: Path,
    backup_root: Path,
    probe_runner: ProbeRunner,
    lock_handle: LockHandle,
    expected_destination: DirectoryIdentity | None,
) -> tuple[Path, Path | None]:
    profile_path = repository_root / PROFILE_RELATIVE_PATH
    profile = _load_json_object(profile_path)
    profile_schema_path = repository_root / PROFILE_SCHEMA_RELATIVE_PATH
    quality_calibration_path = repository_root / QUALITY_CALIBRATION_RELATIVE_PATH
    _require_real_file(profile_schema_path)
    _require_real_file(quality_calibration_path)
    _require_real_directory(repository_root / VENV_RELATIVE_PATH)
    _require_real_directory(repository_root / PACKAGE_RELATIVE_PATH)
    artifacts = _load_artifacts(repository_root, profile)
    replacing = expected_destination is not None
    backup: Path | None = None
    if replacing:
        backup_root.mkdir(parents=True, exist_ok=True)
        _require_real_directory(backup_root)
        if backup_root.resolve(strict=True) != backup_root:
            raise StageError
        if backup_root.stat().st_dev != destination.parent.stat().st_dev:
            raise StageError
        stage = Path(
            tempfile.mkdtemp(
                prefix=f"{destination.name}-",
                suffix=".backup",
                dir=backup_root,
            )
        )
        backup = stage
    else:
        stage = Path(
            tempfile.mkdtemp(
                prefix=f".{destination.name}.stage-",
                dir=destination.parent,
            )
        )
    stage_identity = _directory_identity(stage)
    stage_is_disposable = True
    try:
        _copy_directory(
            repository_root / VENV_RELATIVE_PATH,
            stage / VENV_RELATIVE_PATH,
            ignore=_bytecode_ignore,
        )
        _copy_directory(
            repository_root / PACKAGE_RELATIVE_PATH,
            stage / PACKAGE_RELATIVE_PATH,
            ignore=_bytecode_ignore,
        )
        _validate_symlink_layout(stage, repository_root, (destination, backup_root))
        _prune_venv_bin(stage)
        for source, relative in (
            (profile_path, PROFILE_RELATIVE_PATH),
            (profile_schema_path, PROFILE_SCHEMA_RELATIVE_PATH),
            (quality_calibration_path, QUALITY_CALIBRATION_RELATIVE_PATH),
        ):
            _require_real_file(source)
            destination_file = stage / relative
            destination_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(source, destination_file, follow_symlinks=False)
            _require_real_file(destination_file)
        for artifact in artifacts:
            _copy_verified_file(artifact.manifest, stage)
            for payload in artifact.payloads:
                _copy_verified_file(payload, stage)
        _rewrite_editable_metadata(stage, destination)
        _strip_extended_attributes(stage)
        _validate_symlink_layout(stage, repository_root, (destination, backup_root))
        model_payloads = frozenset(
            payload.destination_relative
            for index in (0, 2)
            for payload in artifacts[index].payloads
        )
        _assert_repository_path_absent(stage, repository_root)
        _scan_non_model_stage(stage, model_payloads)
        before_probe = _attest_stage(stage, stage_identity)
        probe_runner(stage)
        after_probe = _attest_stage(stage, stage_identity)
        if after_probe != before_probe:
            raise StageError
        _validate_symlink_layout(stage, repository_root, (destination, backup_root))
        _validate_extended_attributes(stage)
        _assert_repository_path_absent(stage, repository_root)
        _scan_non_model_stage(stage, model_payloads)
        _validate_lock_handle(lock_handle)
        _validate_destination_identity(destination, expected_destination)

        stage_is_disposable = False
        if replacing:
            _atomic_swap_directories(stage, destination)
            if (
                _directory_identity(destination) != stage_identity
                or backup is None
                or _directory_identity(backup) != expected_destination
            ):
                raise StageError
        else:
            os.replace(stage, destination)
            if _directory_identity(destination) != stage_identity:
                raise StageError
    finally:
        if stage_is_disposable and os.path.lexists(stage):
            try:
                owned_stage = _directory_identity(stage) == stage_identity
            except StageError:
                owned_stage = False
            if owned_stage:
                shutil.rmtree(stage, ignore_errors=True)
    return destination, backup


def stage_local_debug_runtime(
    repository_root: Path,
    destination: Path,
    backup_root: Path,
    *,
    probe_runner: ProbeRunner | None = None,
) -> tuple[Path, Path | None]:
    repository_root, destination, backup_root = _canonical_paths(
        repository_root,
        destination,
        backup_root,
    )
    runner = _run_stage_probe if probe_runner is None else probe_runner
    with _stage_lock(destination) as lock_handle:
        expected_destination = _destination_identity(destination)
        return _stage_local_debug_runtime_locked(
            repository_root,
            destination,
            backup_root,
            runner,
            lock_handle,
            expected_destination,
        )


def parser() -> argparse.ArgumentParser:
    result = ContentFreeArgumentParser(add_help=True)
    result.add_argument("--repository-root", required=True, type=Path)
    result.add_argument("--destination", required=True, type=Path)
    result.add_argument("--backup-root", required=True, type=Path)
    return result


def main(argv: list[str] | None = None) -> int:
    try:
        args = parser().parse_args(argv)
        destination, backup = stage_local_debug_runtime(
            args.repository_root,
            args.destination,
            args.backup_root,
        )
    except (OSError, UnicodeError, ValueError, StageError):
        print("local_debug_runtime_stage_failed", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "destination": str(destination),
                "backup": None if backup is None else str(backup),
            },
            ensure_ascii=True,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
