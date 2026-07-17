import hashlib
import json
import os
import re
import stat
import zipfile
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from copilot_service.bench.artifacts import validate_selected_artifact

_NATIVE_EXTENSION = re.compile(
    r"(?:\.dylib|\.so(?:\.\d+)*|\.dll|\.pyd|\.exe)$", re.IGNORECASE
)
_NATIVE_MAGICS = {
    b"\x7fELF",
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
    b"\xca\xfe\xba\xbf",
    b"\xbf\xba\xfe\xca",
}
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_MAX_ARCHIVE_MEMBERS = 20_000
_MAX_ARCHIVE_MEMBER_BYTES = 4 * 1024**3
_MAX_ARCHIVE_TOTAL_BYTES = 16 * 1024**3
_MAX_ARCHIVE_COMPRESSION_RATIO = 100
_MAX_ARCHIVE_PATH_DEPTH = 16
_MAX_ROOT_MEMBERS = 20_000
_MAX_ROOT_TOTAL_BYTES = 16 * 1024**3
_MAX_ROOT_PATH_DEPTH = 16


@dataclass(frozen=True, slots=True)
class TrustedArtifactInput:
    archive_path: Path | None
    extracted_root: Path


@dataclass(frozen=True, slots=True)
class _FileIdentity:
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int


@dataclass(frozen=True, slots=True)
class _RootEntry:
    identity: _FileIdentity
    is_directory: bool


@dataclass(frozen=True, slots=True)
class _ObservedFile:
    descriptor: int
    identity: _FileIdentity
    sha256: str
    magic: bytes


@dataclass(frozen=True, slots=True)
class _ObservedDirectory:
    descriptor: int
    identity: _FileIdentity


def _safe_member_path(value: object) -> str:
    if not isinstance(value, str) or not value or "\\" in value or value.startswith("/"):
        raise ValueError("archive member path is unsafe")
    path = PurePosixPath(value)
    if any(part in {"", ".", ".."} for part in path.parts) or str(path) != value:
        raise ValueError("archive member path is unsafe")
    return value


