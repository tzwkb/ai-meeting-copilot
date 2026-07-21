from __future__ import annotations

import asyncio
import hashlib
import json
import math
import platform
import resource
import sys
import tempfile
import time
import traceback
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import yaml

from copilot_service.bench.gates import choose_vector_store
from copilot_service.bench.json_safety import strict_json_loads
from copilot_service.bench.models import VectorStoreCandidate
from copilot_service.bench.report import create_report
from copilot_service.bench.runtime_artifact import (
    LicenseRecord,
    MachOAudit,
    RuntimeDistribution,
    build_vector_store_artifact,
)
from copilot_service.bench.stage_result import StageRunResult
from copilot_service.vector.models import IndexSchema, SparseVector, VectorPoint
from copilot_service.vector.qdrant_edge import QdrantEdgeStore
from copilot_service.vector.qdrant_local import QdrantLocalStore


CandidateKind = Literal["qdrant-client-local", "qdrant-edge-py"]
_REQUIRED_CONFIG = {
    "schema_version",
    "protocol_version",
    "query_count",
    "update_cycle_count",
    "worker_count",
    "hard_gates",
    "selection",
}
_EXPECTED_GATES = {
    "query_p95_max_ms": 80.0,
    "update_visibility_failures": 0,
    "query_errors": 0,
    "rss_max_mb": 4096.0,
}
_EXPECTED_SELECTION = {
    "order": ["qdrant-client-local", "qdrant-edge-py"],
    "forbidden": ["qdrant-server"],
}
_CONTEXT_FIELDS = {
    "schema_version",
    "index_schema_version",
    "index_version",
    "dimension",
    "embedding_model_id",
    "chunk_schema_id",
    "document_count",
    "payload_text_bytes",
    "source_revision",
    "project_license",
    "candidates",
}
_CANDIDATE_FIELDS = {
    "name",
    "adapter_source_paths",
    "runtime_distributions",
}
_DISTRIBUTION_FIELDS = {
    "distribution_name",
    "distribution_version",
    "logical_artifact_id",
    "source_revision",
    "export_recipe_sha256",
    "archive_path",
    "extracted_root",
    "license",
    "wheel_sha256",
    "macho_audits",
}
_AUDIT_FIELDS = {"path", "architecture", "minos", "sha256"}


@dataclass(frozen=True, slots=True)
class VectorBenchmarkConfig:
    query_count: int
    update_cycle_count: int
    worker_count: int


@dataclass(frozen=True, slots=True)
class SyntheticVectorWorkload:
    schema: IndexSchema
    document_count: int
    payload_text_bytes: int

    def __post_init__(self) -> None:
        if self.document_count <= 0 or self.payload_text_bytes < self.document_count:
            raise ValueError("vector workload size is invalid")


@dataclass(frozen=True, slots=True)
class PreparedCandidate:
    name: CandidateKind
    source_revision: str
    adapter_source_paths: tuple[str, ...]
    project_license: LicenseRecord
    runtime_distributions: tuple[RuntimeDistribution, ...]


@dataclass(frozen=True, slots=True)
class CandidateFailureDiagnostic:
    sample_id: str
    exception_type: str
    traceback: str


@dataclass(frozen=True, slots=True)
class CandidateMeasurement:
    name: CandidateKind
    timings_ms: tuple[float, ...]
    update_visibility_failures: int
    query_errors: int
    rss_mb: float
    failing_sample_ids: tuple[str, ...]
    evaluated_sample_ids: tuple[str, ...]
    update_cycles_completed: int = 0
    update_cycles_completed_during_queries: int = 0
    failure_diagnostics: tuple[CandidateFailureDiagnostic, ...] = ()

    @property
    def gate_value(self) -> VectorStoreCandidate:
        timing = _percentiles(self.timings_ms)
        return VectorStoreCandidate(
            name=self.name,
            kind=self.name,
            query_p95_ms=timing["p95"],
            update_visibility_failures=self.update_visibility_failures,
            query_errors=self.query_errors,
            rss_mb=self.rss_mb,
        )

    def as_report_candidate(self) -> dict[str, object]:
        return {
            "name": self.name,
            "timings": {"hybrid_query_ms": _percentiles(self.timings_ms)},
            "quality_metrics": {
                "update_visibility_failures": float(self.update_visibility_failures),
                "query_errors": float(self.query_errors),
            },
            "resource_metrics": {"rss_mb": self.rss_mb},
            "failing_sample_ids": list(self.failing_sample_ids),
        }

    def failure_diagnostic_text(self) -> str:
        return "\n\n".join(
            f"sample_id={value.sample_id} exception_type={value.exception_type}\n"
            f"{value.traceback.rstrip()}"
            for value in self.failure_diagnostics
        )


