from __future__ import annotations

import os
import tempfile
from collections.abc import Callable
from enum import Enum
from pathlib import Path


class AtomicStage(str, Enum):
    BEFORE_WRITE = "before_write"
    AFTER_WRITE = "after_write"
    AFTER_FILE_FSYNC = "after_file_fsync"
    BEFORE_REPLACE = "before_replace"
    AFTER_REPLACE = "after_replace"


StageHook = Callable[[AtomicStage], None]


def atomic_replace(
    path: Path,
    data: str | bytes,
    *,
    stage_hook: StageHook | None = None,
) -> None:
    target = Path(path)
    parent = target.parent
    payload = data.encode("utf-8") if isinstance(data, str) else data
    hook = stage_hook or (lambda _stage: None)
    temporary_path: Path | None = None
    descriptor = -1

    hook(AtomicStage.BEFORE_WRITE)
    try:
        descriptor, raw_temporary_path = tempfile.mkstemp(
            dir=parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
        )
        temporary_path = Path(raw_temporary_path)
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb", closefd=True) as stream:
            descriptor = -1
            stream.write(payload)
            hook(AtomicStage.AFTER_WRITE)
            stream.flush()
            os.fsync(stream.fileno())
        hook(AtomicStage.AFTER_FILE_FSYNC)
        hook(AtomicStage.BEFORE_REPLACE)
        os.replace(temporary_path, target)
        temporary_path = None
        hook(AtomicStage.AFTER_REPLACE)
        directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        directory_fd = os.open(parent, directory_flags)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if temporary_path is not None:
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass
