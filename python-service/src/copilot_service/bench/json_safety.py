import errno
import json
import math
import os
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any


class AtomicWriteError(OSError):
    def __init__(self, message: str, *, restored: bool) -> None:
        super().__init__(message)
        self.restored = restored


def ensure_finite_json(value: object, label: str = "JSON") -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{label} contains a non-finite number")
    if isinstance(value, dict):
        for child in value.values():
            ensure_finite_json(child, label)
    elif isinstance(value, (list, tuple)):
        for child in value:
            ensure_finite_json(child, label)


def strict_json_loads(value: str) -> Any:
    def reject_constant(constant: str) -> None:
        raise ValueError(f"JSON contains non-finite constant: {constant}")

    return json.loads(value, parse_constant=reject_constant)


def strict_json_dumps(value: object, *, indent: int | None = None) -> str:
    ensure_finite_json(value)
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        indent=indent,
        separators=None if indent is not None else (",", ":"),
        allow_nan=False,
    )


def _read_existing_regular(path: Path) -> bytes | None:
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0),
        )
    except FileNotFoundError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(errno.EINVAL, "atomic JSON target must be a regular file")
        chunks: list[bytes] = []
        while True:
            block = os.read(descriptor, 1024 * 1024)
            if not block:
                return b"".join(chunks)
            chunks.append(block)
    finally:
        os.close(descriptor)


def _write_fsynced_temporary(path: Path, value: bytes) -> Path:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(value)
            output.flush()
            os.fsync(output.fileno())
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return temporary


def _restore_previous_file(
    path: Path,
    previous: bytes | None,
    fsync_directory: Callable[[Path], None],
) -> bool:
    restore_temporary: Path | None = None
    try:
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            restore_temporary = _write_fsynced_temporary(path, previous)
            os.replace(restore_temporary, path)
            restore_temporary = None
        fsync_directory(path.parent)
    except OSError:
        return False
    finally:
        if restore_temporary is not None:
            restore_temporary.unlink(missing_ok=True)
    return True


def atomic_write_json(
    path: Path,
    value: object,
    *,
    label: str,
    fsync_directory: Callable[[Path], None],
) -> None:
    ensure_finite_json(value, label)
    path.parent.mkdir(parents=True, exist_ok=True)
    previous = _read_existing_regular(path)
    serialized = (strict_json_dumps(value, indent=2) + "\n").encode("utf-8")
    temporary: Path | None = _write_fsynced_temporary(path, serialized)
    try:
        assert temporary is not None
        os.replace(temporary, path)
        temporary = None
        try:
            fsync_directory(path.parent)
        except OSError as error:
            restored = _restore_previous_file(path, previous, fsync_directory)
            raise AtomicWriteError(
                "atomic JSON parent fsync failed after replace",
                restored=restored,
            ) from error
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
