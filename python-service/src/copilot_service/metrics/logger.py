from __future__ import annotations

import json
import os
import queue
import threading
from pathlib import Path
from typing import Final

from copilot_service.metrics.schema import MetricRecord


_STOP: Final = object()


class MetricsLogger:
    def __init__(
        self,
        path: Path,
        *,
        max_bytes: int = 10 * 1024 * 1024,
        retained_files: int = 3,
        queue_capacity: int = 1024,
    ) -> None:
        if max_bytes <= 0:
            raise ValueError("metrics rotation size must be positive")
        if retained_files <= 0:
            raise ValueError("metrics retained file count must be positive")
        if queue_capacity <= 0:
            raise ValueError("metrics queue capacity must be positive")
        self._path = Path(path)
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._max_bytes = max_bytes
        self._retained_files = retained_files
        self._queue: queue.Queue[MetricRecord | object] = queue.Queue(queue_capacity)
        self._state_lock = threading.Lock()
        self._dropped_count = 0
        self._closed = False
        self._last_error_code: str | None = None
        self._thread = threading.Thread(
            target=self._run,
            name="content-free-metrics-writer",
            daemon=True,
        )
        self._thread.start()

    @property
    def dropped_count(self) -> int:
        with self._state_lock:
            return self._dropped_count

    @property
    def last_error_code(self) -> str | None:
        with self._state_lock:
            return self._last_error_code

    def record_nowait(self, record: MetricRecord) -> bool:
        if not isinstance(record, MetricRecord):
            raise TypeError("MetricsLogger accepts only MetricRecord")
        with self._state_lock:
            if self._closed:
                return False
            try:
                self._queue.put_nowait(record)
            except queue.Full:
                self._dropped_count += 1
                return False
        return True

    def close(self, timeout_seconds: float = 5.0) -> None:
        if timeout_seconds <= 0:
            raise ValueError("metrics close timeout must be positive")
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
        self._queue.join()
        self._queue.put(_STOP)
        self._thread.join(timeout_seconds)
        if self._thread.is_alive():
            with self._state_lock:
                self._last_error_code = "metrics_close_timeout"

    def _run(self) -> None:
        while True:
            record = self._queue.get()
            try:
                if record is _STOP:
                    return
                if not isinstance(record, MetricRecord):
                    continue
                try:
                    self._write(record)
                except OSError:
                    with self._state_lock:
                        self._last_error_code = "metrics_write_failed"
            finally:
                self._queue.task_done()

    def _write(self, record: MetricRecord) -> None:
        encoded = (
            json.dumps(
                record.model_dump(mode="json", exclude_none=True),
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
            + "\n"
        ).encode("utf-8")
        current_size = self._path.stat().st_size if self._path.exists() else 0
        if current_size and current_size + len(encoded) > self._max_bytes:
            self._rotate()
        descriptor = os.open(
            self._path,
            os.O_APPEND | os.O_CREAT | os.O_WRONLY,
            0o600,
        )
        try:
            os.fchmod(descriptor, 0o600)
            view = memoryview(encoded)
            while view:
                written = os.write(descriptor, view)
                view = view[written:]
        finally:
            os.close(descriptor)

    def _rotate(self) -> None:
        if self._retained_files == 1:
            try:
                self._path.unlink()
            except FileNotFoundError:
                pass
            return
        oldest = self._rotated_path(self._retained_files - 1)
        try:
            oldest.unlink()
        except FileNotFoundError:
            pass
        for index in range(self._retained_files - 2, 0, -1):
            source = self._rotated_path(index)
            if source.exists():
                os.replace(source, self._rotated_path(index + 1))
        if self._path.exists():
            os.replace(self._path, self._rotated_path(1))

    def _rotated_path(self, index: int) -> Path:
        return self._path.with_name(f"{self._path.name}.{index}")
