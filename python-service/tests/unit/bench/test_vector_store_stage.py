from __future__ import annotations

import asyncio
import hashlib
import json
import zipfile
from pathlib import Path

import pytest

import copilot_service.bench.vector_store as vector_store_module
from copilot_service.bench.runtime_artifact import LicenseRecord, RuntimeDistribution
from copilot_service.bench.vector_store import (
    PreparedCandidate,
    PreparedVectorStage,
    SyntheticVectorWorkload,
    VectorBenchmarkConfig,
    benchmark_candidate,
    load_config,
    run_prepared,
)
from copilot_service.vector.models import IndexSchema, SparseVector, VectorHit


LICENSE = LicenseRecord("Apache-2.0", "a" * 64, "https://example.invalid/license")
SECRET_PAYLOAD_TEXT = "private customer payload must not enter diagnostics"


class MemoryStore:
    def __init__(self, _path: Path) -> None:
        self.points = {}

    async def ensure_version(self, schema) -> None:
        self.schema = schema

    async def upsert(self, _version, points) -> None:
        self.points.update({point.chunk_id: point for point in points})

    async def delete(self, _version, chunk_ids) -> None:
        for chunk_id in chunk_ids:
            self.points.pop(chunk_id, None)

    async def retrieve(self, _version, chunk_ids):
        return [
            VectorHit(chunk_id=value, score=1.0, payload=self.points[value].payload())
            for value in chunk_ids
            if value in self.points
        ]

    async def search_dense(self, _version, _vector, _limit):
        return []

    async def search_sparse(self, _version, vector, _limit):
        assert isinstance(vector, SparseVector)
        return []

    async def aclose(self) -> None:
        pass


class CountingMemoryStore(MemoryStore):
    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.upsert_calls = 0

    async def upsert(self, version, points) -> None:
        self.upsert_calls += 1
        await super().upsert(version, points)


class DiagnosticFailureStore(MemoryStore):
    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.dense_calls = 0
        self.upsert_calls = 0

    async def search_dense(self, version, vector, limit):
        self.dense_calls += 1
        if self.dense_calls > 1:
            raise ValueError(SECRET_PAYLOAD_TEXT)
        return await super().search_dense(version, vector, limit)

    async def upsert(self, version, points) -> None:
        self.upsert_calls += 1
        if self.upsert_calls > 1:
            raise RuntimeError(SECRET_PAYLOAD_TEXT)
        await super().upsert(version, points)


class WarmupShapeStore(MemoryStore):
    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.dense_calls = 0
        self.warmup_active = 0
        self.max_warmup_active = 0

    async def search_dense(self, version, vector, limit):
        self.dense_calls += 1
        if self.dense_calls <= 10:
            self.warmup_active += 1
            self.max_warmup_active = max(self.max_warmup_active, self.warmup_active)
            await asyncio.sleep(0)
            self.warmup_active -= 1
        return await super().search_dense(version, vector, limit)


class ProgressMemoryStore(MemoryStore):
    async def upsert(self, version, points) -> None:
        await asyncio.sleep(0)
        await super().upsert(version, points)

    async def delete(self, version, chunk_ids) -> None:
        await asyncio.sleep(0)
        await super().delete(version, chunk_ids)

    async def retrieve(self, version, chunk_ids):
        await asyncio.sleep(0)
        return await super().retrieve(version, chunk_ids)

    async def search_dense(self, version, vector, limit):
        await asyncio.sleep(0)
        return await super().search_dense(version, vector, limit)

    async def search_sparse(self, version, vector, limit):
        await asyncio.sleep(0)
        return await super().search_sparse(version, vector, limit)


def runtime_distribution(tmp_path: Path) -> RuntimeDistribution:
    root = tmp_path / "runtime"
    root.mkdir()
    (root / "runtime.py").write_text("VERSION = 1\n", encoding="utf-8")
    archive = tmp_path / "qdrant_client-1.18.0-py3-none-any.whl"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.write(root / "runtime.py", "runtime.py")
    return RuntimeDistribution(
        distribution_name="qdrant-client",
        distribution_version="1.18.0",
        logical_artifact_id="qdrant-client-runtime",
        source_revision="1.18.0",
        export_recipe_sha256="b" * 64,
        archive_path=archive,
        extracted_root=root,
        license=LICENSE,
        wheel_sha256=(hashlib.sha256(archive.read_bytes()).hexdigest(),),
        macho_audits=(),
    )


