from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import random
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID

from copilot_service.knowledge.index_state import IndexState
from copilot_service.knowledge.indexer import KnowledgeIndexer, derive_index_version
from copilot_service.knowledge.markdown_loader import MarkdownLoader
from copilot_service.knowledge.normalization import NormalizedDocumentV1
from copilot_service.knowledge.root_identity import (
    KnowledgeRootIdentityV1,
    canonical_path_sha256,
)
from copilot_service.knowledge.rwlock import AsyncRWLock
from copilot_service.knowledge.sparse import SparseCorpus, SparseEncoder
from copilot_service.knowledge.watcher import KnowledgeWatcher
from copilot_service.providers.protocols import EmbeddedQuery
from copilot_service.vector.qdrant_local import QdrantLocalStore, VersionedVectorStore


BenchmarkPath = Literal["watcher", "direct"]


@dataclass(frozen=True, slots=True)
class _EmbeddingProfile:
    provider: str = "indexer-benchmark"
    model_id: str = "deterministic-indexer-benchmark-v1"
    revision: str = "1" * 40
    dense_dimension: int = 8
    document_normalization_schema_id: str = NormalizedDocumentV1.schema_id
    chunk_schema_id: str = "b" * 64
    sparse_encoder: str = "bilingual-lexical-v1"
    sparse_schema_version: int = 1


class _DeterministicEmbedding:
    provider_id = "deterministic-indexer-benchmark-v1@" + "1" * 40
    model_id = "deterministic-indexer-benchmark-v1"
    revision = "1" * 40
    dimension = 8
    document_normalization_schema_id = NormalizedDocumentV1.schema_id
    chunk_schema_id = "b" * 64

    def count_document_tokens(self, text: str) -> int:
        return max(1, len(text.split()))

    async def embed_documents(
        self, texts: Sequence[str]
    ) -> tuple[tuple[float, ...], ...]:
        return tuple(self._vector(text) for text in texts)

    async def embed_query(self, text: str) -> EmbeddedQuery:
        return EmbeddedQuery(text, self._vector(text), self.provider_id, self.dimension)

    async def aclose(self) -> None:
        pass

    @classmethod
    def _vector(cls, text: str) -> tuple[float, ...]:
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        raw = tuple(1.0 + digest[index] / 255.0 for index in range(cls.dimension))
        norm = math.sqrt(sum(value * value for value in raw))
        return tuple(value / norm for value in raw)


@dataclass(frozen=True, slots=True)
class _Mutation:
    action: Literal["add", "edit", "delete"]
    path: Path
    generation: int


