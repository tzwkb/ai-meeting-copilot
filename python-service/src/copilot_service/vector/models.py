from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol


_SHA256 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class SparseVector:
    indices: tuple[int, ...]
    values: tuple[float, ...]

    def __post_init__(self) -> None:
        if len(self.indices) != len(self.values):
            raise ValueError("sparse indices and values must have equal lengths")
        if tuple(sorted(set(self.indices))) != self.indices:
            raise ValueError("sparse indices must be unique and strictly increasing")
        if any(index < 0 or index > 0xFFFFFFFF for index in self.indices):
            raise ValueError("sparse indices must fit uint32")
        if any(not math.isfinite(value) or value <= 0 for value in self.values):
            raise ValueError("sparse values must be finite and positive")


@dataclass(frozen=True, slots=True)
class IndexSchema:
    index_version: str
    dimension: int
    embedding_model_id: str
    chunk_schema_id: str
    distance: str = "cosine"

    def __post_init__(self) -> None:
        if not self.index_version or not self.embedding_model_id or not self.chunk_schema_id:
            raise ValueError("index schema identifiers must be non-empty")
        if self.dimension <= 0:
            raise ValueError("dense dimension must be positive")
        if self.distance != "cosine":
            raise ValueError("MVP supports cosine distance only")


@dataclass(frozen=True, slots=True)
class RevisionCommit:
    document_id: str
    revision: str
    index_version: str
    chunk_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.document_id or not self.revision or not self.index_version:
            raise ValueError("revision commit identifiers must be non-empty")
        if len(set(self.chunk_ids)) != len(self.chunk_ids):
            raise ValueError("revision commit chunk IDs must be unique")


@dataclass(frozen=True, slots=True)
class VectorPoint:
    chunk_id: str
    root_uuid: str
    document_normalization_schema_id: str
    document_id: str
    document_revision: str
    chunk_schema_id: str
    relative_path: str
    title: str
    heading_path: tuple[str, ...]
    chunk_index: int
    source_start_char: int
    source_end_char: int
    content: str
    content_hash: str
    modified_at: str
    document_tags: tuple[str, ...]
    embedding_model_id: str
    index_version: str
    dense: tuple[float, ...]
    sparse: SparseVector

    def __post_init__(self) -> None:
        if not _SHA256.fullmatch(self.chunk_id):
            raise ValueError("chunk_id must be a lowercase SHA-256")
        if not _SHA256.fullmatch(self.content_hash):
            raise ValueError("content_hash must be a lowercase SHA-256")
        if self.chunk_index < 0 or self.source_start_char < 0:
            raise ValueError("chunk and source indices must be non-negative")
        if self.source_end_char < self.source_start_char:
            raise ValueError("source span must be half-open and ordered")
        if not self.dense or any(not math.isfinite(value) for value in self.dense):
            raise ValueError("dense vector must be non-empty and finite")
        if self.relative_path.startswith("/") or "\\" in self.relative_path:
            raise ValueError("relative_path must be canonical POSIX relative")

    def payload(self) -> dict[str, object]:
        return {
            "root_uuid": self.root_uuid,
            "document_normalization_schema_id": self.document_normalization_schema_id,
            "document_id": self.document_id,
            "document_revision": self.document_revision,
            "chunk_schema_id": self.chunk_schema_id,
            "chunk_id": self.chunk_id,
            "relative_path": self.relative_path,
            "title": self.title,
            "heading_path": list(self.heading_path),
            "chunk_index": self.chunk_index,
            "source_start_char": self.source_start_char,
            "source_end_char": self.source_end_char,
            "content": self.content,
            "content_hash": self.content_hash,
            "modified_at": self.modified_at,
            "document_tags": list(self.document_tags),
            "embedding_model_id": self.embedding_model_id,
            "index_version": self.index_version,
        }


@dataclass(frozen=True, slots=True)
class VectorHit:
    chunk_id: str
    score: float
    payload: Mapping[str, object]

    def __post_init__(self) -> None:
        if not math.isfinite(self.score):
            raise ValueError("vector hit score must be finite")


@dataclass(frozen=True, slots=True)
class SourceRef:
    source_id: str
    chunk_id: str
    document_id: str
    document_revision: str
    relative_path: str
    title: str
    heading_path: tuple[str, ...]
    source_start_char: int
    source_end_char: int
    content: str
    content_hash: str
    modified_at: str
    score: float

    def __post_init__(self) -> None:
        if self.source_id not in {"S1", "S2", "S3", "S4", "S5"}:
            raise ValueError("source_id must be allocated by the retriever")
        if not math.isfinite(self.score):
            raise ValueError("source score must be finite")


class VectorBackend(Protocol):
    async def ensure_version(self, schema: IndexSchema) -> None: ...

    async def upsert(self, index_version: str, points: Sequence[VectorPoint]) -> None: ...

    async def delete(self, index_version: str, chunk_ids: Sequence[str]) -> None: ...

    async def search_dense(
        self, index_version: str, vector: Sequence[float], limit: int
    ) -> Sequence[VectorHit]: ...

    async def search_sparse(
        self, index_version: str, vector: SparseVector, limit: int
    ) -> Sequence[VectorHit]: ...

    async def retrieve(
        self, index_version: str, chunk_ids: Sequence[str]
    ) -> Sequence[VectorHit]: ...

    async def list_ids(self, index_version: str) -> set[str]: ...

    async def healthcheck(self) -> bool: ...

    async def aclose(self) -> None: ...


class VectorStore(VectorBackend, Protocol):
    @property
    def reconciled(self) -> bool: ...

    async def create_version(self, schema: IndexSchema) -> str: ...

    async def activate(self, index_version: str) -> str | None: ...

    async def active_index_version(self) -> str | None: ...

    async def commit_document(
        self,
        index_version: str,
        document_revision: RevisionCommit,
        points: Sequence[VectorPoint],
        deleted_ids: Sequence[str] = (),
        *,
        term_counts: Mapping[int, int] | None = None,
        crash_after: str | None = None,
    ) -> str | None: ...

    async def reconcile(self) -> object: ...
