from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from copilot_service.runtime import RuntimeManager


class _Depth:
    def __init__(self, depth: object, **historical_or_capacity: object) -> None:
        self.depth = depth
        for name, value in historical_or_capacity.items():
            setattr(self, name, value)


class _Speech:
    def __init__(self, current_queue_depth: object, **historical: object) -> None:
        self.current_queue_depth = current_queue_depth
        for name, value in historical.items():
            setattr(self, name, value)


class _Memory:
    def __init__(self, current_embedding_queue_depth: object, **capacity: object) -> None:
        self.current_embedding_queue_depth = current_embedding_queue_depth
        for name, value in capacity.items():
            setattr(self, name, value)


def _manager(
    *,
    speech: object,
    embedding_provider: object,
    index_embedding_queue: object,
    quality_embedding_provider: object | None = None,
    memory: object | None,
) -> RuntimeManager:
    manager = RuntimeManager.__new__(RuntimeManager)
    manager._components = cast(
        Any,
        SimpleNamespace(
            speech=speech,
            embedding_provider=embedding_provider,
            quality_embedding_provider=quality_embedding_provider,
            indexer=SimpleNamespace(embedding_queue=index_embedding_queue),
        ),
    )
    manager._session = (
        None if memory is None else cast(Any, SimpleNamespace(memory=memory))
    )
    return manager


def test_runtime_resource_queue_depth_sums_each_live_queue_once() -> None:
    shared_embedding_queue = _Depth(3)
    manager = _manager(
        speech=_Speech(2),
        embedding_provider=shared_embedding_queue,
        index_embedding_queue=shared_embedding_queue,
        memory=_Memory(4),
    )

    assert manager.current_resource_queue_depth() == 9


def test_runtime_resource_queue_depth_uses_current_depth_not_capacity_or_peak() -> None:
    shared_embedding_queue = _Depth(0, max_pending=98, capacity=97)
    manager = _manager(
        speech=_Speech(0, max_queue_depth=99),
        embedding_provider=shared_embedding_queue,
        index_embedding_queue=shared_embedding_queue,
        memory=_Memory(0, embedding_queue_capacity=96),
    )

    assert manager.current_resource_queue_depth() == 0


def test_runtime_resource_queue_depth_includes_reserved_quality_queue() -> None:
    realtime_queue = _Depth(2)
    quality_queue = _Depth(3)
    manager = _manager(
        speech=_Speech(1),
        embedding_provider=realtime_queue,
        index_embedding_queue=realtime_queue,
        quality_embedding_provider=quality_queue,
        memory=_Memory(4),
    )

    assert manager.current_resource_queue_depth() == 10


@pytest.mark.parametrize(
    ("speech", "provider", "index_queue", "memory"),
    [
        (object(), _Depth(0), _Depth(0), _Memory(0)),
        (_Speech(None), _Depth(0), _Depth(0), _Memory(0)),
        (_Speech(True), _Depth(0), _Depth(0), _Memory(0)),
        (_Speech(0), object(), _Depth(0), _Memory(0)),
        (_Speech(0), _Depth(-1), _Depth(0), _Memory(0)),
        (_Speech(0), _Depth(0), object(), _Memory(0)),
        (_Speech(0), _Depth(0), _Depth(0), object()),
    ],
)
def test_runtime_resource_queue_depth_fails_closed_for_missing_or_invalid_depths(
    speech: object,
    provider: object,
    index_queue: object,
    memory: object,
) -> None:
    manager = _manager(
        speech=speech,
        embedding_provider=provider,
        index_embedding_queue=index_queue,
        memory=memory,
    )

    with pytest.raises(RuntimeError, match="resource queue probe"):
        manager.current_resource_queue_depth()


def test_runtime_resource_queue_depth_has_no_session_memory_after_meeting() -> None:
    shared_embedding_queue = _Depth(1)
    manager = _manager(
        speech=_Speech(2),
        embedding_provider=shared_embedding_queue,
        index_embedding_queue=shared_embedding_queue,
        memory=None,
    )

    assert manager.current_resource_queue_depth() == 3
