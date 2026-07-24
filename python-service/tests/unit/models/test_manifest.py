import copy
import hashlib
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from copilot_service.bench.artifacts import artifact_manifest_sha256
from copilot_service.config import RuntimeProfile
from copilot_service.models import manifest as manifest_module
from copilot_service.models.manifest import (
    ManifestError,
    safely_extract_verified_zip,
    validate_release_manifest,
    validate_release_set,
    verify_bundled_runtime_set,
    verify_installed_model_set,
)


HASH_A = "a" * 64
HASH_B = "b" * 64
HASH_C = "c" * 64
LICENSE = {
    "id": "Apache-2.0",
    "text_sha256": HASH_A,
    "url": "https://licenses.example/Apache-2.0.txt",
}


def _phase_download(
    role: str,
    logical_id: str,
    path: str,
    *,
    revision: str | None = None,
    license_value: dict[str, str] | None = None,
) -> dict[str, Any]:
    distribution_hash = hashlib.sha256(logical_id.encode("utf-8")).hexdigest()
    return {
        "provenance_type": role,
        "logical_artifact_id": logical_id,
        "source_revision": revision or f"{logical_id}-revision-1",
        "export_recipe_sha256": HASH_B,
        "distribution_zip": {"size": 100, "sha256": distribution_hash},
        "files": [{"path": path, "size": 4, "sha256": HASH_A}],
        "license": license_value or LICENSE,
    }


def _phase_source(logical_id: str, path: str) -> dict[str, Any]:
    return {
        "provenance_type": "bundled_project_source",
        "logical_component_id": logical_id,
        "source_revision": f"{logical_id}-revision-1",
        "source_paths": [{"path": path, "sha256": HASH_A}],
        "license": LICENSE,
    }


def _selected(*artifacts: dict[str, Any]) -> dict[str, Any]:
    members: list[dict[str, Any]] = []
    for artifact in artifacts:
        role = artifact["provenance_type"]
        logical_id = artifact.get("logical_artifact_id", artifact.get("logical_component_id"))
        if role == "bundled_project_source":
            members.extend(
                {
                    "path": source["path"],
                    "sha256": source["sha256"],
                    "provenance_type": role,
                    "artifact_id": logical_id,
                }
                for source in artifact["source_paths"]
            )
        else:
            members.extend(
                {
                    **file,
                    "provenance_type": role,
                    "artifact_id": logical_id,
                    "distribution_zip_sha256": artifact["distribution_zip"]["sha256"],
                }
                for file in artifact["files"]
            )
    return {
        "schema_version": 1,
        "artifacts": list(artifacts),
        "selected_members": members,
        "trusted_inventory_sha256": HASH_B,
    }


def _runtime_profile(selected_hashes: dict[str, str]) -> RuntimeProfile:
    return RuntimeProfile.model_validate(
        {
            "schema_version": 1,
            "protocol_version": 1,
            "asr": {
                "provider": "whisper-cpp",
                "model_id": "asr-model",
                "revision": "asr-revision-1",
                "runtime_variant": "metal",
                "first_usable_partial_p95_ms": 100.0,
                "endpoint_silence_ms": 250,
                "minimum_speech_ms": 200,
                "confidence_threshold": 0.7,
                "reset_policy": "discard_pending",
            },
            "embedding": {
                "provider": "e5-onnx",
                "model_id": "embedding-model",
                "revision": "embedding-revision-1",
                "dense_dimension": 384,
                "tokenizer_revision": "tokenizer-revision-1",
                "document_normalization_schema_id": "normalized-document-v1",
                "chunk_schema_id": "chunk-v1",
                "sparse_encoder": "bm25",
                "sparse_schema_version": 1,
                "evidence_threshold": 0.75,
            },
            "vector_store": {
                "provider": "qdrant-client-local",
                "index_schema_version": 1,
            },
            "baseline_ids": {
                "asr": "1" * 12,
                "retrieval": "2" * 12,
                "vector-store": "3" * 12,
            },
            "selected_artifact_sha256": selected_hashes,
            "trusted_inventory_sha256": {
                "asr": HASH_B,
                "retrieval": HASH_B,
                "vector-store": HASH_B,
            },
        }
    )