@dataclass(frozen=True, slots=True)
class CandidateLatencyPair:
    query_only_first: bool
    query_only: CandidateMeasurement
    with_updates: CandidateMeasurement

    @property
    def p95_increase_ms(self) -> float:
        return (
            self.with_updates.gate_value.query_p95_ms
            - self.query_only.gate_value.query_p95_ms
        )


@dataclass(frozen=True, slots=True)
class CandidateLatencyComparison:
    pairs: tuple[CandidateLatencyPair, ...]

    @property
    def conservative_p95_increase_ms(self) -> float:
        """Return the maximum non-negative stress-minus-control paired increase."""
        return max((max(0.0, pair.p95_increase_ms) for pair in self.pairs), default=0.0)


@dataclass(frozen=True, slots=True)
class PreparedVectorStage:
    fixture_manifest_sha256: str
    workload: SyntheticVectorWorkload
    candidates: tuple[PreparedCandidate, ...]


StoreFactory = Callable[[Path], Any]


def run(config_path: Path, output_root: Path) -> StageRunResult:
    config = load_config(config_path)
    repository_root = _repository_root(config_path)
    context_path = repository_root / "artifacts/vector-store/benchmark-context.json"
    stage = load_prepared_stage(context_path, repository_root=repository_root)
    return asyncio.run(
        run_prepared(
            config=config,
            stage=stage,
            output_root=output_root,
            repository_root=repository_root,
        )
    )


def load_config(path: Path) -> VectorBenchmarkConfig:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or set(raw) != _REQUIRED_CONFIG:
        raise ValueError("VectorStore benchmark config is not the closed schema")
    if raw["schema_version"] != 1 or raw["protocol_version"] != 1:
        raise ValueError("VectorStore benchmark protocol is unsupported")
    if raw["hard_gates"] != _EXPECTED_GATES or raw["selection"] != _EXPECTED_SELECTION:
        raise ValueError("VectorStore benchmark gates differ from the approved protocol")
    counts = (raw["query_count"], raw["update_cycle_count"], raw["worker_count"])
    if any(not isinstance(value, int) or isinstance(value, bool) or value <= 0 for value in counts):
        raise ValueError("VectorStore benchmark counts must be positive integers")
    if counts != (1000, 100, 8):
        raise ValueError("VectorStore benchmark scale differs from the approved protocol")
    return VectorBenchmarkConfig(*counts)


def load_prepared_stage(path: Path, *, repository_root: Path) -> PreparedVectorStage:
    try:
        raw_bytes = path.read_bytes()
    except OSError as error:
        raise ValueError("prepared VectorStore benchmark context is unavailable") from error
    raw = strict_json_loads(raw_bytes.decode("utf-8"))
    if not isinstance(raw, dict) or set(raw) != _CONTEXT_FIELDS:
        raise ValueError("prepared VectorStore context is not the closed schema")
    _require_int(raw, "schema_version", expected=1)
    index_schema_version = _require_int(raw, "index_schema_version", expected=1)
    dimension = _require_int(raw, "dimension")
    document_count = _require_int(raw, "document_count")
    payload_text_bytes = _require_int(raw, "payload_text_bytes")
    if dimension not in {384, 1024}:
        raise ValueError("prepared VectorStore dimension is not a retrieval candidate")
    if document_count < 10_000 or payload_text_bytes < 2 * 1024**3:
        raise ValueError("prepared VectorStore workload is below the approved stress scale")
    schema = IndexSchema(
        index_version=_required_string(raw, "index_version"),
        dimension=dimension,
        embedding_model_id=_required_string(raw, "embedding_model_id"),
        chunk_schema_id=_required_string(raw, "chunk_schema_id"),
    )
    source_revision = _immutable_revision(_required_string(raw, "source_revision"))
    project_license = _license(raw["project_license"])
    raw_candidates = raw["candidates"]
    if not isinstance(raw_candidates, list) or not raw_candidates:
        raise ValueError("prepared VectorStore context requires candidates")
    candidates = tuple(
        _candidate(
            value,
            repository_root=repository_root,
            source_revision=source_revision,
            project_license=project_license,
        )
        for value in raw_candidates
    )
    names = [candidate.name for candidate in candidates]
    if len(names) != len(set(names)) or any(
        name not in {"qdrant-client-local", "qdrant-edge-py"} for name in names
    ):
        raise ValueError("prepared VectorStore candidates are duplicated or unsupported")
    if index_schema_version != 1:
        raise ValueError("unsupported VectorStore index schema")
    return PreparedVectorStage(
        fixture_manifest_sha256=hashlib.sha256(raw_bytes).hexdigest(),
        workload=SyntheticVectorWorkload(schema, document_count, payload_text_bytes),
        candidates=candidates,
    )


