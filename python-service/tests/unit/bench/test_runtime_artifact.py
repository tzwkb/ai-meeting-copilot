from __future__ import annotations

import hashlib
import zipfile
from dataclasses import replace

import pytest

from copilot_service.bench.runtime_artifact import (
    LicenseRecord,
    MachOAudit,
    RuntimeDistribution,
    build_vector_store_artifact,
)


LICENSE = LicenseRecord("Apache-2.0", "a" * 64, "https://example.invalid/license")


def runtime_distribution(tmp_path) -> RuntimeDistribution:
    root = tmp_path / "runtime"
    root.mkdir()
    (root / "qdrant_client.py").write_text("VERSION = '1'\n", encoding="utf-8")
    archive = tmp_path / "qdrant_client-1.18.0-py3-none-any.whl"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.write(root / "qdrant_client.py", "qdrant_client.py")
    wheel_hash = hashlib.sha256(archive.read_bytes()).hexdigest()
    return RuntimeDistribution(
        distribution_name="qdrant-client",
        distribution_version="1.18.0",
        logical_artifact_id="qdrant-client-wheel",
        source_revision="1.18.0",
        export_recipe_sha256="b" * 64,
        archive_path=archive,
        extracted_root=root,
        license=LICENSE,
        wheel_sha256=(wheel_hash,),
        macho_audits=(),
    )


def native_distribution(tmp_path, *, audits: tuple[MachOAudit, ...]) -> RuntimeDistribution:
    root = tmp_path / "native-runtime"
    root.mkdir()
    native = root / "qdrant_native"
    native.write_bytes(b"\xcf\xfa\xed\xfe" + b"runtime")
    archive = tmp_path / "qdrant_native-0.7.2-cp310-abi3-macosx_11_0_arm64.whl"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.write(native, native.name)
    return RuntimeDistribution(
        distribution_name="qdrant-native",
        distribution_version="0.7.2",
        logical_artifact_id="qdrant-native-wheel",
        source_revision="0.7.2",
        export_recipe_sha256="d" * 64,
        archive_path=archive,
        extracted_root=root,
        license=LICENSE,
        wheel_sha256=(hashlib.sha256(archive.read_bytes()).hexdigest(),),
        macho_audits=audits,
    )


def repository_with_adapter(tmp_path):
    repository = tmp_path / "repo"
    adapter = repository / "adapter.py"
    adapter.parent.mkdir(parents=True)
    adapter.write_text("pass\n", encoding="utf-8")
    return repository


def lock_path(tmp_path, *distributions: RuntimeDistribution):
    path = tmp_path / "uv.lock"
    packages = ["version = 1"]
    for distribution in distributions:
        wheel_hash = hashlib.sha256(distribution.archive_path.read_bytes()).hexdigest()
        filename = distribution.archive_path.name
        packages.extend(
            [
                "[[package]]",
                f'name = "{distribution.distribution_name}"',
                f'version = "{distribution.distribution_version}"',
                "wheels = [",
                f'  {{ url = "https://example.invalid/{filename}", hash = "sha256:{wheel_hash}" }},',
                "]",
            ]
        )
    path.write_text("\n".join(packages) + "\n", encoding="utf-8")
    return path


def test_local_artifact_keeps_project_source_separate_from_distribution(tmp_path) -> None:
    repository = tmp_path / "repo"
    adapter = repository / "python-service/src/copilot_service/vector/qdrant_local.py"
    adapter.parent.mkdir(parents=True)
    adapter.write_text("class Local: pass\n", encoding="utf-8")
    distribution = runtime_distribution(tmp_path)
    manifest, inputs = build_vector_store_artifact(
        provider="qdrant_local",
        repository_root=repository,
        candidate_root=tmp_path / "candidate",
        source_revision="0123456789abcdef",
        adapter_source_paths=("python-service/src/copilot_service/vector/qdrant_local.py",),
        project_license=LICENSE,
        runtime_distributions=(distribution,),
        lock_path=lock_path(tmp_path, distribution),
    )
    source = manifest["artifacts"][0]
    assert source["provenance_type"] == "bundled_project_source"
    assert "distribution_zip" not in source
    assert set(inputs) == {"vector-store-qdrant_local-source", "qdrant-client-wheel"}


