from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from threading import Lock
from typing import Any, TypeVar, cast
from uuid import NAMESPACE_URL, uuid5

from copilot_service.vector.models import (
    IndexSchema,
    RevisionCommit,
    SparseVector,
    VectorBackend,
    VectorHit,
    VectorPoint,
)


_INDEX_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}")
_CRASH_LABELS = {
    "before_stage",
    "after_stage",
    "after_upsert",
    "after_activation",
    "during_old_delete",
}
_Result = TypeVar("_Result")


def _optional_index_version(value: object) -> str | None:
    if value is None or isinstance(value, str):
        return value
    raise TypeError("index state returned an invalid index version")


def collection_name(index_version: str) -> str:
    if not _INDEX_VERSION.fullmatch(index_version):
        raise ValueError("index_version is not a safe collection identifier")
    return f"meeting_copilot_{index_version}"


def point_id(chunk_id: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"ai-meeting-copilot:{chunk_id}"))


class VersionedVectorStore:
    def __init__(
        self, *, backend: VectorBackend, index_state: Any, index_lock: Any
    ) -> None:
        self.backend = backend
        self.index_state = index_state
        self.index_lock = index_lock
        self._staging_mutex = asyncio.Lock()
        self._reconciled = asyncio.Event()

    async def commit_document(
        self,
        index_version: str,
        document_revision: RevisionCommit,
        points: Sequence[VectorPoint],
        deleted_ids: Sequence[str] = (),
        *,
        term_counts: Mapping[int, int] | None = None,
        crash_after: str | None = None,
    ) -> str | None:
        if crash_after is not None and crash_after not in _CRASH_LABELS:
            raise ValueError("unknown crash injection label")
        if document_revision.index_version != index_version:
            raise ValueError("revision commit index_version mismatch")
        point_ids = tuple(point.chunk_id for point in points)
        if point_ids != document_revision.chunk_ids:
            raise ValueError("revision commit must list every point in order")
        if any(
            point.document_id != document_revision.document_id
            or point.document_revision != document_revision.revision
            or point.index_version != index_version
            for point in points
        ):
            raise ValueError("vector points do not belong to the staged revision")
        if crash_after == "before_stage":
            raise RuntimeError("injected crash before stage")
        async with self._staging_mutex:
            await self.index_state.stage_revision(document_revision, dict(term_counts or {}))
            if crash_after == "after_stage":
                raise RuntimeError("injected crash after stage")
            async with self.index_lock.write():
                await self.backend.upsert(index_version, points)
                if crash_after == "after_upsert":
                    raise RuntimeError("injected crash after upsert")
                stored = await self.backend.retrieve(index_version, point_ids)
                if {hit.chunk_id for hit in stored} != set(point_ids):
                    raise RuntimeError("inactive vector verification failed")
                previous = _optional_index_version(
                    await self.index_state.activate_revision(
                        document_revision.document_id, document_revision
                    )
                )
                if crash_after == "after_activation":
                    raise RuntimeError("injected crash after activation")
        if crash_after == "during_old_delete":
            raise RuntimeError("injected crash during old delete")
        if deleted_ids:
            try:
                await self.backend.delete(index_version, deleted_ids)
            except Exception:
                pass
        return previous

    async def reconcile(self) -> object:
        self._reconciled.clear()
        async with self._staging_mutex:
            async with self.index_lock.write():
                result = await self.index_state.reconcile(self.backend)
        if bool(getattr(result, "complete", False)):
            self._reconciled.set()
        return result

    @property
    def reconciled(self) -> bool:
        return self._reconciled.is_set()

    async def create_version(self, schema: IndexSchema) -> str:
        await self.backend.ensure_version(schema)
        await self.index_state.ensure_index_version(schema.index_version)
        return schema.index_version

    async def activate(self, index_version: str) -> str | None:
        async with self._staging_mutex:
            async with self.index_lock.write():
                return _optional_index_version(
                    await self.index_state.activate_index_version(index_version)
                )

    async def active_index_version(self) -> str | None:
        async with self.index_lock.read():
            return _optional_index_version(
                await self.index_state.active_index_version()
            )

    async def ensure_version(self, schema: IndexSchema) -> None:
        await self.backend.ensure_version(schema)
        await self.index_state.ensure_index_version(schema.index_version)

    async def upsert(self, index_version: str, points: Sequence[VectorPoint]) -> None:
        await self.backend.upsert(index_version, points)

    async def delete(self, index_version: str, chunk_ids: Sequence[str]) -> None:
        await self.backend.delete(index_version, chunk_ids)

    async def search_dense(
        self, index_version: str, vector: Sequence[float], limit: int
    ) -> Sequence[VectorHit]:
        return await self.backend.search_dense(index_version, vector, limit)

    async def search_sparse(
        self, index_version: str, vector: SparseVector, limit: int
    ) -> Sequence[VectorHit]:
        return await self.backend.search_sparse(index_version, vector, limit)

    async def retrieve(
        self, index_version: str, chunk_ids: Sequence[str]
    ) -> Sequence[VectorHit]:
        return await self.backend.retrieve(index_version, chunk_ids)

    async def list_ids(self, index_version: str) -> set[str]:
        return await self.backend.list_ids(index_version)

    async def healthcheck(self) -> bool:
        return bool(await self.backend.healthcheck())

    async def aclose(self) -> None:
        await self.backend.aclose()


