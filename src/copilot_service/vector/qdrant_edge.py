from __future__ import annotations

import asyncio
import importlib
import json
import os
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol

from copilot_service.vector.models import IndexSchema, SparseVector, VectorHit, VectorPoint
from copilot_service.vector.qdrant_local import collection_name, point_id


class EdgeBinding(Protocol):
    def ensure_version(self, schema: IndexSchema) -> None: ...

    def upsert(self, index_version: str, points: Sequence[VectorPoint]) -> None: ...

    def delete(self, index_version: str, chunk_ids: Sequence[str]) -> None: ...

    def search_dense(
        self, index_version: str, vector: Sequence[float], limit: int
    ) -> Sequence[VectorHit]: ...

    def search_sparse(
        self, index_version: str, vector: SparseVector, limit: int
    ) -> Sequence[VectorHit]: ...

    def retrieve(self, index_version: str, chunk_ids: Sequence[str]) -> Sequence[VectorHit]: ...

    def list_ids(self, index_version: str) -> set[str]: ...

    def healthcheck(self) -> bool: ...

    def close(self) -> None: ...


class QdrantEdgeStore:
    def __init__(
        self,
        path: Path,
        *,
        binding: EdgeBinding | None = None,
        binding_factory: Callable[[Path], EdgeBinding] | None = None,
    ) -> None:
        self._path = path
        self._binding = binding
        self._binding_factory = binding_factory or _default_binding_factory
        self._closed = False

    def _get_binding(self) -> EdgeBinding:
        if self._closed:
            raise RuntimeError("vector store is closed")
        if self._binding is None:
            self._path.mkdir(parents=True, exist_ok=True)
            self._binding = self._binding_factory(self._path)
        return self._binding

    async def ensure_version(self, schema: IndexSchema) -> None:
        await asyncio.to_thread(self._get_binding().ensure_version, schema)

    async def upsert(self, index_version: str, points: Sequence[VectorPoint]) -> None:
        await asyncio.to_thread(self._get_binding().upsert, index_version, tuple(points))

    async def delete(self, index_version: str, chunk_ids: Sequence[str]) -> None:
        await asyncio.to_thread(self._get_binding().delete, index_version, tuple(chunk_ids))

    async def search_dense(
        self, index_version: str, vector: Sequence[float], limit: int
    ) -> Sequence[VectorHit]:
        return await asyncio.to_thread(
            self._get_binding().search_dense, index_version, tuple(vector), limit
        )

    async def search_sparse(
        self, index_version: str, vector: SparseVector, limit: int
    ) -> Sequence[VectorHit]:
        return await asyncio.to_thread(
            self._get_binding().search_sparse, index_version, vector, limit
        )

    async def retrieve(
        self, index_version: str, chunk_ids: Sequence[str]
    ) -> Sequence[VectorHit]:
        return await asyncio.to_thread(
            self._get_binding().retrieve, index_version, tuple(chunk_ids)
        )

    async def list_ids(self, index_version: str) -> set[str]:
        return await asyncio.to_thread(self._get_binding().list_ids, index_version)

    async def healthcheck(self) -> bool:
        try:
            return await asyncio.to_thread(self._get_binding().healthcheck)
        except Exception:
            return False

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        binding, self._binding = self._binding, None
        if binding is not None:
            await asyncio.to_thread(binding.close)


def _default_binding_factory(path: Path) -> EdgeBinding:
    try:
        module = importlib.import_module("qdrant_edge")
    except ImportError as error:
        raise RuntimeError("qdrant-edge-py binding is unavailable") from error
    required = {
        "Distance",
        "EdgeConfig",
        "EdgeShard",
        "EdgeSparseVectorParams",
        "EdgeVectorParams",
        "Point",
        "Query",
        "QueryRequest",
        "ScrollRequest",
        "SparseVector",
        "UpdateOperation",
    }
    if any(not hasattr(module, name) for name in required):
        raise RuntimeError("qdrant-edge-py binding is incompatible")
    return NativeEdgeBinding(path, module)