def _open_regular(path: Path) -> int:
    descriptor = os.open(path, os.O_RDONLY | _NOFOLLOW | _CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("trusted archive must be a regular non-symlink file")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _open_root(path: Path) -> int:
    descriptor = os.open(path, os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _CLOEXEC)
    try:
        if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise ValueError("trusted extracted root must be a non-symlink directory")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _sha256_fd(descriptor: int) -> str:
    digest = hashlib.sha256()
    offset = 0
    while True:
        block = os.pread(descriptor, 1024 * 1024, offset)
        if not block:
            return digest.hexdigest()
        digest.update(block)
        offset += len(block)


def _stat_identity(value: os.stat_result) -> _FileIdentity:
    return _FileIdentity(
        device=value.st_dev,
        inode=value.st_ino,
        size=value.st_size,
        mtime_ns=value.st_mtime_ns,
        ctime_ns=value.st_ctime_ns,
    )


def _enumerate_root(directory_descriptor: int) -> dict[str, _RootEntry]:
    observed: dict[str, _RootEntry] = {}
    member_count = 0
    total_bytes = 0

    def walk(current_descriptor: int, prefix: str) -> None:
        nonlocal member_count, total_bytes
        for name in sorted(os.listdir(current_descriptor)):
            if not name or "/" in name or "\\" in name or name in {".", ".."}:
                raise ValueError("extracted member path is unsafe")
            relative = f"{prefix}/{name}" if prefix else name
            _safe_member_path(relative)
            if len(PurePosixPath(relative).parts) > _MAX_ROOT_PATH_DEPTH:
                raise ValueError("extracted root path depth exceeds resource limit")
            member_count += 1
            if member_count > _MAX_ROOT_MEMBERS:
                raise ValueError("extracted root member count exceeds resource limit")
            metadata = os.stat(name, dir_fd=current_descriptor, follow_symlinks=False)
            if stat.S_ISLNK(metadata.st_mode):
                raise ValueError("extracted member cannot be a symlink")
            if stat.S_ISDIR(metadata.st_mode):
                identity = _stat_identity(metadata)
                observed[relative] = _RootEntry(
                    identity=identity, is_directory=True
                )
                child = os.open(
                    name,
                    os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _CLOEXEC,
                    dir_fd=current_descriptor,
                )
                try:
                    child_metadata = os.fstat(child)
                    if (
                        not stat.S_ISDIR(child_metadata.st_mode)
                        or _stat_identity(child_metadata) != identity
                    ):
                        raise ValueError(
                            "extracted directory changed during verification"
                        )
                    walk(child, relative)
                finally:
                    os.close(child)
            elif stat.S_ISREG(metadata.st_mode):
                if relative in observed:
                    raise ValueError("duplicate extracted member")
                total_bytes += metadata.st_size
                if total_bytes > _MAX_ROOT_TOTAL_BYTES:
                    raise ValueError("extracted root bytes exceed resource limit")
                observed[relative] = _RootEntry(
                    identity=_stat_identity(metadata), is_directory=False
                )
            else:
                raise ValueError("extracted member must be a regular file")

    walk(directory_descriptor, "")
    return observed


def _open_relative(
    root_descriptor: int, relative: str, *, directory: bool = False
) -> int:
    parts = PurePosixPath(_safe_member_path(relative)).parts
    current = os.dup(root_descriptor)
    try:
        for part in parts[:-1]:
            child = os.open(
                part,
                os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _CLOEXEC,
                dir_fd=current,
            )
            os.close(current)
            current = child
        result = os.open(
            parts[-1],
            os.O_RDONLY | _NOFOLLOW | _CLOEXEC | (_DIRECTORY if directory else 0),
            dir_fd=current,
        )
    finally:
        os.close(current)
    return result


def _digest_and_magic_fd(descriptor: int) -> tuple[str, bytes]:
    digest = hashlib.sha256()
    magic = b""
    offset = 0
    while True:
        block = os.pread(descriptor, 1024 * 1024, offset)
        if not block:
            return digest.hexdigest(), magic
        if len(magic) < 4:
            magic = (magic + block)[:4]
        digest.update(block)
        offset += len(block)


def _observe_extracted(
    root_descriptor: int,
) -> tuple[
    dict[str, _ObservedFile],
    dict[str, _ObservedDirectory],
    dict[str, _RootEntry],
    _FileIdentity,
]:
    root_identity = _stat_identity(os.fstat(root_descriptor))
    before = _enumerate_root(root_descriptor)
    observed_files: dict[str, _ObservedFile] = {}
    observed_directories: dict[str, _ObservedDirectory] = {}
    try:
        for path, entry in before.items():
            descriptor = _open_relative(
                root_descriptor, path, directory=entry.is_directory
            )
            try:
                first = os.fstat(descriptor)
                expected_type = (
                    stat.S_ISDIR(first.st_mode)
                    if entry.is_directory
                    else stat.S_ISREG(first.st_mode)
                )
                if not expected_type or _stat_identity(first) != entry.identity:
                    raise ValueError("extracted member changed during verification")
                if entry.is_directory:
                    observed_directories[path] = _ObservedDirectory(
                        descriptor=descriptor, identity=entry.identity
                    )
                    continue
                digest, magic = _digest_and_magic_fd(descriptor)
                final = os.fstat(descriptor)
                if _stat_identity(final) != entry.identity:
                    raise ValueError("extracted member changed during verification")
                observed_files[path] = _ObservedFile(
                    descriptor=descriptor,
                    identity=entry.identity,
                    sha256=digest,
                    magic=magic,
                )
            except BaseException:
                os.close(descriptor)
                raise
        return observed_files, observed_directories, before, root_identity
    except BaseException:
        _close_observed(observed_files, observed_directories)
        raise


def _verify_extracted_stable(
    root_descriptor: int,
    observed_files: Mapping[str, _ObservedFile],
    observed_directories: Mapping[str, _ObservedDirectory],
    initial_members: Mapping[str, _RootEntry],
    root_identity: _FileIdentity,
) -> None:
    for item in observed_files.values():
        if _stat_identity(os.fstat(item.descriptor)) != item.identity:
            raise ValueError("extracted member changed during verification")
        digest, magic = _digest_and_magic_fd(item.descriptor)
        if digest != item.sha256 or magic != item.magic:
            raise ValueError("extracted member content changed during verification")
    for directory in observed_directories.values():
        metadata = os.fstat(directory.descriptor)
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or _stat_identity(metadata) != directory.identity
        ):
            raise ValueError("extracted directory changed during verification")
    if _enumerate_root(root_descriptor) != initial_members:
        raise ValueError("extracted member set changed during verification")
    if _stat_identity(os.fstat(root_descriptor)) != root_identity:
        raise ValueError("extracted root changed during verification")