def _write_selected_baselines(
    root: Path,
    *,
    conflicting_shared: bool = False,
) -> tuple[RuntimeProfile, dict[str, dict[str, str]]]:
    shared_asr = _phase_download("runtime_code", "shared-runtime", "shared/runtime.dylib")
    shared_retrieval = copy.deepcopy(shared_asr)
    if conflicting_shared:
        shared_retrieval["source_revision"] = "different-revision-1"
    selected = {
        "asr": _selected(
            _phase_download("model_data", "asr-model", "asr/model.bin"),
            shared_asr,
        ),
        "retrieval": _selected(
            _phase_download("model_data", "embedding-model", "embedding/model.onnx"),
            shared_retrieval,
        ),
        "vector-store": _selected(
            _phase_download("runtime_code", "vector-runtime", "vector/backend.dylib"),
            _phase_source("vector-adapter", "python-service/src/vector_adapter.py"),
        ),
    }
    stage_ids = {"asr": "1" * 12, "retrieval": "2" * 12, "vector-store": "3" * 12}
    hashes: dict[str, str] = {}
    for stage, value in selected.items():
        baseline = root / stage_ids[stage]
        baseline.mkdir(parents=True)
        (baseline / "selected-artifact.json").write_text(json.dumps(value), encoding="utf-8")
        hashes[stage] = artifact_manifest_sha256(value)
    stale = root / ("9" * 12)
    stale.mkdir()
    stale_selected = _selected(_phase_download("model_data", "stale-model", "stale.bin"))
    (stale / "selected-artifact.json").write_text(
        json.dumps(stale_selected),
        encoding="utf-8",
    )
    profile = _runtime_profile(hashes)
    url_map = {
        "asr-model": {"url": "https://downloads.example/asr.zip", "destination": "asr"},
        "embedding-model": {
            "url": "https://downloads.example/embedding.zip",
            "destination": "embedding",
        },
        "shared-runtime": {
            "url": "https://downloads.example/shared.zip",
            "destination": "shared-runtime",
        },
        "vector-runtime": {
            "url": "https://downloads.example/vector.zip",
            "destination": "vector-runtime",
        },
    }
    return profile, url_map


def _release_artifact(
    logical_id: str,
    destination: str,
    *,
    role: str = "model_data",
    provider_role: str = "embedding_model",
    file_path: str = "model.onnx",
    file_hash: str = HASH_A,
    license_value: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "logical_artifact_id": logical_id,
        "provenance_type": role,
        "provider_roles": [provider_role],
        "source_revision": f"{logical_id}-revision-1",
        "artifact_metadata_sha256": HASH_B,
        "selected_artifact_sha256": HASH_C,
        "baseline_provenance": [{"stage": "retrieval", "baseline_id": "2" * 12}],
        "distribution_zip": {
            "url": f"https://downloads.example/{logical_id}.zip",
            "size": 100,
            "sha256": HASH_C,
        },
        "files": [
            {
                "path": file_path,
                "size": 4,
                "sha256": file_hash,
                "runtime_roles": [
                    "embedding_onnx" if file_path.endswith(".onnx") else "embedding_tokenizer"
                ],
            }
        ],
        "license": license_value or LICENSE,
        "destination": destination,
    }


def _release_manifest(manifest_type: str, artifacts: list[dict[str, Any]]) -> dict[str, Any]:
    value = {
        "schema_version": 1,
        "manifest_type": manifest_type,
        "runtime_profile_sha256": HASH_A,
        "artifact_set_sha256": "0" * 64,
        "artifacts": sorted(artifacts, key=lambda item: item["logical_artifact_id"]),
    }
    value["artifact_set_sha256"] = manifest_module._artifact_set_hash(value)
    return value