def write_lock(repository: Path, distribution: RuntimeDistribution) -> None:
    lock = repository / "python-service/uv.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    wheel_hash = hashlib.sha256(distribution.archive_path.read_bytes()).hexdigest()
    lock.write_text(
        "\n".join(
            (
                "version = 1",
                "[[package]]",
                f'name = "{distribution.distribution_name}"',
                f'version = "{distribution.distribution_version}"',
                "wheels = [",
                "  { url = \"https://example.invalid/"
                f"{distribution.archive_path.name}\", hash = \"sha256:{wheel_hash}\" }},",
                "]",
                "",
            )
        ),
        encoding="utf-8",
    )


@pytest.mark.asyncio
async def test_query_only_control_uses_identical_queries_without_running_updates(
    tmp_path: Path,
) -> None:
    store = CountingMemoryStore(tmp_path)
    measurement = await benchmark_candidate(
        name="qdrant-client-local",
        store=store,
        workload=SyntheticVectorWorkload(
            IndexSchema("v1", 2, "test-embedding", "chunk-schema"),
            document_count=10,
            payload_text_bytes=100,
        ),
        config=VectorBenchmarkConfig(query_count=5, update_cycle_count=2, worker_count=2),
        run_updates=False,
    )

    assert store.upsert_calls == 1
    assert measurement.query_errors == 0
    assert measurement.update_visibility_failures == 0
    assert measurement.evaluated_sample_ids == tuple(
        f"qdrant-client-local.q{index:04d}" for index in range(5)
    )


@pytest.mark.asyncio
async def test_benchmark_warms_the_configured_concurrent_query_shape(tmp_path: Path) -> None:
    store = WarmupShapeStore(tmp_path)
    await benchmark_candidate(
        name="qdrant-client-local",
        store=store,
        workload=SyntheticVectorWorkload(
            IndexSchema("v1", 2, "test-embedding", "chunk-schema"),
            document_count=10,
            payload_text_bytes=100,
        ),
        config=VectorBenchmarkConfig(query_count=10, update_cycle_count=1, worker_count=8),
        run_updates=False,
    )

    assert store.max_warmup_active == 8


@pytest.mark.asyncio
async def test_stress_measurement_reports_update_progress_during_timed_queries(
    tmp_path: Path,
) -> None:
    measurement = await benchmark_candidate(
        name="qdrant-client-local",
        store=ProgressMemoryStore(tmp_path),
        workload=SyntheticVectorWorkload(
            IndexSchema("v1", 2, "test-embedding", "chunk-schema"),
            document_count=10,
            payload_text_bytes=100,
        ),
        config=VectorBenchmarkConfig(query_count=20, update_cycle_count=3, worker_count=2),
    )

    assert measurement.query_errors == 0
    assert measurement.update_visibility_failures == 0
    assert measurement.update_cycles_completed == 3
    assert 0 < measurement.update_cycles_completed_during_queries <= 3


@pytest.mark.asyncio
async def test_latency_pairs_balance_order_and_do_not_cancel_positive_increases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Path, bool]] = []
    p95_values = iter((30.0, 10.0, 31.0, 10.0))

    async def fake_benchmark_candidate(
        *, name, store, workload, config, run_updates=True
    ):
        calls.append((store, run_updates))
        return vector_store_module.CandidateMeasurement(
            name=name,
            timings_ms=(next(p95_values),),
            update_visibility_failures=0,
            query_errors=0,
            rss_mb=1.0,
            failing_sample_ids=(),
            evaluated_sample_ids=(),
        )

    monkeypatch.setattr(vector_store_module, "benchmark_candidate", fake_benchmark_candidate)
    comparison = await vector_store_module.benchmark_latency_pairs(
        name="qdrant-client-local",
        store_factory=lambda path: path,
        root=tmp_path,
        workload=SyntheticVectorWorkload(
            IndexSchema("v1", 2, "test-embedding", "chunk-schema"),
            document_count=10,
            payload_text_bytes=100,
        ),
        config=VectorBenchmarkConfig(query_count=10, update_cycle_count=3, worker_count=2),
        pair_count=2,
    )

    assert [pair.query_only_first for pair in comparison.pairs] == [True, False]
    assert [run_updates for _, run_updates in calls] == [False, True, True, False]
    assert len({path for path, _ in calls}) == 4
    assert [pair.p95_increase_ms for pair in comparison.pairs] == [-20.0, 21.0]
    assert comparison.conservative_p95_increase_ms == 21.0