async def run_prepared(
    *,
    config: VectorBenchmarkConfig,
    stage: PreparedVectorStage,
    output_root: Path,
    repository_root: Path,
    store_factories: Mapping[CandidateKind, StoreFactory] | None = None,
    enforce_stress_scale: bool = True,
) -> StageRunResult:
    if enforce_stress_scale and (
        stage.workload.document_count < 10_000
        or stage.workload.payload_text_bytes < 2 * 1024**3
    ):
        raise ValueError("VectorStore candidate promotion requires the full stress workload")
    if not stage.candidates:
        raise ValueError("VectorStore benchmark requires at least one prepared candidate")
    factories: Mapping[CandidateKind, StoreFactory] = store_factories or {
        "qdrant-client-local": lambda path: QdrantLocalStore(path),
        "qdrant-edge-py": lambda path: QdrantEdgeStore(path),
    }
    started_at = datetime.now(UTC).replace(microsecond=0)
    measurements: list[CandidateMeasurement] = []
    with tempfile.TemporaryDirectory(prefix="meeting-copilot-vector-bench-") as temporary:
        temporary_root = Path(temporary)
        for candidate in stage.candidates:
            factory = factories.get(candidate.name)
            if factory is None:
                measurements.append(_unavailable_measurement(candidate.name, config))
                continue
            measurements.append(
                await benchmark_candidate(
                    name=candidate.name,
                    store=factory(temporary_root / candidate.name),
                    workload=stage.workload,
                    config=config,
                )
            )
    decision = choose_vector_store([value.gate_value for value in measurements])
    selected_candidate = next(
        (
            candidate
            for candidate in stage.candidates
            if candidate.name == decision.winner
        ),
        stage.candidates[0],
    )
    selected_provider = (
        "qdrant_local"
        if selected_candidate.name == "qdrant-client-local"
        else "qdrant_edge"
    )
    trusted_root = output_root / ".trusted-inputs"
    trusted_root.mkdir(parents=True, exist_ok=True)
    candidate_root = Path(
        tempfile.mkdtemp(prefix=f"{selected_provider}-", dir=trusted_root)
    )
    selected_artifact, artifact_inputs = build_vector_store_artifact(
        provider=selected_provider,
        repository_root=repository_root,
        candidate_root=candidate_root,
        source_revision=selected_candidate.source_revision,
        adapter_source_paths=selected_candidate.adapter_source_paths,
        project_license=selected_candidate.project_license,
        runtime_distributions=selected_candidate.runtime_distributions,
        lock_path=repository_root / "python-service/uv.lock",
    )
    report_measurement = next(
        (measurement for measurement in measurements if measurement.name == decision.winner),
        measurements[0],
    )
    environment = _environment(
        started_at=started_at,
        fixture_hash=stage.fixture_manifest_sha256,
        config=config,
        revisions={candidate.name: candidate.source_revision for candidate in stage.candidates},
    )
    metrics = _metrics(measurements, report_measurement)
    gate = {
        "protocol_version": 1,
        "stage": "vector-store",
        "status": decision.status,
        "winner": decision.winner,
        "reasons": [] if decision.winner is not None else ["no_candidate_passed_hard_gates"],
        "fixture_manifest_sha256": stage.fixture_manifest_sha256,
        "selected_configuration": (
            {"provider": decision.winner, "index_schema_version": 1}
            if decision.winner is not None
            else {}
        ),
    }
    run_directory = create_report(
        output_root,
        started_at,
        environment,
        metrics,
        gate,
        selected_artifact,
        artifact_inputs=artifact_inputs,
    )
    return StageRunResult(run_directory=run_directory, artifact_inputs=artifact_inputs)


