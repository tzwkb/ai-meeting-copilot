from __future__ import annotations

import argparse
import asyncio
import ctypes
import errno
import fcntl
import os
import shutil
from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, cast
from uuid import uuid4

from copilot_service.bench.json_safety import strict_json_dumps
from copilot_service.models.manifest import (
    ArchiveFetcher,
    HTTPSArchiveFetcher,
    ManifestError,
    load_release_manifest,
    safely_extract_verified_zip,
    validate_release_manifest,
    verify_installed_model_set,
)
from copilot_service.models.paths import (
    ModelPathError,
    require_application_support_model_root,
)


ProgressSink = Callable[[dict[str, Any]], None]


class ModelInstallError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def required_license_ids(manifest: dict[str, Any]) -> frozenset[str]:
    validated = validate_release_manifest(manifest, expected_type="model_data")
    return frozenset(artifact["license"]["id"] for artifact in validated["artifacts"])


def validate_license_acceptance(
    manifest: dict[str, Any],
    accepted_license_ids: Sequence[str],
) -> frozenset[str]:
    required = required_license_ids(manifest)
    accepted = frozenset(accepted_license_ids)
    if any(not isinstance(identifier, str) or not identifier for identifier in accepted):
        raise ModelInstallError("model_license_acceptance_invalid")
    if accepted != required:
        raise ModelInstallError("model_license_acceptance_incomplete")
    return accepted


def _emit(
    sink: ProgressSink | None,
    *,
    stage: str,
    completed: int,
    total: int,
) -> None:
    if sink is not None:
        sink(
            {
                "type": "progress",
                "stage": stage,
                "completed": completed,
                "total": total,
            }
        )


def _expected_files(artifact: dict[str, Any]) -> dict[str, tuple[int, str]]:
    return {
        file["path"]: (file["size"], file["sha256"])
        for file in artifact["files"]
    }


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(
        path,
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0),
    )
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _seal_tree(root: Path) -> None:
    directories: list[Path] = []
    for path in sorted(root.rglob("*"), reverse=True):
        if path.is_symlink():
            raise ModelInstallError("model_staging_unsafe")
        if path.is_file():
            path.chmod(0o600)
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        elif path.is_dir():
            path.chmod(0o700)
            directories.append(path)
    root.chmod(0o700)
    for directory in directories:
        _fsync_directory(directory)
    _fsync_directory(root)


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)


def _atomic_swap_directories(first: Path, second: Path) -> None:
    library = ctypes.CDLL(None, use_errno=True)
    renamex = getattr(library, "renamex_np", None)
    if renamex is not None:
        renamex.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        renamex.restype = ctypes.c_int
        result = renamex(os.fsencode(first), os.fsencode(second), 0x00000002)
    else:
        renameat2 = getattr(library, "renameat2", None)
        if renameat2 is None:
            raise OSError(errno.ENOTSUP, "atomic directory exchange unavailable")
        renameat2.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        renameat2.restype = ctypes.c_int
        result = renameat2(
            -100,
            os.fsencode(first),
            -100,
            os.fsencode(second),
            0x00000002,
        )
    if result != 0:
        code = ctypes.get_errno() or errno.EIO
        raise OSError(code, os.strerror(code))