@pytest.mark.asyncio
async def test_worker_failures_retain_safe_diagnostics_outside_release_report(
    tmp_path: Path,
) -> None:
    measurement = await benchmark_candidate(
        name="qdrant-client-local",
        store=DiagnosticFailureStore(tmp_path),
        workload=SyntheticVectorWorkload(
            IndexSchema("v1", 2, "test-embedding", "chunk-schema"),
            document_count=1,
            payload_text_bytes=10,
        ),
        config=VectorBenchmarkConfig(query_count=1, update_cycle_count=1, worker_count=1),
    )

    assert measurement.query_errors == 1
    assert measurement.update_visibility_failures == 1
    diagnostics = {value.sample_id: value for value in measurement.failure_diagnostics}
    assert set(diagnostics) == {"qdrant-client-local.q0000", "qdrant-client-local.u0000"}
    assert diagnostics["qdrant-client-local.q0000"].exception_type == "builtins.ValueError"
    assert diagnostics["qdrant-client-local.u0000"].exception_type == "builtins.RuntimeError"
    for diagnostic in diagnostics.values():
        assert diagnostic.traceback.startswith("Traceback (most recent call last):\n")
        assert "test_vector_store_stage.py" in diagnostic.traceback
        assert SECRET_PAYLOAD_TEXT not in diagnostic.traceback

    failure_text = measurement.failure_diagnostic_text()
    assert all(sample_id in failure_text for sample_id in diagnostics)
    assert "builtins.ValueError" in failure_text
    assert "builtins.RuntimeError" in failure_text
    assert SECRET_PAYLOAD_TEXT not in failure_text
    report_text = json.dumps(measurement.as_report_candidate(), sort_keys=True)
    assert "failure_diagnostics" not in report_text
    assert SECRET_PAYLOAD_TEXT not in report_text


@pytest.mark.asyncio
async def test_prepared_stage_measures_and_reports_selected_local_candidate(
    tmp_path: Path,
) -> None:
    repository = tmp_path / "repo"
    adapter = repository / "python-service/src/copilot_service/vector/qdrant_local.py"
    adapter.parent.mkdir(parents=True)
    adapter.write_text("class Local: pass\n", encoding="utf-8")
    distribution = runtime_distribution(tmp_path)
    write_lock(repository, distribution)
    stage = PreparedVectorStage(
        fixture_manifest_sha256="d" * 64,
        workload=SyntheticVectorWorkload(
            IndexSchema("v1", 2, "test-embedding", "chunk-schema"),
            document_count=10,
            payload_text_bytes=100,
        ),
        candidates=(
            PreparedCandidate(
                name="qdrant-client-local",
                source_revision="deadbeef",
                adapter_source_paths=(
                    "python-service/src/copilot_service/vector/qdrant_local.py",
                ),
                project_license=LICENSE,
                runtime_distributions=(distribution,),
            ),
        ),
    )
    result = await run_prepared(
        config=VectorBenchmarkConfig(query_count=5, update_cycle_count=2, worker_count=2),
        stage=stage,
        output_root=tmp_path / "reports",
        repository_root=repository,
        store_factories={"qdrant-client-local": MemoryStore},
        enforce_stress_scale=False,
    )
    gate = json.loads((result.run_directory / "gate.json").read_text(encoding="utf-8"))
    metrics = json.loads(
        (result.run_directory / "metrics.json").read_text(encoding="utf-8")
    )
    assert gate["winner"] == "qdrant-client-local"
    assert gate["selected_configuration"] == {
        "provider": "qdrant-client-local",
        "index_schema_version": 1,
    }
    assert metrics["quality_metrics"] == {
        "query_errors": 0.0,
        "update_visibility_failures": 0.0,
    }


def test_committed_vector_config_is_closed_and_exact(tmp_path: Path) -> None:
    config = tmp_path / "vector-store.yaml"
    config.write_text(
        """schema_version: 1
protocol_version: 1
query_count: 1000
update_cycle_count: 100
worker_count: 8
hard_gates:
  query_p95_max_ms: 80.0
  update_visibility_failures: 0
  query_errors: 0
  rss_max_mb: 4096.0
selection:
  order: [qdrant-client-local, qdrant-edge-py]
  forbidden: [qdrant-server]
""",
        encoding="utf-8",
    )
    assert load_config(config) == VectorBenchmarkConfig(1000, 100, 8)
    config.write_text(config.read_text() + "candidate_metrics: forged\n", encoding="utf-8")
    with pytest.raises(ValueError, match="closed schema"):
        load_config(config)


def test_promotion_refuses_smaller_development_workload(tmp_path: Path) -> None:
    repository = tmp_path / "repo"
    repository.mkdir()
    stage = PreparedVectorStage(
        fixture_manifest_sha256="e" * 64,
        workload=SyntheticVectorWorkload(
            IndexSchema("v1", 2, "test", "chunk"), 10, 100
        ),
        candidates=(),
    )
    with pytest.raises(ValueError, match="full stress workload"):
        import asyncio

        asyncio.run(
            run_prepared(
                config=VectorBenchmarkConfig(5, 2, 2),
                stage=stage,
                output_root=tmp_path / "reports",
                repository_root=repository,
            )
        )