async def benchmark_candidate(
    *,
    name: CandidateKind,
    store: Any,
    workload: SyntheticVectorWorkload,
    config: VectorBenchmarkConfig,
    run_updates: bool = True,
) -> CandidateMeasurement:
    query_ids = tuple(f"{name}.q{index:04d}" for index in range(config.query_count))
    update_ids = (
        tuple(f"{name}.u{index:04d}" for index in range(config.update_cycle_count))
        if run_updates
        else ()
    )
    evaluated = (*query_ids, *update_ids)
    timings: list[float] = []
    failures: list[str] = []
    diagnostics: list[CandidateFailureDiagnostic] = []
    query_errors = 0
    visibility_errors = 0
    update_cycles_completed = 0
    update_cycles_completed_during_queries = 0
    query_started = asyncio.Event()
    queries_complete = asyncio.Event()
    remaining_query_workers = config.worker_count
    try:
        await store.ensure_version(workload.schema)
        await _seed_store(store, workload)
        await _warm_query_workers(store, workload, config)

        queue: asyncio.Queue[tuple[int, str] | None] = asyncio.Queue()
        for index, sample_id in enumerate(query_ids):
            queue.put_nowait((index, sample_id))
        for _ in range(config.worker_count):
            queue.put_nowait(None)

        async def query_worker() -> None:
            nonlocal query_errors, remaining_query_workers
            try:
                while (item := await queue.get()) is not None:
                    index, sample_id = item
                    dense, sparse = _query_vectors(index, workload.schema.dimension)
                    query_started.set()
                    started = time.perf_counter_ns()
                    try:
                        await store.search_dense(workload.schema.index_version, dense, 20)
                        await store.search_sparse(workload.schema.index_version, sparse, 20)
                    except Exception as error:
                        query_errors += 1
                        failures.append(sample_id)
                        diagnostics.append(_safe_failure_diagnostic(sample_id, error))
                    finally:
                        timings.append((time.perf_counter_ns() - started) / 1_000_000)
            finally:
                remaining_query_workers -= 1
                if remaining_query_workers == 0:
                    queries_complete.set()

        async def update_worker() -> None:
            nonlocal update_cycles_completed, update_cycles_completed_during_queries
            nonlocal visibility_errors
            await query_started.wait()
            for index, sample_id in enumerate(update_ids):
                old_point = _point(index, "r1", workload)
                new_point = _point(index, f"r{index + 2}", workload, updated=True)
                try:
                    await store.upsert(workload.schema.index_version, (new_point,))
                    inserted = await store.retrieve(
                        workload.schema.index_version, (new_point.chunk_id,)
                    )
                    await store.delete(workload.schema.index_version, (old_point.chunk_id,))
                    removed = await store.retrieve(
                        workload.schema.index_version, (old_point.chunk_id,)
                    )
                    update_cycles_completed += 1
                    if not queries_complete.is_set():
                        update_cycles_completed_during_queries += 1
                    if {hit.chunk_id for hit in inserted} != {new_point.chunk_id} or removed:
                        visibility_errors += 1
                        failures.append(sample_id)
                except Exception as error:
                    visibility_errors += 1
                    failures.append(sample_id)
                    diagnostics.append(_safe_failure_diagnostic(sample_id, error))

        tasks: list[asyncio.Task[None]] = []
        if run_updates:
            tasks.append(asyncio.create_task(update_worker()))
        tasks.extend(
            asyncio.create_task(query_worker()) for _ in range(config.worker_count)
        )
        await asyncio.gather(*tasks)
    except Exception:
        query_errors = config.query_count
        visibility_errors = len(update_ids)
        failures = list(evaluated)
        if not timings:
            timings = [1_000_000.0] * config.query_count
    finally:
        try:
            await store.aclose()
        except Exception:
            pass
    return CandidateMeasurement(
        name=name,
        timings_ms=tuple(timings),
        update_visibility_failures=visibility_errors,
        query_errors=query_errors,
        rss_mb=_rss_mb(),
        failing_sample_ids=tuple(sorted(set(failures))),
        evaluated_sample_ids=evaluated,
        update_cycles_completed=update_cycles_completed,
        update_cycles_completed_during_queries=update_cycles_completed_during_queries,
        failure_diagnostics=tuple(diagnostics),
    )