def _close_observed(
    *groups: Mapping[str, _ObservedFile | _ObservedDirectory],
) -> None:
    for observed in groups:
        for item in observed.values():
            os.close(item.descriptor)


def _validated_archive_entries(
    infos: list[zipfile.ZipInfo],
) -> list[tuple[zipfile.ZipInfo, str]]:
    if len(infos) > _MAX_ARCHIVE_MEMBERS:
        raise ValueError("archive member count exceeds resource limit")
    entries: list[tuple[zipfile.ZipInfo, str]] = []
    names: set[str] = set()
    total_bytes = 0
    for info in infos:
        raw_name = info.filename.rstrip("/") if info.is_dir() else info.filename
        path = _safe_member_path(raw_name)
        if path in names:
            raise ValueError("duplicate archive member")
        names.add(path)
        if len(PurePosixPath(path).parts) > _MAX_ARCHIVE_PATH_DEPTH:
            raise ValueError("archive path depth exceeds resource limit")
        mode = info.external_attr >> 16
        if stat.S_ISLNK(mode):
            raise ValueError("archive member cannot be a symlink")
        if not info.is_dir():
            if info.file_size > _MAX_ARCHIVE_MEMBER_BYTES:
                raise ValueError("archive member size exceeds resource limit")
            total_bytes += info.file_size
            if total_bytes > _MAX_ARCHIVE_TOTAL_BYTES:
                raise ValueError("archive expanded bytes exceed resource limit")
            if info.file_size and (
                info.compress_size <= 0
                or info.file_size / info.compress_size
                > _MAX_ARCHIVE_COMPRESSION_RATIO
            ):
                raise ValueError("archive compression ratio exceeds resource limit")
        entries.append((info, path))
    return entries


def _archive_members(
    archive_descriptor: int,
) -> dict[str, tuple[int, str, bytes]]:
    members: dict[str, tuple[int, str, bytes]] = {}
    with os.fdopen(os.dup(archive_descriptor), "rb") as archive_file:
        with zipfile.ZipFile(archive_file) as archive:
            entries = _validated_archive_entries(archive.infolist())
            expanded_bytes = 0
            for info, path in entries:
                if info.is_dir():
                    continue
                digest = hashlib.sha256()
                size = 0
                magic = b""
                with archive.open(info, "r") as source:
                    while True:
                        block = source.read(1024 * 1024)
                        if not block:
                            break
                        if len(magic) < 4:
                            magic = (magic + block)[:4]
                        size += len(block)
                        expanded_bytes += len(block)
                        if (
                            size > _MAX_ARCHIVE_MEMBER_BYTES
                            or expanded_bytes > _MAX_ARCHIVE_TOTAL_BYTES
                        ):
                            raise ValueError("archive expanded bytes exceed resource limit")
                        digest.update(block)
                if size != info.file_size:
                    raise ValueError("archive member size changed during verification")
                members[path] = (size, digest.hexdigest(), magic)
    return members


def _is_native(path: str, magic: bytes) -> bool:
    return (
        _NATIVE_EXTENSION.search(path) is not None
        or magic in _NATIVE_MAGICS
        or magic[:2] == b"MZ"
    )