def _percentile(values: Sequence[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(value) for value in values)
    index = max(0, math.ceil(len(ordered) * fraction) - 1)
    return ordered[index]


def _seed_files(root: Path, count: int) -> list[Path]:
    paths = []
    for index in range(count):
        path = root / f"note-{index:05d}.md"
        path.write_text(
            f"# Note {index}\n\nInitial benchmark value {index}.\n", encoding="utf-8"
        )
        paths.append(path)
    return paths


def _mutations(
    root: Path, initial: Sequence[Path], count: int
) -> tuple[_Mutation, ...]:
    randomizer = random.Random(1729)
    existing = list(initial)
    next_add = len(initial)
    actions: tuple[Literal["add", "edit", "delete"], ...] = (
        "add",
        "edit",
        "delete",
    )
    result: list[_Mutation] = []
    for generation in range(count):
        action = actions[generation] if generation < len(actions) else randomizer.choice(actions)
        if action == "add":
            path = root / f"added-{next_add:05d}.md"
            next_add += 1
            existing.append(path)
        elif action == "edit" and existing:
            path = randomizer.choice(existing)
        elif action == "delete" and existing:
            path = randomizer.choice(existing)
            existing.remove(path)
        else:
            action = "add"
            path = root / f"added-{next_add:05d}.md"
            next_add += 1
            existing.append(path)
        result.append(_Mutation(action, path, generation))
    return tuple(result)


def _apply_mutation(mutation: _Mutation) -> str | None:
    if mutation.action == "delete":
        mutation.path.unlink(missing_ok=True)
        return None
    mutation.path.write_text(
        f"# Changed {mutation.generation}\n\nFresh revision {mutation.generation}.\n",
        encoding="utf-8",
    )
    return NormalizedDocumentV1.from_bytes(mutation.path.read_bytes()).revision


async def _wait_for_visibility(
    *,
    indexer: KnowledgeIndexer,
    state: IndexState,
    store: VersionedVectorStore,
    path: Path,
    expected_revision: str | None,
    timeout_seconds: float = 15.0,
) -> None:
    document = indexer.document_id(path)
    async with asyncio.timeout(timeout_seconds):
        while True:
            prepared = await indexer.embed_query(f"fresh visibility probe {time.monotonic_ns()}")
            if prepared.provider_id != indexer.embedding_queue.provider.provider_id:
                raise RuntimeError("fresh query used the wrong embedding provider")
            active = await state.active_revision(indexer.index_version, document)
            if expected_revision is None:
                if active is None or not active.chunk_ids:
                    return
            elif active is not None and active.revision == expected_revision:
                hits = await store.retrieve(indexer.index_version, active.chunk_ids)
                if len(hits) == len(active.chunk_ids) and all(
                    hit.payload.get("document_revision") == expected_revision for hit in hits
                ):
                    return
            await asyncio.sleep(0.01)


async def run_benchmark(
    *, files: int, changed_files: int, path: BenchmarkPath
) -> Mapping[str, object]:
    if files <= 0 or changed_files < 3:
        raise ValueError("benchmark requires positive files and at least three changes")
    with tempfile.TemporaryDirectory(prefix="copilot-indexer-bench-") as temporary:
        base = Path(temporary)
        root = base / "knowledge"
        root.mkdir()
        initial = _seed_files(root, files)
        identity = KnowledgeRootIdentityV1(
            schema_version=1,
            root_uuid=UUID("00000000-0000-4000-8000-000000000010"),
            volume_uuid="indexer-benchmark-volume",
            identity_kind="document_identifier",
            identity_proof_sha256=hashlib.sha256(b"indexer-benchmark-root").hexdigest(),
            canonical_path_sha256=canonical_path_sha256(root),
        )
        profile = _EmbeddingProfile()
        embedding = _DeterministicEmbedding()
        version = derive_index_version(
            root_uuid=identity.root_uuid,
            document_normalization_schema_id=profile.document_normalization_schema_id,
            chunk_schema_id=profile.chunk_schema_id,
            embedding_provider_id=embedding.provider_id,
            dimension=embedding.dimension,
            sparse_model_id=profile.sparse_encoder,
            sparse_schema_version=profile.sparse_schema_version,
        )
        state = IndexState(base / "index-state.sqlite3", root_uuid=identity.root_uuid)
        sparse = SparseEncoder(SparseCorpus(state.path, index_version=version))
        lock = AsyncRWLock()
        store = VersionedVectorStore(
            backend=QdrantLocalStore(base / "qdrant"),
            index_state=state,
            index_lock=lock,
        )
        indexer = KnowledgeIndexer(
            root=root,
            root_identity=identity,
            loader=MarkdownLoader(meeting_output_directory=root / "meetings"),
            embedding_provider=embedding,
            embedding_profile=profile,
            sparse_encoder=sparse,
            index_state=state,
            index_lock=lock,
            vector_store=store,
        )
        first_started = time.perf_counter_ns()
        first = await indexer.scan()
        first_index_ms = (time.perf_counter_ns() - first_started) / 1_000_000
        if not first.activated:
            raise RuntimeError("initial benchmark index did not activate")

        stop = asyncio.Event()
        watcher: KnowledgeWatcher | None = None
        watcher_task: asyncio.Task[None] | None = None
        if path == "watcher":
            watcher = KnowledgeWatcher(root)
            watcher_task = asyncio.create_task(watcher.run(indexer, stop_event=stop))
            await watcher.wait_ready()

        timings_ms: list[float] = []
        action_counts = {"add": 0, "edit": 0, "delete": 0}
        try:
            for mutation in _mutations(root, initial, changed_files):
                expected_revision = _apply_mutation(mutation)
                mutation_completed = time.perf_counter_ns()
                if path == "direct":
                    await indexer.apply_path(mutation.path)
                await _wait_for_visibility(
                    indexer=indexer,
                    state=state,
                    store=store,
                    path=mutation.path,
                    expected_revision=expected_revision,
                )
                timings_ms.append(
                    (time.perf_counter_ns() - mutation_completed) / 1_000_000
                )
                action_counts[mutation.action] += 1
        finally:
            stop.set()
            if watcher_task is not None:
                await watcher_task
            await indexer.aclose()
            await store.aclose()

        p95_ms = _percentile(timings_ms, 0.95)
        gate_eligible = path == "watcher"
        return {
            "schema_version": 1,
            "path": path,
            "files": files,
            "changed_files": changed_files,
            "changes": action_counts,
            "first_index_ms": first_index_ms,
            "incremental_visibility_ms": {
                "p50": _percentile(timings_ms, 0.50),
                "p95": p95_ms,
                "p99": _percentile(timings_ms, 0.99),
                "maximum": max(timings_ms, default=0.0),
            },
            "gate": {
                "eligible": gate_eligible,
                "threshold_p95_ms": 5_000.0,
                "passed": gate_eligible and p95_ms <= 5_000.0,
            },
        }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark incremental index visibility")
    parser.add_argument("--files", type=int, default=10_000)
    parser.add_argument("--changed-files", type=int, default=100)
    parser.add_argument("--path", choices=("watcher", "direct"), default="watcher")
    arguments = parser.parse_args(argv)
    result = asyncio.run(
        run_benchmark(
            files=arguments.files,
            changed_files=arguments.changed_files,
            path=arguments.path,
        )
    )
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    gate = result.get("gate")
    passed = isinstance(gate, Mapping) and bool(gate.get("passed"))
    return 0 if passed or arguments.path == "direct" else 1


if __name__ == "__main__":
    raise SystemExit(main())