async def benchmark_latency_pairs(
    *,
    name: CandidateKind,
    store_factory: StoreFactory,
    root: Path,
    workload: SyntheticVectorWorkload,
    config: VectorBenchmarkConfig,
    pair_count: int = 2,
) -> CandidateLatencyComparison:
    if pair_count < 2 or pair_count % 2:
        raise ValueError("latency comparison requires a positive even pair count")
    pairs: list[CandidateLatencyPair] = []
    for pair_index in range(pair_count):
        query_only_first = pair_index % 2 == 0
        order = (False, True) if query_only_first else (True, False)
        measurements: dict[bool, CandidateMeasurement] = {}
        for run_updates in order:
            label = "with-updates" if run_updates else "query-only"
            measurements[run_updates] = await benchmark_candidate(
                name=name,
                store=store_factory(root / f"pair-{pair_index:02d}-{label}"),
                workload=workload,
                config=config,
                run_updates=run_updates,
            )
        pairs.append(
            CandidateLatencyPair(
                query_only_first=query_only_first,
                query_only=measurements[False],
                with_updates=measurements[True],
            )
        )
    return CandidateLatencyComparison(tuple(pairs))


async def _warm_query_workers(
    store: Any, workload: SyntheticVectorWorkload, config: VectorBenchmarkConfig
) -> None:
    warmup_count = min(max(10, config.worker_count), config.query_count)
    queue: asyncio.Queue[int | None] = asyncio.Queue()
    for index in range(warmup_count):
        queue.put_nowait(index)
    for _ in range(config.worker_count):
        queue.put_nowait(None)

    async def worker() -> None:
        while (index := await queue.get()) is not None:
            dense, sparse = _query_vectors(index, workload.schema.dimension)
            await store.search_dense(workload.schema.index_version, dense, 20)
            await store.search_sparse(workload.schema.index_version, sparse, 20)

    await asyncio.gather(
        *(asyncio.create_task(worker()) for _ in range(config.worker_count))
    )


async def _seed_store(store: Any, workload: SyntheticVectorWorkload) -> None:
    batch: list[VectorPoint] = []
    for index in range(workload.document_count):
        batch.append(_point(index, "r1", workload))
        if len(batch) == 64:
            await store.upsert(workload.schema.index_version, tuple(batch))
            batch.clear()
    if batch:
        await store.upsert(workload.schema.index_version, tuple(batch))


def _point(
    index: int,
    revision: str,
    workload: SyntheticVectorWorkload,
    *,
    updated: bool = False,
) -> VectorPoint:
    content_size = workload.payload_text_bytes // workload.document_count
    if index < workload.payload_text_bytes % workload.document_count:
        content_size += 1
    marker = "y" if updated else "x"
    content = marker * content_size
    identity = json.dumps([index, revision], separators=(",", ":")).encode("utf-8")
    chunk_id = hashlib.sha256(identity).hexdigest()
    dense, sparse = _query_vectors(index, workload.schema.dimension)
    return VectorPoint(
        chunk_id=chunk_id,
        root_uuid="00000000-0000-4000-8000-000000000001",
        document_normalization_schema_id="normalized-document-v1",
        document_id=hashlib.sha256(f"document:{index}".encode()).hexdigest(),
        document_revision=revision,
        chunk_schema_id=workload.schema.chunk_schema_id,
        relative_path=f"documents/{index:05d}.md",
        title=f"D{index:05d}",
        heading_path=(),
        chunk_index=0,
        source_start_char=0,
        source_end_char=len(content),
        content=content,
        content_hash=hashlib.sha256(content.encode("utf-8")).hexdigest(),
        modified_at="2026-07-17T00:00:00Z",
        document_tags=(),
        embedding_model_id=workload.schema.embedding_model_id,
        index_version=workload.schema.index_version,
        dense=dense,
        sparse=sparse,
    )


def _safe_failure_diagnostic(
    sample_id: str, error: Exception
) -> CandidateFailureDiagnostic:
    error_type = type(error)
    return CandidateFailureDiagnostic(
        sample_id=sample_id,
        exception_type=f"{error_type.__module__}.{error_type.__qualname__}",
        traceback=(
            "Traceback (most recent call last):\n"
            + "".join(traceback.format_tb(error.__traceback__))
        ),
    )


