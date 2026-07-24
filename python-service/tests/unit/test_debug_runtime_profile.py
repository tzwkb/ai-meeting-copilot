from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from copilot_service.config import RuntimeProfileError, load_debug_runtime_profile
from copilot_service.debug_runtime import verify_debug_source_artifacts
from copilot_service.knowledge.sparse import SPARSE_MODEL_ID
from copilot_service.models.manifest import ManifestError
from copilot_service.runtime_factory import DebugSourceRuntimeComponentFactory


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _file_entry(root: Path, relative: str, contents: bytes) -> dict[str, object]:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contents)
    return {"path": relative, "size": len(contents), "sha256": _sha256(path)}


def _whisper_runtime_recipe_sha256(source_revision: str) -> str:
    recipe = {
        "cmake_generator": "Ninja",
        "CMAKE_BUILD_TYPE": "Release",
        "CMAKE_OSX_ARCHITECTURES": "arm64",
        "CMAKE_OSX_DEPLOYMENT_TARGET": "14.2",
        "BUILD_SHARED_LIBS": True,
        "GGML_METAL": True,
        "WHISPER_COREML": False,
        "WHISPER_COREML_ALLOW_FALLBACK": False,
        "WHISPER_BUILD_EXAMPLES": False,
        "WHISPER_BUILD_TESTS": False,
        "bridge_sampling_strategy": "beam_search",
        "bridge_beam_size": 5,
        "bridge_no_context": True,
        "bridge_single_segment": True,
        "bridge_initial_prompt_schema": "knowledge-terminology-v1",
        "source_revision": source_revision,
    }
    return hashlib.sha256(
        json.dumps(
            recipe,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()


def _write_debug_tree(root: Path) -> Path:
    asr_model = root / "artifacts/asr/model"
    asr_model_files = [
        _file_entry(
            asr_model / "extracted",
            "whisper-model/ggml-large-v3-turbo.bin",
            b"weights",
        ),
    ]
    asr_model_manifest = asr_model / "artifact-manifest.json"
    asr_model_manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "artifact": {
                    "logical_artifact_id": "whisper-large-v3-turbo-f16",
                    "provenance_type": "model_data",
                    "source_revision": "a" * 40,
                    "files": asr_model_files,
                },
            }
        ),
        encoding="utf-8",
    )

    asr_runtime = root / "artifacts/asr/runtime"
    runtime_files = [
        _file_entry(
            asr_runtime / "extracted",
            "whisper-runtime/libamc_whisper_bridge.dylib",
            b"bridge",
        ),
        _file_entry(
            asr_runtime / "extracted",
            "whisper-runtime/libggml-metal.dylib",
            b"metal",
        ),
        _file_entry(
            asr_runtime / "extracted",
            "whisper-runtime/libwhisper.dylib",
            b"whisper",
        ),
    ]
    asr_runtime_manifest = asr_runtime / "artifact-manifest.json"
    asr_runtime_manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "artifact": {
                    "logical_artifact_id": "whisper-cpp-runtime",
                    "provenance_type": "runtime_code",
                    "source_revision": "b" * 40,
                    "export_recipe_sha256": _whisper_runtime_recipe_sha256("b" * 40),
                    "files": runtime_files,
                },
            }
        ),
        encoding="utf-8",
    )

    embedding = root / "artifacts/embedding/e5"
    embedding_files = [
        _file_entry(embedding / "files", "model.onnx", b"onnx"),
        _file_entry(embedding / "files", "tokenizer.json", b"tokenizer"),
    ]
    embedding_manifest = embedding / "artifact-manifest.json"
    embedding_manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "logical_artifact_id": "embedding-e5-model",
                "provenance_type": "model_data",
                "model_id": "intfloat/multilingual-e5-small",
                "source_revision": "c" * 40,
                "tokenizer_revision": "d" * 40,
                "dimension": 384,
                "chunk_schema_id": "e" * 64,
                "onnx_path": "model.onnx",
                "tokenizer_path": "tokenizer.json",
                "files": embedding_files,
            }
        ),
        encoding="utf-8",
    )

    config = root / "config/debug-runtime-profile.json"
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "validation_status": "provisional_unvalidated",
                "usage_scope": "debug_source_only",
                "profile": {
                    "schema_version": 1,
                    "protocol_version": 1,
                    "asr": {
                        "provider": "whisper-cpp",
                        "model_id": "whisper-large-v3-turbo",
                        "revision": "a" * 40,
                        "runtime_variant": "metal",
                        "first_usable_partial_p95_ms": None,
                        "endpoint_silence_ms": 275,
                        "minimum_speech_ms": 200,
                        "confidence_threshold": 0.0,
                        "reset_policy": "generation-scoped",
                    },
                    "embedding": {
                        "provider": "e5-onnx",
                        "model_id": "intfloat/multilingual-e5-small",
                        "revision": "c" * 40,
                        "dense_dimension": 384,
                        "tokenizer_revision": "d" * 40,
                        "document_normalization_schema_id": "normalized-document-v1",
                        "chunk_schema_id": "e" * 64,
                        "sparse_encoder": SPARSE_MODEL_ID,
                        "sparse_schema_version": 1,
                        "evidence_threshold": 0.8,
                    },
                    "vector_store": {
                        "provider": "qdrant-client-local",
                        "index_schema_version": 1,
                    },
                },
                "artifacts": {
                    "asr_model_manifest": {
                        "path": "artifacts/asr/model/artifact-manifest.json",
                        "sha256": _sha256(asr_model_manifest),
                    },
                    "asr_runtime_manifest": {
                        "path": "artifacts/asr/runtime/artifact-manifest.json",
                        "sha256": _sha256(asr_runtime_manifest),
                        "source_revision": "b" * 40,
                    },
                    "embedding_model_manifest": {
                        "path": "artifacts/embedding/e5/artifact-manifest.json",
                        "sha256": _sha256(embedding_manifest),
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    return config


def test_debug_profile_is_explicitly_provisional_and_contains_no_fake_promotion(
    tmp_path: Path,
) -> None:
    config = _write_debug_tree(tmp_path)

    selected = load_debug_runtime_profile(config, project_root=tmp_path)

    assert selected.validation_status == "provisional_unvalidated"
    assert selected.usage_scope == "debug_source_only"
    assert selected.profile.asr.provider == "whisper-cpp"
    assert selected.profile.asr.runtime_variant == "metal"
    assert selected.profile.asr.first_usable_partial_p95_ms is None
    assert selected.profile.embedding.provider == "e5-onnx"
    assert selected.profile.vector_store.provider == "qdrant-client-local"
    raw = json.loads(config.read_text(encoding="utf-8"))
    assert "baseline_ids" not in raw["profile"]
    assert "selected_artifact_sha256" not in raw["profile"]
    assert "wheel_sha256" not in raw["artifacts"]["asr_runtime_manifest"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("validation_status", "final_validated"),
        ("usage_scope", "release"),
    ],
)
def test_debug_profile_rejects_nonprovisional_markers(
    tmp_path: Path,
    field: str,
    value: str,
) -> None:
    config = _write_debug_tree(tmp_path)
    raw = json.loads(config.read_text(encoding="utf-8"))
    raw[field] = value
    config.write_text(json.dumps(raw), encoding="utf-8")

    with pytest.raises(RuntimeProfileError, match="debug_runtime_profile_invalid"):
        load_debug_runtime_profile(config, project_root=tmp_path)


def test_debug_profile_rejects_artifact_path_escape(tmp_path: Path) -> None:
    config = _write_debug_tree(tmp_path)
    raw = json.loads(config.read_text(encoding="utf-8"))
    raw["artifacts"]["asr_model_manifest"]["path"] = "../outside.json"
    config.write_text(json.dumps(raw), encoding="utf-8")

    with pytest.raises(RuntimeProfileError, match="debug_runtime_profile_invalid"):
        load_debug_runtime_profile(config, project_root=tmp_path)


def test_debug_profile_rejects_symlinked_config_parent_without_project_root(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    config = _write_debug_tree(outside)
    launch_root = tmp_path / "launch-root"
    launch_root.mkdir()
    (launch_root / "config").symlink_to(config.parent, target_is_directory=True)

    with pytest.raises(RuntimeProfileError, match="debug_runtime_profile_invalid"):
        load_debug_runtime_profile(launch_root / "config" / config.name)


def test_debug_profile_allows_alias_above_the_repository_root(
    tmp_path: Path,
) -> None:
    real_parent = tmp_path / "real-parent"
    real_root = real_parent / "repository"
    config = _write_debug_tree(real_root)
    alias_parent = tmp_path / "alias-parent"
    alias_parent.symlink_to(real_parent, target_is_directory=True)
    alias_root = alias_parent / real_root.name
    alias_config = alias_root / "config" / config.name

    explicit = load_debug_runtime_profile(alias_config, project_root=alias_root)
    inferred = load_debug_runtime_profile(alias_config)

    assert explicit.repository_root == real_root.resolve()
    assert inferred.repository_root == real_root.resolve()


def test_debug_artifact_gate_verifies_selected_real_files_and_fails_closed(
    tmp_path: Path,
) -> None:
    selected = load_debug_runtime_profile(
        _write_debug_tree(tmp_path), project_root=tmp_path
    )

    models, runtime = verify_debug_source_artifacts(selected)

    asr_model = models.by_role("asr_model")
    asr_runtime = runtime.by_role("asr_runtime")
    assert len(asr_model) == 1
    assert len(models.by_role("embedding_model")) == 1
    assert len(asr_runtime) == 1
    assert asr_model[0].logical_id == "whisper-large-v3-turbo-f16"
    assert [file.runtime_roles for file in asr_model[0].files] == [
        ("asr_weights",)
    ]
    assert asr_runtime[0].logical_id == "whisper-cpp-runtime"
    assert {file.runtime_roles for file in asr_runtime[0].files} == {
        ("asr_runtime_file",)
    }

    tokenizer = tmp_path / "artifacts/embedding/e5/files/tokenizer.json"
    tokenizer.write_bytes(b"tampered")
    with pytest.raises(ManifestError, match="debug_artifact_mismatch"):
        verify_debug_source_artifacts(selected)


def test_debug_artifact_gate_rejects_symlinked_manifest_parent(
    tmp_path: Path,
) -> None:
    selected = load_debug_runtime_profile(
        _write_debug_tree(tmp_path), project_root=tmp_path
    )
    runtime_parent = tmp_path / "artifacts/asr/runtime"
    real_runtime_parent = tmp_path / "artifacts/asr/real-runtime"
    runtime_parent.rename(real_runtime_parent)
    runtime_parent.symlink_to(real_runtime_parent, target_is_directory=True)

    with pytest.raises(ManifestError, match="debug_artifact_mismatch"):
        verify_debug_source_artifacts(selected)


def test_debug_artifact_gate_rejects_self_consistent_manifest_rewrite(
    tmp_path: Path,
) -> None:
    config = _write_debug_tree(tmp_path)
    manifest = tmp_path / "artifacts/asr/runtime/artifact-manifest.json"
    rewritten = json.loads(manifest.read_text(encoding="utf-8"))
    rewritten["artifact"]["source_revision"] = "f" * 40
    rewritten["artifact"]["export_recipe_sha256"] = _whisper_runtime_recipe_sha256(
        "f" * 40
    )
    manifest.write_text(json.dumps(rewritten), encoding="utf-8")
    raw = json.loads(config.read_text(encoding="utf-8"))
    raw["artifacts"]["asr_runtime_manifest"]["sha256"] = _sha256(manifest)
    config.write_text(json.dumps(raw), encoding="utf-8")
    selected = load_debug_runtime_profile(config, project_root=tmp_path)

    with pytest.raises(ManifestError, match="debug_artifact_mismatch"):
        verify_debug_source_artifacts(selected)


def test_debug_artifact_gate_rejects_non_metal_runtime_recipe(
    tmp_path: Path,
) -> None:
    config = _write_debug_tree(tmp_path)
    manifest = tmp_path / "artifacts/asr/runtime/artifact-manifest.json"
    rewritten = json.loads(manifest.read_text(encoding="utf-8"))
    rewritten["artifact"]["export_recipe_sha256"] = "f" * 64
    manifest.write_text(json.dumps(rewritten), encoding="utf-8")
    raw = json.loads(config.read_text(encoding="utf-8"))
    raw["artifacts"]["asr_runtime_manifest"]["sha256"] = _sha256(manifest)
    config.write_text(json.dumps(raw), encoding="utf-8")
    selected = load_debug_runtime_profile(config, project_root=tmp_path)

    with pytest.raises(ManifestError, match="debug_artifact_mismatch"):
        verify_debug_source_artifacts(selected)


def test_debug_artifact_gate_rejects_unlisted_files(tmp_path: Path) -> None:
    selected = load_debug_runtime_profile(
        _write_debug_tree(tmp_path), project_root=tmp_path
    )
    extra = tmp_path / "artifacts/asr/runtime/extracted/whisper-runtime/extra.dylib"
    extra.parent.mkdir(exist_ok=True)
    extra.write_bytes(b"unlisted")

    with pytest.raises(ManifestError, match="debug_artifact_mismatch"):
        verify_debug_source_artifacts(selected)


def test_debug_artifact_gate_rejects_runtime_non_dylib_role(tmp_path: Path) -> None:
    config = _write_debug_tree(tmp_path)
    manifest = tmp_path / "artifacts/asr/runtime/artifact-manifest.json"
    rewritten = json.loads(manifest.read_text(encoding="utf-8"))
    rewritten["artifact"]["files"].append(
        _file_entry(
            manifest.parent / "extracted",
            "whisper-runtime/README.txt",
            b"unexpected",
        )
    )
    manifest.write_text(json.dumps(rewritten), encoding="utf-8")
    raw = json.loads(config.read_text(encoding="utf-8"))
    raw["artifacts"]["asr_runtime_manifest"]["sha256"] = _sha256(manifest)
    config.write_text(json.dumps(raw), encoding="utf-8")
    selected = load_debug_runtime_profile(config, project_root=tmp_path)

    with pytest.raises(ManifestError, match="debug_artifact_mismatch"):
        verify_debug_source_artifacts(selected)


def test_debug_factory_revalidates_artifacts_when_runtime_is_configured(
    tmp_path: Path,
) -> None:
    selected = load_debug_runtime_profile(
        _write_debug_tree(tmp_path), project_root=tmp_path
    )
    factory = DebugSourceRuntimeComponentFactory(selected)
    tokenizer = tmp_path / "artifacts/embedding/e5/files/tokenizer.json"
    tokenizer.write_bytes(b"changed-after-ready")

    assert factory._artifact_loader is not None
    with pytest.raises(ManifestError, match="debug_artifact_mismatch"):
        factory._artifact_loader(None)  # type: ignore[arg-type]


def test_committed_debug_profile_names_only_the_provisional_real_stack() -> None:
    root = Path(__file__).resolve().parents[3]
    selected = load_debug_runtime_profile(
        root / "config/debug-runtime-profile.json",
        project_root=root,
    )

    assert selected.validation_status == "provisional_unvalidated"
    assert (
        selected.profile.asr.provider,
        selected.profile.asr.runtime_variant,
        selected.profile.embedding.provider,
        selected.profile.vector_store.provider,
    ) == ("whisper-cpp", "metal", "e5-onnx", "qdrant-client-local")
    assert selected.profile.embedding.sparse_encoder == SPARSE_MODEL_ID
    assert selected.profile.embedding.evidence_threshold == 0.8
    assert selected.profile.asr.endpoint_silence_ms == 500
