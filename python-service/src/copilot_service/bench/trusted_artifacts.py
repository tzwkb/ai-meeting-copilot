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


@dataclass(frozen=True, slots=True)
class TrustedArtifactInput:
    archive_path: Path | None
    extracted_root: Path


@dataclass(frozen=True, slots=True)
class _ObservedFile:
    inode: int
    size: int
    mtime_ns: int
    sha256: str
    magic: bytes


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


def _stat_identity(value: os.stat_result) -> tuple[int, int, int]:
    return value.st_ino, value.st_size, value.st_mtime_ns


def _enumerate_root(directory_descriptor: int) -> dict[str, tuple[int, int, int]]:
    observed: dict[str, tuple[int, int, int]] = {}

    def walk(current_descriptor: int, prefix: str) -> None:
        for name in sorted(os.listdir(current_descriptor)):
            if not name or "/" in name or "\\" in name or name in {".", ".."}:
                raise ValueError("extracted member path is unsafe")
            relative = f"{prefix}/{name}" if prefix else name
            _safe_member_path(relative)
            metadata = os.stat(name, dir_fd=current_descriptor, follow_symlinks=False)
            if stat.S_ISLNK(metadata.st_mode):
                raise ValueError("extracted member cannot be a symlink")
            if stat.S_ISDIR(metadata.st_mode):
                child = os.open(
                    name,
                    os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _CLOEXEC,
                    dir_fd=current_descriptor,
                )
                try:
                    walk(child, relative)
                finally:
                    os.close(child)
            elif stat.S_ISREG(metadata.st_mode):
                if relative in observed:
                    raise ValueError("duplicate extracted member")
                observed[relative] = _stat_identity(metadata)
            else:
                raise ValueError("extracted member must be a regular file")

    walk(directory_descriptor, "")
    return observed


def _open_relative(root_descriptor: int, relative: str) -> int:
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
            parts[-1], os.O_RDONLY | _NOFOLLOW | _CLOEXEC, dir_fd=current
        )
    finally:
        os.close(current)
    return result


def _observe_extracted(root_descriptor: int) -> dict[str, _ObservedFile]:
    before = _enumerate_root(root_descriptor)
    observed: dict[str, _ObservedFile] = {}
    for path, identity in before.items():
        descriptor = _open_relative(root_descriptor, path)
        try:
            first = os.fstat(descriptor)
            if not stat.S_ISREG(first.st_mode) or _stat_identity(first) != identity:
                raise ValueError("extracted member changed during verification")
            digest = hashlib.sha256()
            magic = b""
            while True:
                block = os.read(descriptor, 1024 * 1024)
                if not block:
                    break
                if len(magic) < 4:
                    magic = (magic + block)[:4]
                digest.update(block)
            final = os.fstat(descriptor)
            if _stat_identity(final) != identity:
                raise ValueError("extracted member changed during verification")
            observed[path] = _ObservedFile(
                inode=identity[0],
                size=identity[1],
                mtime_ns=identity[2],
                sha256=digest.hexdigest(),
                magic=magic,
            )
        finally:
            os.close(descriptor)
    if _enumerate_root(root_descriptor) != before:
        raise ValueError("extracted member set changed during verification")
    return observed


def _archive_members(
    archive_descriptor: int,
) -> dict[str, tuple[int, str, bytes]]:
    members: dict[str, tuple[int, str, bytes]] = {}
    with os.fdopen(os.dup(archive_descriptor), "rb") as archive_file:
        with zipfile.ZipFile(archive_file) as archive:
            names: set[str] = set()
            for info in archive.infolist():
                raw_name = info.filename.rstrip("/") if info.is_dir() else info.filename
                path = _safe_member_path(raw_name)
                if path in names:
                    raise ValueError("duplicate archive member")
                names.add(path)
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise ValueError("archive member cannot be a symlink")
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
        try:
            extracted = _observe_extracted(root_descriptor)
        finally:
            os.close(root_descriptor)
        if role in {"model_data", "runtime_code"}:
            if trusted_input.archive_path is None:
                raise ValueError("downloadable artifact requires a trusted archive")
            archive_descriptor = _open_regular(trusted_input.archive_path)
            try:
                archive_stat = os.fstat(archive_descriptor)
                archive_hash = _sha256_fd(archive_descriptor)
                distribution = entry["distribution_zip"]
                if (
                    archive_stat.st_size != distribution["size"]
                    or archive_hash != distribution["sha256"]
                ):
                    raise ValueError("trusted archive size or hash mismatch")
                archived = _archive_members(archive_descriptor)
                if (
                    _stat_identity(os.fstat(archive_descriptor))
                    != _stat_identity(archive_stat)
                    or _sha256_fd(archive_descriptor) != archive_hash
                ):
                    raise ValueError("trusted archive changed during verification")
            finally:
                os.close(archive_descriptor)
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
                    or extracted_member.size != declaration["size"]
                    or archive_member_hash != declaration["sha256"]
                    or extracted_member.sha256 != declaration["sha256"]
                ):
                    raise ValueError("trusted member content, size, or hash mismatch")
                member = selected_members.get((artifact_id, path))
                expected_member = {
                    **declaration,
                    "provenance_type": role,
                    "artifact_id": artifact_id,
                    "distribution_zip_sha256": archive_hash,
                }
                if member != expected_member:
                    raise ValueError("trusted selected member role or identity mismatch")
                inventory.append(expected_member)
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
                    raise ValueError("trusted selected member role or identity mismatch")
                inventory.append({**expected_member, "size": actual.size})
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