def _query_vectors(index: int, dimension: int) -> tuple[tuple[float, ...], SparseVector]:
    first = index % dimension
    second = (index * 17 + 1) % dimension
    values = [0.0] * dimension
    if first == second:
        values[first] = 1.0
    else:
        magnitude = math.sqrt(2.0)
        values[first] = 1.0 / magnitude
        values[second] = 1.0 / magnitude
    sparse_index = index % 65_536
    return tuple(values), SparseVector((sparse_index,), (1.0,))


def _metrics(
    measurements: Sequence[CandidateMeasurement], selected: CandidateMeasurement
) -> dict[str, object]:
    evaluated = sorted(
        {sample_id for measurement in measurements for sample_id in measurement.evaluated_sample_ids}
    )
    failing = sorted(
        {sample_id for measurement in measurements for sample_id in measurement.failing_sample_ids}
    )
    return {
        "protocol_version": 1,
        "stage": "vector-store",
        "timings": {"hybrid_query_ms": _percentiles(selected.timings_ms)},
        "quality_metrics": {
            "update_visibility_failures": float(selected.update_visibility_failures),
            "query_errors": float(selected.query_errors),
        },
        "resource_metrics": {"rss_mb": selected.rss_mb},
        "failing_sample_ids": failing,
        "evaluated_sample_ids": evaluated,
        "candidates": [measurement.as_report_candidate() for measurement in measurements],
    }


def _environment(
    *,
    started_at: datetime,
    fixture_hash: str,
    config: VectorBenchmarkConfig,
    revisions: Mapping[str, str],
) -> dict[str, object]:
    system = platform.system()
    os_name = "macOS" if system == "Darwin" else system
    if os_name not in {"macOS", "Linux", "Windows"}:
        raise ValueError("unsupported VectorStore benchmark OS")
    return {
        "protocol_version": 1,
        "stage": "vector-store",
        "started_at_utc": started_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "os": os_name,
        "os_build": _opaque(platform.release(), "unknown-build"),
        "chip": _opaque(platform.machine(), "unknown-chip"),
        "model_revisions": dict(revisions),
        "fixture_manifest_sha256": fixture_hash,
        "warmup_count": min(10, config.query_count),
        "run_count": config.query_count,
    }


def _candidate(
    value: object,
    *,
    repository_root: Path,
    source_revision: str,
    project_license: LicenseRecord,
) -> PreparedCandidate:
    if not isinstance(value, dict) or set(value) != _CANDIDATE_FIELDS:
        raise ValueError("prepared VectorStore candidate is not the closed schema")
    name = value["name"]
    if name not in {"qdrant-client-local", "qdrant-edge-py"}:
        raise ValueError("prepared VectorStore candidate kind is unsupported")
    raw_paths = value["adapter_source_paths"]
    if not isinstance(raw_paths, list) or not raw_paths:
        raise ValueError("prepared VectorStore candidate requires adapter source paths")
    source_paths = tuple(_safe_relative(item) for item in raw_paths)
    raw_distributions = value["runtime_distributions"]
    if not isinstance(raw_distributions, list) or not raw_distributions:
        raise ValueError("prepared VectorStore candidate requires runtime distributions")
    distributions = tuple(
        _distribution(item, repository_root=repository_root) for item in raw_distributions
    )
    return PreparedCandidate(
        name=name,
        source_revision=source_revision,
        adapter_source_paths=source_paths,
        project_license=project_license,
        runtime_distributions=distributions,
    )


def _distribution(value: object, *, repository_root: Path) -> RuntimeDistribution:
    if not isinstance(value, dict) or set(value) != _DISTRIBUTION_FIELDS:
        raise ValueError("prepared runtime distribution is not the closed schema")
    audits = value["macho_audits"]
    if not isinstance(audits, list):
        raise ValueError("prepared runtime Mach-O audits must be an array")
    parsed_audits: list[MachOAudit] = []
    for audit in audits:
        if not isinstance(audit, dict) or set(audit) != _AUDIT_FIELDS:
            raise ValueError("prepared runtime Mach-O audit is not the closed schema")
        parsed_audits.append(
            MachOAudit(
                path=_safe_relative(audit["path"]),
                architecture=_required_string(audit, "architecture"),
                minos=_required_string(audit, "minos"),
                sha256=_required_string(audit, "sha256"),
            )
        )
    wheel_hashes = value["wheel_sha256"]
    if not isinstance(wheel_hashes, list) or not all(isinstance(item, str) for item in wheel_hashes):
        raise ValueError("prepared runtime wheel hashes must be an array")
    return RuntimeDistribution(
        distribution_name=_required_string(value, "distribution_name"),
        distribution_version=_required_string(value, "distribution_version"),
        logical_artifact_id=_required_string(value, "logical_artifact_id"),
        source_revision=_immutable_revision(_required_string(value, "source_revision")),
        export_recipe_sha256=_required_string(value, "export_recipe_sha256"),
        archive_path=_safe_repository_path(repository_root, value["archive_path"]),
        extracted_root=_safe_repository_path(repository_root, value["extracted_root"]),
        license=_license(value["license"]),
        wheel_sha256=tuple(wheel_hashes),
        macho_audits=tuple(parsed_audits),
    )