def _source_manifest(license_value: dict[str, str] | None = None) -> dict[str, Any]:
    value = {
        "schema_version": 1,
        "manifest_type": "bundled_project_source",
        "runtime_profile_sha256": HASH_A,
        "artifact_set_sha256": "0" * 64,
        "artifacts": [
            {
                "logical_component_id": "vector-adapter",
                "provenance_type": "bundled_project_source",
                "provider_roles": ["vector_provider_source"],
                "source_revision": "vector-adapter-revision-1",
                "artifact_metadata_sha256": HASH_B,
                "selected_artifact_sha256": HASH_C,
                "baseline_provenance": [
                    {"stage": "vector-store", "baseline_id": "3" * 12}
                ],
                "source_paths": [{"path": "src/vector_adapter.py", "sha256": HASH_A}],
                "license": license_value or LICENSE,
            }
        ],
    }
    value["artifact_set_sha256"] = manifest_module._artifact_set_hash(value)
    return value


def test_build_uses_only_profile_referenced_baselines_and_deduplicates_identity(
    tmp_path: Path,
) -> None:
    profile, url_map = _write_selected_baselines(tmp_path)

    runtime, model, source = manifest_module._build_release_manifests(
        profile=profile,
        baselines_root=tmp_path,
        url_map=url_map,
    )

    assert "stale-model" not in json.dumps((runtime, model, source))
    shared = next(item for item in runtime["artifacts"] if item["logical_artifact_id"] == "shared-runtime")
    assert shared["provider_roles"] == ["asr_runtime", "embedding_runtime"]
    assert len(shared["baseline_provenance"]) == 2
    assert len(shared["selected_artifact_sha256"]) == 2


def test_conflicting_duplicate_logical_artifact_is_rejected(tmp_path: Path) -> None:
    profile, url_map = _write_selected_baselines(tmp_path, conflicting_shared=True)
    with pytest.raises(ManifestError, match="artifact_identity_conflict"):
        manifest_module._build_release_manifests(
            profile=profile,
            baselines_root=tmp_path,
            url_map=url_map,
        )


def test_model_layout_exposes_verified_onnx_and_tokenizer_paths(tmp_path: Path) -> None:
    onnx = b"onnx"
    tokenizer = b"vocab"
    artifacts = [
        _release_artifact(
            "embedding-onnx",
            "embedding/onnx",
            file_hash=hashlib.sha256(onnx).hexdigest(),
        ),
        _release_artifact(
            "embedding-tokenizer",
            "embedding/tokenizer",
            file_path="tokenizer.json",
            file_hash=hashlib.sha256(tokenizer).hexdigest(),
        ),
    ]
    artifacts[0]["files"][0]["size"] = len(onnx)
    artifacts[1]["files"][0]["size"] = len(tokenizer)
    manifest = _release_manifest("model_data", artifacts)
    (tmp_path / "embedding/onnx").mkdir(parents=True)
    (tmp_path / "embedding/tokenizer").mkdir(parents=True)
    (tmp_path / "embedding/onnx/model.onnx").write_bytes(onnx)
    (tmp_path / "embedding/tokenizer/tokenizer.json").write_bytes(tokenizer)

    verified = verify_installed_model_set(manifest, tmp_path)

    embedding = verified.by_role("embedding_model")
    assert len(embedding) == 2
    assert {role for artifact in embedding for file in artifact.files for role in file.runtime_roles} == {
        "embedding_onnx",
        "embedding_tokenizer",
    }


