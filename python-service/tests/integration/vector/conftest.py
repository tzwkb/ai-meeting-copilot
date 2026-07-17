from __future__ import annotations

import pytest_asyncio

from copilot_service.knowledge.index_state import IndexState
from copilot_service.knowledge.rwlock import AsyncRWLock
from copilot_service.vector.models import IndexSchema
from copilot_service.vector.qdrant_local import QdrantLocalStore, VersionedVectorStore


@pytest_asyncio.fixture
async def index_state(tmp_path):
    return IndexState(tmp_path / "index-state.sqlite3")


@pytest_asyncio.fixture
async def vector_store(tmp_path, index_state):
    backend = QdrantLocalStore(tmp_path / "qdrant")
    store = VersionedVectorStore(
        backend=backend,
        index_state=index_state,
        index_lock=AsyncRWLock(),
    )
    await store.create_version(IndexSchema("v1", 2, "test", "chunk-schema"))
    try:
        yield store
    finally:
        await store.aclose()
