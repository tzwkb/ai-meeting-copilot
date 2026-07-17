from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from watchfiles import Change, awatch

from copilot_service.knowledge.indexer import IndexPathResult


WatcherAction = Literal["added", "modified", "deleted"]


class PathIndexer(Protocol):
    async def apply_path(self, path: Path) -> IndexPathResult: ...


@dataclass(frozen=True, slots=True)
class KnowledgePathEvent:
    path: Path
    action: WatcherAction
    observed_monotonic_ns: int


@dataclass(slots=True)
class _PendingChange:
    kinds: set[Change]
    last_seen_ns: int


class KnowledgeWatcher:
    def __init__(
        self,
        root: Path,
        *,
        debounce_ms: int = 300,
        poll_interval_ms: int = 50,
    ) -> None:
        if debounce_ms != 300:
            raise ValueError("knowledge watcher business debounce must be 300 ms")
        if poll_interval_ms <= 0 or poll_interval_ms > debounce_ms:
            raise ValueError("watcher poll interval must be positive and bounded by debounce")
        self.root = root.resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError("knowledge watcher root must be a directory")
        self.debounce_ms = debounce_ms
        self.poll_interval_ms = poll_interval_ms
        self._ready = asyncio.Event()
        self._running = False

    @property
    def ready(self) -> bool:
        return self._ready.is_set()

    async def wait_ready(self) -> None:
        await self._ready.wait()

    async def events(
        self, *, stop_event: asyncio.Event | None = None
    ) -> AsyncIterator[KnowledgePathEvent]:
        if self._running:
            raise RuntimeError("knowledge watcher already has an active consumer")
        self._running = True
        self._ready.clear()
        pending: dict[Path, _PendingChange] = {}
        initialized = False
        debounce_ns = self.debounce_ms * 1_000_000
        try:
            async for changes in awatch(
                self.root,
                watch_filter=None,
                debounce=self.poll_interval_ms,
                step=self.poll_interval_ms,
                stop_event=stop_event,
                rust_timeout=self.poll_interval_ms,
                yield_on_timeout=True,
                recursive=True,
            ):
                now = time.monotonic_ns()
                if not initialized:
                    initialized = True
                    self._ready.set()
                for kind, raw_path in changes:
                    path = Path(raw_path)
                    item = pending.get(path)
                    if item is None:
                        pending[path] = _PendingChange({kind}, now)
                    else:
                        item.kinds.add(kind)
                        item.last_seen_ns = now
                due = [
                    path
                    for path, item in pending.items()
                    if now - item.last_seen_ns >= debounce_ns
                ]
                for path in sorted(due, key=lambda value: value.as_posix()):
                    item = pending.pop(path)
                    yield KnowledgePathEvent(
                        path=path,
                        action=_action(path, item.kinds),
                        observed_monotonic_ns=now,
                    )
        finally:
            self._running = False
            self._ready.clear()

    async def run(
        self,
        indexer: PathIndexer,
        *,
        stop_event: asyncio.Event | None = None,
    ) -> None:
        async for event in self.events(stop_event=stop_event):
            await indexer.apply_path(event.path)


def _action(path: Path, kinds: set[Change]) -> WatcherAction:
    if not path.exists():
        return "deleted"
    if Change.added in kinds:
        return "added"
    return "modified"


__all__ = ["KnowledgePathEvent", "KnowledgeWatcher"]