def test_bundled_runtime_verifier_uses_dedicated_runtime_root(tmp_path: Path) -> None:
    content = b"edge"
    artifact = _release_artifact(
        "vector-runtime",
        "vector",
        role="runtime_code",
        provider_role="vector_runtime",
        file_path="edge.dylib",
        file_hash=hashlib.sha256(content).hexdigest(),
    )
    artifact["baseline_provenance"] = [
        {"stage": "vector-store", "baseline_id": "3" * 12}
    ]
    artifact["files"][0].update(size=len(content), runtime_roles=["vector_runtime_file"])
    manifest = _release_manifest("runtime_code", [artifact])
    runtime_root = tmp_path / "runtime"
    (runtime_root / "vector").mkdir(parents=True)
    (runtime_root / "vector/edge.dylib").write_bytes(content)
    (tmp_path / "unrelated-service-file").write_text("outside fixed root")

    verified = verify_bundled_runtime_set(manifest, runtime_root)

    assert verified.by_role("vector_runtime")[0].files[0].path.name == "edge.dylib"


def test_coreml_package_members_are_not_mislabeled_as_primary_asr_weights() -> None:
    assert (
        manifest_module._file_runtime_role(
            "asr_model",
            "encoder.mlmodelc/weights/weight.bin",
        )
        == "asr_coreml_asset"
    )
    assert manifest_module._file_runtime_role("asr_model", "ggml-model.bin") == "asr_weights"


@pytest.mark.parametrize("mutation", ["omission", "reorder", "hash"])
def test_artifact_set_hash_rejects_omission_reordering_or_file_drift(mutation: str) -> None:
    manifest = _release_manifest(
        "model_data",
        [_release_artifact("a", "a"), _release_artifact("b", "b")],
    )
    if mutation == "omission":
        manifest["artifacts"].pop()
    elif mutation == "reorder":
        manifest["artifacts"].reverse()
    else:
        manifest["artifacts"][0]["files"][0]["sha256"] = HASH_B
    with pytest.raises(ManifestError):
        validate_release_manifest(manifest, expected_type="model_data")


def test_license_id_is_globally_bound_to_one_hash_and_url() -> None:
    runtime_artifact = _release_artifact(
        "runtime",
        "runtime",
        role="runtime_code",
        provider_role="embedding_runtime",
        file_path="runtime.dylib",
    )
    runtime = _release_manifest("runtime_code", [runtime_artifact])
    model = _release_manifest("model_data", [_release_artifact("model", "model")])
    conflict = {**LICENSE, "text_sha256": HASH_B}
    source = _source_manifest(conflict)

    with pytest.raises(ManifestError, match="license_identity_conflict"):
        validate_release_set(
            runtime_manifest=runtime,
            model_manifest=model,
            source_manifest=source,
            runtime_profile_sha256=HASH_A,
        )


@pytest.mark.parametrize("destination", ["../outside", "/absolute", "a\\b"])
def test_destination_traversal_is_rejected(destination: str) -> None:
    manifest = _release_manifest(
        "model_data",
        [_release_artifact("model", destination)],
    )
    with pytest.raises(ManifestError):
        validate_release_manifest(manifest, expected_type="model_data")


def test_parent_child_destinations_are_rejected() -> None:
    manifest = _release_manifest(
        "model_data",
        [_release_artifact("a", "models"), _release_artifact("b", "models/child")],
    )
    with pytest.raises(ManifestError, match="artifact_destination_overlap"):
        validate_release_manifest(manifest, expected_type="model_data")


def test_source_lock_forbids_distribution_and_destination_fields() -> None:
    manifest = _source_manifest()
    manifest["artifacts"][0]["distribution_zip"] = {
        "url": "https://downloads.example/source.zip",
        "size": 1,
        "sha256": HASH_A,
    }
    manifest["artifacts"][0]["destination"] = "source"
    manifest["artifact_set_sha256"] = manifest_module._artifact_set_hash(manifest)
    with pytest.raises(ManifestError):
        validate_release_manifest(manifest, expected_type="bundled_project_source")


def test_safe_zip_extraction_rejects_parent_traversal(tmp_path: Path) -> None:
    archive = tmp_path / "unsafe.zip"
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("../outside", b"bad")
    with pytest.raises(ManifestError, match="artifact_archive_unsafe"):
        safely_extract_verified_zip(
            archive,
            tmp_path / "extract",
            expected_files={"safe": (4, HASH_A)},
        )
    assert not (tmp_path / "outside").exists()