class QdrantLocalStore:
    def __init__(self, path: Path, *, client: Any | None = None) -> None:
        self._path = path
        self._client = client
        self._owns_client = client is None
        self._closed = False
        self._operation_lock = Lock()

    async def _run_client_operation(
        self, operation: Callable[..., _Result], *args: object
    ) -> _Result:
        return await asyncio.to_thread(self._run_client_operation_sync, operation, *args)

    def _run_client_operation_sync(
        self, operation: Callable[..., _Result], *args: object
    ) -> _Result:
        with self._operation_lock:
            return operation(*args)

    def _get_client(self) -> Any:
        if self._closed:
            raise RuntimeError("vector store is closed")
        if self._client is None:
            from qdrant_client import QdrantClient

            self._path.mkdir(parents=True, exist_ok=True)
            self._client = QdrantClient(path=str(self._path))
        return self._client

    async def ensure_version(self, schema: IndexSchema) -> None:
        await self._run_client_operation(self._ensure_version_sync, schema)

    def _ensure_version_sync(self, schema: IndexSchema) -> None:
        from qdrant_client import models

        client = self._get_client()
        name = collection_name(schema.index_version)
        if client.collection_exists(name):
            information = client.get_collection(name)
            configured = information.config.params.vectors
            dense = configured.get("dense") if isinstance(configured, dict) else None
            if dense is None or int(dense.size) != schema.dimension:
                raise ValueError("existing Qdrant collection dimension mismatch")
            return
        client.create_collection(
            collection_name=name,
            vectors_config={
                "dense": models.VectorParams(
                    size=schema.dimension,
                    distance=models.Distance.COSINE,
                    on_disk=True,
                )
            },
            sparse_vectors_config={"sparse": models.SparseVectorParams()},
            on_disk_payload=True,
        )
        client.create_payload_index(
            collection_name=name,
            field_name="document_id",
            field_schema=models.PayloadSchemaType.KEYWORD,
        )
        client.create_payload_index(
            collection_name=name,
            field_name="document_revision",
            field_schema=models.PayloadSchemaType.KEYWORD,
        )
        client.create_payload_index(
            collection_name=name,
            field_name="index_version",
            field_schema=models.PayloadSchemaType.KEYWORD,
        )

    async def upsert(self, index_version: str, points: Sequence[VectorPoint]) -> None:
        if not points:
            return
        await self._run_client_operation(self._upsert_sync, index_version, tuple(points))

    def _upsert_sync(self, index_version: str, points: Sequence[VectorPoint]) -> None:
        from qdrant_client import models

        for point in points:
            if point.index_version != index_version:
                raise ValueError("point index_version mismatch")
        records = []
        for point in points:
            vectors: dict[str, list[float] | models.SparseVector] = {
                "dense": list(point.dense)
            }
            if point.sparse.indices:
                vectors["sparse"] = models.SparseVector(
                    indices=list(point.sparse.indices), values=list(point.sparse.values)
                )
            records.append(
                models.PointStruct(
                    id=point_id(point.chunk_id),
                    vector=cast(models.VectorStruct, vectors),
                    payload=point.payload(),
                )
            )
        self._get_client().upsert(
            collection_name=collection_name(index_version), points=records, wait=True
        )

    async def delete(self, index_version: str, chunk_ids: Sequence[str]) -> None:
        if not chunk_ids:
            return
        await self._run_client_operation(self._delete_sync, index_version, tuple(chunk_ids))

    def _delete_sync(self, index_version: str, chunk_ids: Sequence[str]) -> None:
        from qdrant_client import models

        self._get_client().delete(
            collection_name=collection_name(index_version),
            points_selector=models.PointIdsList(points=[point_id(value) for value in chunk_ids]),
            wait=True,
        )

    async def search_dense(
        self, index_version: str, vector: Sequence[float], limit: int
    ) -> Sequence[VectorHit]:
        return await self._run_client_operation(
            self._search_sync, index_version, tuple(float(value) for value in vector), None, limit
        )

    async def search_sparse(
        self, index_version: str, vector: SparseVector, limit: int
    ) -> Sequence[VectorHit]:
        return await self._run_client_operation(
            self._search_sync, index_version, None, vector, limit
        )

    def _search_sync(
        self,
        index_version: str,
        dense: tuple[float, ...] | None,
        sparse: SparseVector | None,
        limit: int,
    ) -> list[VectorHit]:
        from qdrant_client import models

        if limit <= 0:
            raise ValueError("search limit must be positive")
        if dense is not None:
            query: object = list(dense)
            using = "dense"
        elif sparse is not None:
            query = models.SparseVector(
                indices=list(sparse.indices), values=list(sparse.values)
            )
            using = "sparse"
        else:
            raise ValueError("one query vector is required")
        response = self._get_client().query_points(
            collection_name=collection_name(index_version),
            query=query,
            using=using,
            limit=limit,
            with_payload=True,
            with_vectors=False,
        )
        return [_hit(point) for point in response.points]

    async def retrieve(
        self, index_version: str, chunk_ids: Sequence[str]
    ) -> Sequence[VectorHit]:
        if not chunk_ids:
            return []
        return await self._run_client_operation(
            self._retrieve_sync, index_version, tuple(chunk_ids)
        )

    def _retrieve_sync(self, index_version: str, chunk_ids: Sequence[str]) -> list[VectorHit]:
        points = self._get_client().retrieve(
            collection_name=collection_name(index_version),
            ids=[point_id(value) for value in chunk_ids],
            with_payload=True,
            with_vectors=False,
        )
        return [_hit(point, score=1.0) for point in points]

    async def list_ids(self, index_version: str) -> set[str]:
        return await self._run_client_operation(self._list_ids_sync, index_version)

    def _list_ids_sync(self, index_version: str) -> set[str]:
        result: set[str] = set()
        offset: object | None = None
        while True:
            points, offset = self._get_client().scroll(
                collection_name=collection_name(index_version),
                limit=256,
                offset=offset,
                with_payload=["chunk_id"],
                with_vectors=False,
            )
            for point in points:
                if point.payload and isinstance(point.payload.get("chunk_id"), str):
                    result.add(point.payload["chunk_id"])
            if offset is None:
                return result

    async def healthcheck(self) -> bool:
        try:
            await self._run_client_operation(self._healthcheck_sync)
        except Exception:
            return False
        return True

    def _healthcheck_sync(self) -> None:
        self._get_client().get_collections()

    async def aclose(self) -> None:
        await self._run_client_operation(self._close_sync)

    def _close_sync(self) -> None:
        if self._closed:
            return
        self._closed = True
        client, self._client = self._client, None
        if self._owns_client and client is not None:
            client.close()


def _hit(point: Any, *, score: float | None = None) -> VectorHit:
    payload = point.payload or {}
    chunk_id = payload.get("chunk_id")
    if not isinstance(chunk_id, str):
        raise ValueError("Qdrant point is missing typed chunk_id payload")
    point_score = score if score is not None else float(point.score)
    return VectorHit(chunk_id=chunk_id, score=point_score, payload=payload)
