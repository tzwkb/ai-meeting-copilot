from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from copilot_service.knowledge.indexer import IndexPathResult, IndexScanResult
from copilot_service.knowledge.watcher import KnowledgePathEvent
from copilot_service.runtime_factory import _KnowledgeRuntime


class ControlledIndexer:
    index_version = "knowledge-startup-test-v1"

    def __init__(self, results: tuple[IndexScanResult, ...]) -> None:
        self._results = results
        self.embedding_queue = object()
        self.scan_started = tuple(asyncio.Event() for _ in results)
        self.scan_release = tuple(asyncio.Event() for _ in results)
        self.applied: list[Path] = []
        self.applied_event = asyncio.Event()
        self.closed = False
        self.meeting_active = False
        self.scan_calls = 0

    def meeting_started(self) -> None:
        self.meeting_active = True

    def meeting_ended(self) -> None:
        self.meeting_active = False

    async def scan(self) -> IndexScanResult:
        call = self.scan_calls
        self.scan_calls += 1
        self.scan_started[call].set()
        await self.scan_release[call].wait()
        return self._results[call]

    async def apply_path(self, path: Path) -> IndexPathResult:
        self.applied.append(path)
        self.applied_event.set()
        return IndexPathResult(path.name, "indexed")

    async def aclose(self) -> None:
        self.closed = True


class ControlledWatcher:
    def __init__(self) -> None:
        self._ready = asyncio.Event()
        self._queue: asyncio.Queue[KnowledgePathEvent] = asyncio.Queue()
        self._delivered = asyncio.Condition()
        self.delivered = 0

    async def wait_ready(self) -> None:
        await self._ready.wait()

    async def events(
        self, *, stop_event: asyncio.Event | None = None
    ) -> AsyncIterator[KnowledgePathEvent]:
        self._ready.set()
        while stop_event is None or not stop_event.is_set():
            try:
                event = await asyncio.wait_for(self._queue.get(), timeout=0.01)
            except TimeoutError:
                continue
            yield event
            async with self._delivered:
                self.delivered += 1
                self._delivered.notify_all()

    async def emit(self, path: Path) -> None:
        await self._queue.put(
            KnowledgePathEvent(
                path=path,
                action="modified",
                observed_monotonic_ns=time.monotonic_ns(),
            )
        )

    async def wait_delivered(self, count: int) -> None:
        async with self._delivered:
            await self._delivered.wait_for(lambda: self.delivered >= count)


def scan_result(*, activated: bool, failed_files: int = 0) -> IndexScanResult:
    return IndexScanResult(
        index_version="knowledge-startup-test-v1",
        discovered_files=1,
        indexed_files=1 if failed_files == 0 else 0,
        deleted_files=0,
        skipped_files=0,
        failed_files=failed_files,
        activated=activated,
    )


def test_runtime_exposes_the_indexers_live_embedding_queue() -> None:
    indexer = ControlledIndexer((scan_result(activated=True),))
    runtime = _KnowledgeRuntime(indexer, ControlledWatcher())

    assert runtime.embedding_queue is indexer.embedding_queue


@pytest.mark.asyncio
async def test_startup_edit_is_reconciled_before_runtime_becomes_ready(
    tmp_path: Path,
) -> None:
    indexer = ControlledIndexer((scan_result(activated=True),))
    watcher = ControlledWatcher()
    runtime = _KnowledgeRuntime(indexer, watcher)
    lifecycle = asyncio.create_task(runtime.scan())

    await asyncio.wait_for(indexer.scan_started[0].wait(), timeout=1.0)
    changed = tmp_path / "changed-during-scan.md"
    await watcher.emit(changed)
    await asyncio.wait_for(watcher.wait_delivered(1), timeout=1.0)
    assert not runtime.ready

    indexer.scan_release[0].set()
    await asyncio.wait_for(indexer.applied_event.wait(), timeout=1.0)
    async with asyncio.timeout(1.0):
        while not runtime.ready:
            await asyncio.sleep(0)

    assert indexer.applied == [changed]

    await runtime.aclose()
    await asyncio.gather(lifecycle, return_exceptions=True)
    assert indexer.closed


@pytest.mark.asyncio
async def test_startup_buffer_overflow_uses_one_bounded_full_reconciliation(
    tmp_path: Path,
) -> None:
    indexer = ControlledIndexer(
        (
            scan_result(activated=True),
            scan_result(activated=True),
        )
    )
    watcher = ControlledWatcher()
    runtime = _KnowledgeRuntime(indexer, watcher, max_pending_paths=2)
    lifecycle = asyncio.create_task(runtime.scan())

    await asyncio.wait_for(indexer.scan_started[0].wait(), timeout=1.0)
    for index in range(3):
        await watcher.emit(tmp_path / f"changed-{index}.md")
    await asyncio.wait_for(watcher.wait_delivered(3), timeout=1.0)
    indexer.scan_release[0].set()

    await asyncio.wait_for(indexer.scan_started[1].wait(), timeout=1.0)
    indexer.scan_release[1].set()
    async with asyncio.timeout(1.0):
        while not runtime.ready:
            await asyncio.sleep(0)

    assert indexer.scan_calls == 2
    assert indexer.applied == []

    await runtime.aclose()
    await asyncio.gather(lifecycle, return_exceptions=True)


@pytest.mark.asyncio
async def test_failed_inactive_rebuild_never_enters_live_incremental_mode(
    tmp_path: Path,
) -> None:
    indexer = ControlledIndexer(
        (
            scan_result(activated=False, failed_files=1),
            scan_result(activated=False, failed_files=1),
        )
    )
    watcher = ControlledWatcher()
    runtime = _KnowledgeRuntime(indexer, watcher)
    lifecycle = asyncio.create_task(runtime.scan())

    await asyncio.wait_for(indexer.scan_started[0].wait(), timeout=1.0)
    await watcher.emit(tmp_path / "still-changing.md")
    await asyncio.wait_for(watcher.wait_delivered(1), timeout=1.0)
    indexer.scan_release[0].set()
    await asyncio.wait_for(indexer.scan_started[1].wait(), timeout=1.0)
    indexer.scan_release[1].set()

    with pytest.raises(RuntimeError, match="knowledge index did not activate"):
        await lifecycle
    assert not runtime.ready
    assert indexer.applied == []
    assert indexer.scan_calls == 2

    await runtime.aclose()
