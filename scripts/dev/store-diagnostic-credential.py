#!/usr/bin/env python3
from __future__ import annotations

import errno
import os
from pathlib import Path
import stat
import sys
from typing import BinaryIO
import uuid


MAX_SECRET_BYTES = 16 * 1024
DEFAULT_PATH = (
    Path.home()
    / "Library/Application Support/AI-Meeting-Copilot/Credentials/deepseek.key"
)


class CredentialProvisionError(ValueError):
    pass


def _harden_created_directory(path: Path) -> None:
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
        )
        try:
            os.fchmod(descriptor, 0o700)
            metadata = os.fstat(descriptor)
            if not (
                stat.S_ISDIR(metadata.st_mode)
                and metadata.st_uid == os.geteuid()
                and stat.S_IMODE(metadata.st_mode) == 0o700
            ):
                raise CredentialProvisionError("credential_target_unsafe")
        finally:
            try:
                _close(descriptor)
            except OSError as error:
                raise CredentialProvisionError("credential_target_unsafe") from error
    except CredentialProvisionError:
        raise
    except OSError as error:
        raise CredentialProvisionError("credential_target_unsafe") from error


def _create_or_validate_directory(path: Path) -> None:
    try:
        metadata = os.lstat(path)
    except FileNotFoundError:
        previous_umask = os.umask(0)
        try:
            os.mkdir(path, 0o700)
        except OSError as error:
            raise CredentialProvisionError("credential_target_unsafe") from error
        finally:
            os.umask(previous_umask)
    except OSError as error:
        raise CredentialProvisionError("credential_target_unsafe") from error
    else:
        if not (
            stat.S_ISDIR(metadata.st_mode)
            and metadata.st_uid == os.geteuid()
            and stat.S_IMODE(metadata.st_mode) == 0o700
        ):
            raise CredentialProvisionError("credential_target_unsafe")
        return
    _harden_created_directory(path)


def _prepare_parent(target: Path) -> None:
    credentials = target.parent
    container = credentials.parent
    components: tuple[Path, ...]
    if credentials.name == "Credentials" and container.name == "AI-Meeting-Copilot":
        components = (container, credentials)
    else:
        components = (credentials,)
    for component in components:
        _create_or_validate_directory(component)


def _validate_existing_target(target: Path) -> None:
    try:
        metadata = os.lstat(target)
    except FileNotFoundError:
        return
    except OSError as error:
        raise CredentialProvisionError("credential_target_unsafe") from error
    if not (
        stat.S_ISREG(metadata.st_mode)
        and metadata.st_uid == os.geteuid()
        and stat.S_IMODE(metadata.st_mode) == 0o600
        and metadata.st_nlink == 1
    ):
        raise CredentialProvisionError("credential_target_unsafe")


def _write_all(descriptor: int, value: bytes) -> None:
    offset = 0
    while offset < len(value):
        try:
            written = os.write(descriptor, value[offset:])
        except InterruptedError:
            continue
        if written <= 0:
            raise OSError(errno.EIO, "write failed")
        offset += written


def _fsync(descriptor: int) -> None:
    while True:
        try:
            os.fsync(descriptor)
            return
        except InterruptedError:
            continue


def _close(descriptor: int) -> None:
    while True:
        try:
            os.close(descriptor)
            return
        except InterruptedError:
            continue


def atomic_private_write(target: Path, value: bytes) -> None:
    _prepare_parent(target)
    _validate_existing_target(target)
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    descriptor: int | None = None
    committed = False
    try:
        descriptor = os.open(
            temporary,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | os.O_NOFOLLOW
            | os.O_CLOEXEC,
            0o600,
        )
        os.fchmod(descriptor, 0o600)
        _write_all(descriptor, value)
        _fsync(descriptor)
        _close(descriptor)
        descriptor = None
        os.replace(temporary, target)
        committed = True
    except OSError as error:
        raise CredentialProvisionError("credential_target_unsafe") from error
    finally:
        if descriptor is not None:
            try:
                _close(descriptor)
            except OSError:
                pass
        if not committed:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def store_credential(stdin: BinaryIO, *, target: Path = DEFAULT_PATH) -> None:
    raw = stdin.readline(MAX_SECRET_BYTES + 3)
    extra = stdin.read(1)
    if extra or len(raw) > MAX_SECRET_BYTES + 2:
        raise CredentialProvisionError("credential_input_invalid")
    if raw.endswith(b"\r\n"):
        raw = raw[:-2]
    elif raw.endswith(b"\n"):
        raw = raw[:-1]
    if (
        not raw
        or len(raw) > MAX_SECRET_BYTES
        or b"\n" in raw
        or b"\r" in raw
        or b"\x00" in raw
    ):
        raise CredentialProvisionError("credential_input_invalid")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise CredentialProvisionError("credential_input_invalid") from error
    if text.strip() != text:
        raise CredentialProvisionError("credential_input_invalid")
    atomic_private_write(target, raw)


def main() -> int:
    try:
        store_credential(sys.stdin.buffer, target=DEFAULT_PATH)
    except (CredentialProvisionError, OSError, UnicodeError):
        print("credential_store_failed", file=sys.stderr)
        return 2
    print("credential_saved")
    print(DEFAULT_PATH)
    return 0


if __name__ == "__main__":
    sys.exit(main())