class NativeEdgeBinding:
    def __init__(self, root: Path, module: Any) -> None:
        self._root = root
        self._module = module
        self._shards: dict[str, Any] = {}
        self._schemas: dict[str, IndexSchema] = {}
        self._lock = threading.RLock()
        self._closed = False

    def ensure_version(self, schema: IndexSchema) -> None:
        with self._lock:
            self._require_open()
            existing = self._schemas.get(schema.index_version)
            if existing is not None:
                if existing != schema:
                    raise ValueError("existing Edge shard schema mismatch")
                return
            shard_path = self._shard_path(schema.index_version)
            metadata_path = self._metadata_path(schema.index_version)
            if shard_path.exists() and any(shard_path.iterdir()):
                stored = self._read_schema(metadata_path)
                if stored != schema:
                    raise ValueError("persisted Edge shard schema mismatch")
                shard = self._module.EdgeShard.load(str(shard_path))
            else:
                shard_path.mkdir(parents=True, exist_ok=True)
                config = self._module.EdgeConfig(
                    vectors={
                        "dense": self._module.EdgeVectorParams(
                            size=schema.dimension,
                            distance=self._module.Distance.Cosine,
                        )
                    },
                    sparse_vectors={
                        "sparse": self._module.EdgeSparseVectorParams()
                    },
                )
                shard = self._module.EdgeShard.create(str(shard_path), config)
                self._write_schema(metadata_path, schema)
            self._schemas[schema.index_version] = schema
            self._shards[schema.index_version] = shard

    def upsert(self, index_version: str, points: Sequence[VectorPoint]) -> None:
        shard = self._shard(index_version)
        native_points = []
        for point in points:
            if point.index_version != index_version:
                raise ValueError("point index_version mismatch")
            vectors: dict[str, object] = {"dense": list(point.dense)}
            if point.sparse.indices:
                vectors["sparse"] = self._module.SparseVector(
                    indices=list(point.sparse.indices),
                    values=list(point.sparse.values),
                )
            native_points.append(
                self._module.Point(
                    point_id(point.chunk_id),
                    vectors,
                    point.payload(),
                )
            )
        if native_points:
            shard.update(self._module.UpdateOperation.upsert_points(native_points))
            shard.flush()

    def delete(self, index_version: str, chunk_ids: Sequence[str]) -> None:
        if not chunk_ids:
            return
        shard = self._shard(index_version)
        shard.update(
            self._module.UpdateOperation.delete_points(
                [point_id(chunk_id) for chunk_id in chunk_ids]
            )
        )
        shard.flush()

    def search_dense(
        self, index_version: str, vector: Sequence[float], limit: int
    ) -> Sequence[VectorHit]:
        query = self._module.Query.Nearest(list(vector), using="dense")
        return self._query(index_version, query, limit)

    def search_sparse(
        self, index_version: str, vector: SparseVector, limit: int
    ) -> Sequence[VectorHit]:
        native = self._module.SparseVector(
            indices=list(vector.indices), values=list(vector.values)
        )
        query = self._module.Query.Nearest(native, using="sparse")
        return self._query(index_version, query, limit)

    def _query(self, index_version: str, query: object, limit: int) -> list[VectorHit]:
        if limit <= 0:
            raise ValueError("search limit must be positive")
        results = self._shard(index_version).query(
            self._module.QueryRequest(
                query=query,
                limit=limit,
                with_vector=False,
                with_payload=True,
            )
        )
        return [_edge_hit(point) for point in results]

    def retrieve(
        self, index_version: str, chunk_ids: Sequence[str]
    ) -> Sequence[VectorHit]:
        if not chunk_ids:
            return []
        records = self._shard(index_version).retrieve(
            point_ids=[point_id(chunk_id) for chunk_id in chunk_ids],
            with_vector=False,
            with_payload=True,
        )
        return [_edge_hit(point, score=1.0) for point in records]

    def list_ids(self, index_version: str) -> set[str]:
        shard = self._shard(index_version)
        result: set[str] = set()
        offset: object | None = None
        while True:
            points, offset = shard.scroll(
                self._module.ScrollRequest(
                    limit=256,
                    offset=offset,
                    with_vector=False,
                    with_payload=True,
                )
            )
            for point in points:
                payload = getattr(point, "payload", None) or {}
                chunk_id = payload.get("chunk_id")
                if isinstance(chunk_id, str):
                    result.add(chunk_id)
            if offset is None:
                return result

    def healthcheck(self) -> bool:
        with self._lock:
            if self._closed:
                return False
            shards = tuple(self._shards.values())
        for shard in shards:
            shard.info()
        return True

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            shards = tuple(self._shards.values())
            self._shards.clear()
            self._schemas.clear()
        for shard in shards:
            shard.close()

    def _shard(self, index_version: str) -> Any:
        with self._lock:
            self._require_open()
            try:
                return self._shards[index_version]
            except KeyError as error:
                raise ValueError("Edge index version has not been created") from error

    def _shard_path(self, index_version: str) -> Path:
        return self._root / collection_name(index_version)

    def _metadata_path(self, index_version: str) -> Path:
        return self._root / f"{collection_name(index_version)}.schema.json"

    def _read_schema(self, path: Path) -> IndexSchema:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise ValueError("Edge schema metadata is unavailable") from error
        if not isinstance(value, dict) or set(value) != {
            "index_version",
            "dimension",
            "embedding_model_id",
            "chunk_schema_id",
            "distance",
        }:
            raise ValueError("Edge schema metadata is invalid")
        try:
            return IndexSchema(**value)
        except (TypeError, ValueError) as error:
            raise ValueError("Edge schema metadata is invalid") from error

    def _write_schema(self, path: Path, schema: IndexSchema) -> None:
        value = {
            "index_version": schema.index_version,
            "dimension": schema.dimension,
            "embedding_model_id": schema.embedding_model_id,
            "chunk_schema_id": schema.chunk_schema_id,
            "distance": schema.distance,
        }
        temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                json.dump(value, output, sort_keys=True, separators=(",", ":"))
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("Edge binding is closed")


def _edge_hit(point: object, *, score: float | None = None) -> VectorHit:
    payload = getattr(point, "payload", None) or {}
    if not isinstance(payload, dict):
        raise ValueError("Edge point payload is invalid")
    chunk_id = payload.get("chunk_id")
    if not isinstance(chunk_id, str):
        raise ValueError("Edge point is missing typed chunk_id payload")
    point_score = score if score is not None else float(getattr(point, "score"))
    return VectorHit(chunk_id=chunk_id, score=point_score, payload=payload)