async def install_model_set(
    *,
    manifest: dict[str, Any],
    destination: Path,
    accepted_license_ids: Sequence[str],
    fetcher: ArchiveFetcher | None = None,
    progress: ProgressSink | None = None,
    allowed_application_support_root: Path | None = None,
) -> Path:
    try:
        validated = validate_release_manifest(manifest, expected_type="model_data")
        validate_license_acceptance(validated, accepted_license_ids)
    except ManifestError as error:
        raise ModelInstallError(error.code) from error
    try:
        model_root = require_application_support_model_root(
            destination,
            allowed_root=allowed_application_support_root,
            create=True,
        )
    except ModelPathError as error:
        raise ModelInstallError(error.code) from error
    profile_hash = cast(str, validated["runtime_profile_sha256"])
    final_root = model_root / profile_hash
    total = len(validated["artifacts"])
    lock_path = model_root / f".{profile_hash}.install.lock"
    try:
        lock_descriptor = os.open(
            lock_path,
            os.O_RDWR
            | os.O_CREAT
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            os.fchmod(lock_descriptor, 0o600)
            fcntl.flock(lock_descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            os.close(lock_descriptor)
            raise ModelInstallError("model_install_in_progress") from error
        except OSError as error:
            os.close(lock_descriptor)
            raise ModelInstallError("model_install_io_error") from error
    except OSError as error:
        raise ModelInstallError("model_install_io_error") from error

    staging_root = model_root / f".{profile_hash}.staging-{uuid4().hex}"
    archive_root = staging_root / ".archives"
    downloader = fetcher or HTTPSArchiveFetcher()
    counter = 0
    counter_lock = asyncio.Lock()
    semaphore = asyncio.Semaphore(2)
    preserve_staging = False
    try:
        if os.path.lexists(final_root):
            try:
                verify_installed_model_set(validated, final_root)
            except (ManifestError, OSError):
                pass
            else:
                for stale_root in model_root.glob(f".{profile_hash}.staging-*"):
                    _remove_path(stale_root)
                _emit(progress, stage="ready", completed=total, total=total)
                return final_root
        else:
            for stale_root in model_root.glob(f".{profile_hash}.staging-*"):
                _remove_path(stale_root)

        staging_root.mkdir(mode=0o700)
        archive_root.mkdir(mode=0o700)
        _emit(progress, stage="starting", completed=0, total=total)

        async def materialize(artifact: dict[str, Any]) -> None:
            nonlocal counter
            logical_id = artifact["logical_artifact_id"]
            archive = archive_root / f"{logical_id}.zip"
            distribution = artifact["distribution_zip"]
            async with semaphore:
                await downloader.fetch(
                    url=distribution["url"],
                    destination=archive,
                    expected_size=distribution["size"],
                    expected_sha256=distribution["sha256"],
                )
                artifact_root = staging_root.joinpath(
                    *PurePosixPath(artifact["destination"]).parts
                )
                await asyncio.to_thread(
                    safely_extract_verified_zip,
                    archive,
                    artifact_root,
                    expected_files=_expected_files(artifact),
                )
            async with counter_lock:
                counter += 1
                _emit(progress, stage="verified", completed=counter, total=total)

        await asyncio.gather(*(materialize(item) for item in validated["artifacts"]))
        shutil.rmtree(archive_root)
        verify_installed_model_set(validated, staging_root)
        _seal_tree(staging_root)
        replacing = os.path.lexists(final_root)
        activated = False
        try:
            if replacing:
                _atomic_swap_directories(staging_root, final_root)
            else:
                os.rename(staging_root, final_root)
            activated = True
            _fsync_directory(model_root)
            verify_installed_model_set(validated, final_root)
        except (ManifestError, OSError) as activation_error:
            if activated:
                try:
                    if replacing:
                        _atomic_swap_directories(staging_root, final_root)
                    elif os.path.lexists(final_root):
                        os.rename(final_root, staging_root)
                    _fsync_directory(model_root)
                except OSError as rollback_error:
                    preserve_staging = replacing and os.path.lexists(staging_root)
                    raise ModelInstallError("model_install_rollback_failed") from rollback_error
            raise activation_error
        if replacing:
            _remove_path(staging_root)
            for stale_root in model_root.glob(f".{profile_hash}.staging-*"):
                _remove_path(stale_root)
            _fsync_directory(model_root)
        _emit(progress, stage="ready", completed=total, total=total)
        return final_root
    except ModelInstallError:
        raise
    except ManifestError as error:
        raise ModelInstallError(error.code) from error
    except OSError as error:
        code = "model_install_no_space" if error.errno == errno.ENOSPC else "model_install_io_error"
        raise ModelInstallError(code) from error
    finally:
        if not preserve_staging:
            try:
                _remove_path(staging_root)
            except OSError:
                pass
        try:
            fcntl.flock(lock_descriptor, fcntl.LOCK_UN)
        finally:
            os.close(lock_descriptor)
        try:
            _fsync_directory(model_root)
        except OSError:
            pass


async def install_from_manifest(
    *,
    manifest_path: Path,
    destination: Path,
    accepted_license_ids: Sequence[str],
    json_progress: bool,
) -> Path:
    try:
        manifest = load_release_manifest(manifest_path, expected_type="model_data")
    except ManifestError as error:
        raise ModelInstallError(error.code) from error

    sink: ProgressSink | None = None
    if json_progress:
        def emit_json_progress(value: dict[str, Any]) -> None:
            print(strict_json_dumps(value), flush=True)

        sink = emit_json_progress
    return await install_model_set(
        manifest=manifest,
        destination=destination,
        accepted_license_ids=accepted_license_ids,
        progress=sink,
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="copilot-service models")
    subparsers = parser.add_subparsers(dest="command", required=True)
    verify = subparsers.add_parser("verify-manifest")
    verify.add_argument("--manifest", type=Path, required=True)
    verify_installed = subparsers.add_parser("verify-installed")
    verify_installed.add_argument("--manifest", type=Path, required=True)
    verify_installed.add_argument("--destination", type=Path, required=True)
    install = subparsers.add_parser("install")
    install.add_argument("--manifest", type=Path, required=True)
    install.add_argument("--destination", type=Path, required=True)
    install.add_argument("--accept-license", action="append", default=[])
    install.add_argument("--json-progress", action="store_true")
    return parser


def models_main(argv: Sequence[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        if arguments.command in {"verify-manifest", "verify-installed"}:
            manifest = load_release_manifest(arguments.manifest, expected_type="model_data")
            if arguments.command == "verify-installed":
                root = arguments.destination / manifest["runtime_profile_sha256"]
                verify_installed_model_set(manifest, root)
        else:
            asyncio.run(
                install_from_manifest(
                    manifest_path=arguments.manifest,
                    destination=arguments.destination,
                    accepted_license_ids=arguments.accept_license,
                    json_progress=arguments.json_progress,
                )
            )
    except ModelInstallError as error:
        print(
            strict_json_dumps({"type": "error", "error_code": error.code}),
            flush=True,
        )
        return 2
    except ManifestError as error:
        print(
            strict_json_dumps({"type": "error", "error_code": error.code}),
            flush=True,
        )
        return 2
    return 0


__all__ = [
    "ModelInstallError",
    "install_from_manifest",
    "install_model_set",
    "models_main",
    "required_license_ids",
    "validate_license_acceptance",
]