def bind_trusted_inventory(
    selected: dict[str, Any], inputs: Mapping[str, TrustedArtifactInput]
) -> dict[str, Any]:
    untrusted = deepcopy(selected)
    untrusted.pop("trusted_inventory_sha256", None)
    validate_selected_artifact(untrusted)
    artifacts = untrusted["artifacts"]
    expected_ids = {
        entry.get("logical_artifact_id", entry.get("logical_component_id"))
        for entry in artifacts
    }
    if any(not isinstance(item, str) for item in expected_ids) or set(inputs) != expected_ids:
        raise ValueError("trusted artifact input IDs do not exactly match selected artifacts")
    selected_members = {
        (member["artifact_id"], member["path"]): member
        for member in untrusted["selected_members"]
    }
    inventory: list[dict[str, Any]] = []
    for entry in artifacts:
        role = entry["provenance_type"]
        artifact_id = entry.get("logical_artifact_id", entry.get("logical_component_id"))
        if not isinstance(artifact_id, str):
            raise ValueError("selected artifact ID is invalid")
        trusted_input = inputs[artifact_id]
        root_descriptor = _open_root(trusted_input.extracted_root)
        extracted: dict[str, _ObservedFile] = {}
        extracted_directories: dict[str, _ObservedDirectory] = {}
        try:
            (
                extracted,
                extracted_directories,
                initial_members,
                root_identity,
            ) = _observe_extracted(root_descriptor)
            if role in {"model_data", "runtime_code"}:
                if trusted_input.archive_path is None:
                    raise ValueError("downloadable artifact requires a trusted archive")
                archive_descriptor = _open_regular(trusted_input.archive_path)
                try:
                    archive_stat = os.fstat(archive_descriptor)
                    archived = _archive_members(archive_descriptor)
                    archive_hash = _sha256_fd(archive_descriptor)
                    distribution = entry["distribution_zip"]
                    if (
                        archive_stat.st_size != distribution["size"]
                        or archive_hash != distribution["sha256"]
                    ):
                        raise ValueError("trusted archive size or hash mismatch")
                    if set(archived) != set(extracted):
                        raise ValueError("archive and extracted member sets mismatch")
                    declared = {member["path"]: member for member in entry["files"]}
                    if set(archived) != set(declared):
                        raise ValueError("archive contains an undeclared member")
                    for path in sorted(archived):
                        archive_size, archive_member_hash, archive_magic = archived[path]
                        extracted_member = extracted[path]
                        declaration = declared[path]
                        if role == "model_data" and (
                            _is_native(path, archive_magic)
                            or _is_native(path, extracted_member.magic)
                        ):
                            raise ValueError("model_data archive contains native code")
                        if (
                            archive_size != declaration["size"]
                            or extracted_member.identity.size != declaration["size"]
                            or archive_member_hash != declaration["sha256"]
                            or extracted_member.sha256 != declaration["sha256"]
                        ):
                            raise ValueError(
                                "trusted member content, size, or hash mismatch"
                            )
                        member = selected_members.get((artifact_id, path))
                        expected_member = {
                            **declaration,
                            "provenance_type": role,
                            "artifact_id": artifact_id,
                            "distribution_zip_sha256": archive_hash,
                        }
                        if member != expected_member:
                            raise ValueError(
                                "trusted selected member role or identity mismatch"
                            )
                        inventory.append(expected_member)
                    if (
                        _stat_identity(os.fstat(archive_descriptor))
                        != _stat_identity(archive_stat)
                        or _sha256_fd(archive_descriptor) != archive_hash
                    ):
                        raise ValueError("trusted archive changed during verification")
                finally:
                    os.close(archive_descriptor)
            else:
                if trusted_input.archive_path is not None:
                    raise ValueError("bundled source must not provide an archive")
                declared = {member["path"]: member for member in entry["source_paths"]}
                if set(extracted) != set(declared):
                    raise ValueError("bundled source member sets mismatch")
                for path in sorted(extracted):
                    declaration = declared[path]
                    actual = extracted[path]
                    if actual.sha256 != declaration["sha256"]:
                        raise ValueError("bundled source hash mismatch")
                    member = selected_members.get((artifact_id, path))
                    expected_member = {
                        **declaration,
                        "provenance_type": role,
                        "artifact_id": artifact_id,
                    }
                    if member != expected_member:
                        raise ValueError(
                            "trusted selected member role or identity mismatch"
                        )
                    inventory.append(
                        {**expected_member, "size": actual.identity.size}
                    )
            _verify_extracted_stable(
                root_descriptor,
                extracted,
                extracted_directories,
                initial_members,
                root_identity,
            )
        finally:
            _close_observed(extracted, extracted_directories)
            os.close(root_descriptor)
    canonical = json.dumps(
        inventory,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    bound = deepcopy(untrusted)
    bound["trusted_inventory_sha256"] = hashlib.sha256(canonical).hexdigest()
    return bound