def _license(value: object) -> LicenseRecord:
    if not isinstance(value, dict) or set(value) != {"id", "text_sha256", "url"}:
        raise ValueError("prepared runtime license is not the closed schema")
    return LicenseRecord(
        identifier=_required_string(value, "id"),
        text_sha256=_required_string(value, "text_sha256"),
        url=_required_string(value, "url"),
    )


def _safe_repository_path(root: Path, value: object) -> Path:
    relative = _safe_relative(value)
    candidate = (root / relative).resolve(strict=True)
    try:
        candidate.relative_to(root.resolve(strict=True))
    except ValueError as error:
        raise ValueError("prepared runtime path escapes the repository") from error
    return candidate


def _safe_relative(value: object) -> str:
    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value:
        raise ValueError("prepared runtime path must be repository-relative")
    path = PurePosixPath(value)
    if any(part in {"", ".", ".."} for part in path.parts) or str(path) != value:
        raise ValueError("prepared runtime path is not canonical")
    return value


def _repository_root(config_path: Path) -> Path:
    resolved = config_path.resolve(strict=True)
    for parent in resolved.parents:
        if (parent / "python-service/pyproject.toml").is_file() and (
            parent / "benchmarks/config"
        ).is_dir():
            return parent
    raise ValueError("cannot locate repository root from benchmark config")


def _percentiles(values: Sequence[float]) -> dict[str, float]:
    if not values or any(not math.isfinite(value) or value < 0 for value in values):
        raise ValueError("VectorStore timing samples must be finite and non-negative")
    ordered = sorted(float(value) for value in values)

    def value(percentile: float) -> float:
        index = max(0, math.ceil(percentile * len(ordered)) - 1)
        return ordered[index]

    return {"p50": value(0.50), "p95": value(0.95), "p99": value(0.99)}


def _rss_mb() -> float:
    rss = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    if sys.platform == "darwin":
        return rss / 1024**2
    return rss / 1024


def _unavailable_measurement(
    name: CandidateKind, config: VectorBenchmarkConfig
) -> CandidateMeasurement:
    evaluated = tuple(
        [f"{name}.q{index:04d}" for index in range(config.query_count)]
        + [f"{name}.u{index:04d}" for index in range(config.update_cycle_count)]
    )
    return CandidateMeasurement(
        name=name,
        timings_ms=(1_000_000.0,) * config.query_count,
        update_visibility_failures=config.update_cycle_count,
        query_errors=config.query_count,
        rss_mb=_rss_mb(),
        failing_sample_ids=evaluated,
        evaluated_sample_ids=evaluated,
    )


def _required_string(value: Mapping[str, object], field: str) -> str:
    result = value.get(field)
    if not isinstance(result, str) or not result:
        raise ValueError(f"prepared VectorStore {field} must be a non-empty string")
    return result


def _require_int(
    value: Mapping[str, object], field: str, *, expected: int | None = None
) -> int:
    result = value.get(field)
    if not isinstance(result, int) or isinstance(result, bool) or result <= 0:
        raise ValueError(f"prepared VectorStore {field} must be a positive integer")
    if expected is not None and result != expected:
        raise ValueError(f"prepared VectorStore {field} is unsupported")
    return result


def _immutable_revision(value: str) -> str:
    if value.casefold() in {"main", "master", "latest"}:
        raise ValueError("prepared VectorStore revision must be immutable")
    return value


def _opaque(value: str, fallback: str) -> str:
    normalized = "".join(character if character.isalnum() or character in "._:-" else "-" for character in value)
    normalized = normalized.strip("-")[:63]
    return normalized or fallback
