from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from copilot_service.bench.runtime_artifact import LicenseRecord, RuntimeDistribution
from copilot_service.bench.vector_store import (
    PreparedCandidate,
    PreparedVectorStage,
    SyntheticVectorWorkload,
    VectorBenchmarkConfig,
    load_config,
    run_prepared,
)
from copilot_service.vector.models import IndexSchema, SparseVector, VectorHit


LICENSE = LicenseRecord("Apache-2.0", "a" * 64, "https://example.invalid/license")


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