def test_runtime_artifact_rejects_missing_locked_wheel_hash(tmp_path) -> None:
    repository = repository_with_adapter(tmp_path)
    distribution = replace(runtime_distribution(tmp_path), wheel_sha256=())
    with pytest.raises(ValueError, match="selected wheel hash"):
        build_vector_store_artifact(
            provider="qdrant_local",
            repository_root=repository,
            candidate_root=tmp_path / "candidate",
            source_revision="deadbeef",
            adapter_source_paths=("adapter.py",),
            project_license=LICENSE,
            runtime_distributions=(distribution,),
            lock_path=lock_path(tmp_path, distribution),
        )


def test_runtime_artifact_rejects_adapter_source_drift(tmp_path) -> None:
    repository = tmp_path / "repo"
    repository.mkdir()
    distribution = runtime_distribution(tmp_path)
    with pytest.raises(ValueError, match="missing"):
        build_vector_store_artifact(
            provider="qdrant_local",
            repository_root=repository,
            candidate_root=tmp_path / "candidate",
            source_revision="deadbeef",
            adapter_source_paths=("missing.py",),
            project_license=LICENSE,
            runtime_distributions=(distribution,),
            lock_path=lock_path(tmp_path, distribution),
        )


def test_runtime_artifact_requires_audit_for_extensionless_macho(tmp_path) -> None:
    repository = repository_with_adapter(tmp_path)
    distribution = native_distribution(tmp_path, audits=())
    with pytest.raises(ValueError, match="exact Mach-O audit coverage"):
        build_vector_store_artifact(
            provider="qdrant_edge",
            repository_root=repository,
            candidate_root=tmp_path / "candidate",
            source_revision="deadbeef",
            adapter_source_paths=("adapter.py",),
            project_license=LICENSE,
            runtime_distributions=(distribution,),
            lock_path=lock_path(tmp_path, distribution),
        )


@pytest.mark.parametrize(
    ("architecture", "minos", "sha256", "message"),
    [
        ("x86_64", "14.2", None, "architecture or hash"),
        ("arm64", "14.3", None, "deployment target"),
        ("arm64", "14.2", "f" * 64, "architecture or hash"),
    ],
)
def test_runtime_artifact_rejects_forged_or_incompatible_macho_audit(
    tmp_path, architecture, minos, sha256, message
) -> None:
    repository = repository_with_adapter(tmp_path)
    native_bytes = b"\xcf\xfa\xed\xfe" + b"runtime"
    audit = MachOAudit(
        path="qdrant_native",
        architecture=architecture,
        minos=minos,
        sha256=sha256 or hashlib.sha256(native_bytes).hexdigest(),
    )
    distribution = native_distribution(tmp_path, audits=(audit,))
    with pytest.raises(ValueError, match=message):
        build_vector_store_artifact(
            provider="qdrant_edge",
            repository_root=repository,
            candidate_root=tmp_path / "candidate",
            source_revision="deadbeef",
            adapter_source_paths=("adapter.py",),
            project_license=LICENSE,
            runtime_distributions=(distribution,),
            lock_path=lock_path(tmp_path, distribution),
        )


def test_vector_store_artifact_cannot_include_model_data(tmp_path) -> None:
    repository = repository_with_adapter(tmp_path)
    distribution = runtime_distribution(tmp_path)
    manifest, _ = build_vector_store_artifact(
        provider="qdrant_local",
        repository_root=repository,
        candidate_root=tmp_path / "candidate",
        source_revision="deadbeef",
        adapter_source_paths=("adapter.py",),
        project_license=LICENSE,
        runtime_distributions=(distribution,),
        lock_path=lock_path(tmp_path, distribution),
    )
    assert {artifact["provenance_type"] for artifact in manifest["artifacts"]} == {
        "bundled_project_source",
        "runtime_code",
    }
