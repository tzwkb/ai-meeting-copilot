import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from copilot_service.bench import asr as asr_module
from copilot_service.bench.asr import (
    build_selected_artifact,
    load_artifact_manifest,
    prepare_candidates,
)


def _artifact(
    root: Path,
    relative: str,
    *,
    artifact_id: str,
    role: str,
    member: str,
    content: bytes,
    revision: str = "a" * 40,
) -> Path:
    directory = root / relative
    extracted = directory / "extracted"
    target = extracted / member
    target.parent.mkdir(parents=True)
    target.write_bytes(content)
    archive = directory / "distribution.zip"
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr(member, content)
    file_hash = hashlib.sha256(content).hexdigest()
    archive_hash = hashlib.sha256(archive.read_bytes()).hexdigest()
    manifest = {
        "schema_version": 1,
        "artifact": {
            "provenance_type": role,
            "logical_artifact_id": artifact_id,
            "source_revision": revision,
            "export_recipe_sha256": "b" * 64,
            "distribution_zip": {"size": archive.stat().st_size, "sha256": archive_hash},
            "files": [{"path": member, "size": len(content), "sha256": file_hash}],
            "license": {
                "id": "MIT" if role == "runtime_code" else "model-license",
                "text_sha256": "c" * 64,
                "url": "https://example.invalid/license",
            },
        },
        "macho_audit": (
            [{"path": member, "architectures": ["arm64"], "minos": "14.2"}]
            if role == "runtime_code"
            else []
        ),
    }
    (directory / "artifact-manifest.json").write_text(json.dumps(manifest))
    return directory


def _sherpa_model_artifact(root: Path, variant: str) -> Path:
    directory = root / f"sherpa-zipformer/models/{variant}"
    extracted = directory / "extracted"
    directory.mkdir(parents=True)
    members = {
        "sherpa/encoder.onnx": b"encoder",
        "sherpa/decoder.onnx": b"decoder",
        "sherpa/joiner.onnx": b"joiner",
        "sherpa/tokens.txt": b"tokens",
    }
    files = []
    archive = directory / "distribution.zip"
    with zipfile.ZipFile(archive, "w") as output:
        for member, content in members.items():
            target = extracted / member
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            output.writestr(member, content)
            files.append(
                {
                    "path": member,
                    "size": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                }
            )
    manifest = {
        "schema_version": 1,
        "artifact": {
            "provenance_type": "model_data",
            "logical_artifact_id": f"sherpa-zipformer-{variant}",
            "source_revision": "a" * 40,
            "export_recipe_sha256": "b" * 64,
            "distribution_zip": {
                "size": archive.stat().st_size,
                "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            },
            "files": files,
            "license": {
                "id": "Apache-2.0",
                "text_sha256": "c" * 64,
                "url": "https://example.invalid/license",
            },
        },
        "macho_audit": [],
    }
    (directory / "artifact-manifest.json").write_text(json.dumps(manifest))
    return directory


def test_artifact_manifest_rejects_mixed_runtime_and_model_members(tmp_path: Path) -> None:
    directory = _artifact(
        tmp_path,
        "mixed",
        artifact_id="mixed",
        role="runtime_code",
        member="models/model.onnx",
        content=b"model",
    )
    with pytest.raises(ValueError, match="runtime_code.*model"):
        load_artifact_manifest(directory)


def test_model_artifact_rejects_native_library_member(tmp_path: Path) -> None:
    directory = _artifact(
        tmp_path,
        "model-native",
        artifact_id="model-native",
        role="model_data",
        member="model/libhidden.dylib",
        content=b"native",
    )
    with pytest.raises(ValueError, match="model_data"):
        load_artifact_manifest(directory)


@pytest.mark.parametrize("mutation", ["missing", "forged"])
def test_runtime_artifact_requires_exact_macho_audit(tmp_path: Path, mutation: str) -> None:
    directory = _artifact(
        tmp_path,
        "runtime",
        artifact_id="runtime",
        role="runtime_code",
        member="runtime/libnative.dylib",
        content=b"runtime",
    )
    manifest_path = directory / "artifact-manifest.json"
    manifest = json.loads(manifest_path.read_text())
    if mutation == "missing":
        manifest["macho_audit"] = []
    else:
        manifest["macho_audit"][0]["path"] = "runtime/forged.dylib"
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="audit"):
        load_artifact_manifest(directory)


def test_build_selected_artifact_keeps_complete_ordered_mapping_in_memory(
    tmp_path: Path,
) -> None:
    runtime = _artifact(
        tmp_path,
        "runtime",
        artifact_id="whisper-runtime",
        role="runtime_code",
        member="whisper/libwhisper.dylib",
        content=b"runtime",
    )
    model = _artifact(
        tmp_path,
        "model",
        artifact_id="whisper-q5",
        role="model_data",
        member="whisper/ggml-model-q5_0.bin",
        content=b"weights",
    )
    selected, inputs = build_selected_artifact([runtime, model])
    assert [entry["logical_artifact_id"] for entry in selected["artifacts"]] == [
        "whisper-runtime",
        "whisper-q5",
    ]
    assert list(inputs) == ["whisper-runtime", "whisper-q5"]
    serialized = json.dumps(selected)
    assert str(runtime) not in serialized
    assert str(model) not in serialized


def test_build_selected_artifact_rejects_duplicate_members_across_artifacts(
    tmp_path: Path,
) -> None:
    first = _artifact(
        tmp_path,
        "first",
        artifact_id="first",
        role="model_data",
        member="shared/config.json",
        content=b"first",
    )
    second = _artifact(
        tmp_path,
        "second",
        artifact_id="second",
        role="model_data",
        member="shared/config.json",
        content=b"second",
    )
    with pytest.raises(ValueError, match="duplicate selected member"):
        build_selected_artifact([first, second])


def test_prepare_candidates_requires_exact_coreml_attestation_binding(tmp_path: Path) -> None:
    _artifact(
        tmp_path,
        "whisper-cpp/runtime/libwhisper",
        artifact_id="whisper-runtime",
        role="runtime_code",
        member="whisper/libamc_whisper_bridge.dylib",
        content=b"runtime",
    )
    _artifact(
        tmp_path,
        "whisper-cpp/models/q5_0",
        artifact_id="whisper-q5",
        role="model_data",
        member="whisper/ggml-model-q5_0.bin",
        content=b"weights",
    )
    encoder = _artifact(
        tmp_path,
        "whisper-coreml/encoder",
        artifact_id="whisper-coreml-encoder",
        role="model_data",
        member="whisper-coreml/encoder.mlmodelc/model.mil",
        content=b"coreml",
    )
    encoder_manifest = json.loads((encoder / "artifact-manifest.json").read_text())
    distribution_hash = encoder_manifest["artifact"]["distribution_zip"]["sha256"]
    attestation = {
        "schema_version": 1,
        "os": "macOS",
        "os_version": "14.2.1",
        "os_build": "23C71",
        "input_artifact_sha256": distribution_hash,
        "compile_status": "passed",
        "load_status": "passed",
        "inference_status": "passed",
        "output_schema_sha256": "d" * 64,
    }
    attestation_path = tmp_path / "whisper-coreml/compatibility-14.2.json"
    attestation_path.write_text(json.dumps(attestation))
    output = tmp_path / "candidates"
    prepare_candidates(tmp_path, output)
    coreml = json.loads((output / "whisper-coreml.json").read_text())
    assert coreml["compatibility_attestation"]["input_artifact_sha256"] == distribution_hash
    attestation["input_artifact_sha256"] = "0" * 64
    attestation_path.write_text(json.dumps(attestation))
    with pytest.raises(ValueError, match="attestation artifact hash"):
        prepare_candidates(tmp_path, tmp_path / "rejected")


def test_prepare_sherpa_candidate_uses_production_provider_identity(tmp_path: Path) -> None:
    _artifact(
        tmp_path,
        "whisper-cpp/runtime/libwhisper",
        artifact_id="whisper-runtime",
        role="runtime_code",
        member="whisper/libamc_whisper_bridge.dylib",
        content=b"runtime",
    )
    _artifact(
        tmp_path,
        "whisper-cpp/models/q5_0",
        artifact_id="whisper-q5",
        role="model_data",
        member="whisper/ggml-large-v3-turbo-q5_0.bin",
        content=b"weights",
    )
    _artifact(
        tmp_path,
        "sherpa-zipformer/runtime",
        artifact_id="sherpa-runtime",
        role="runtime_code",
        member="runtime/sherpa.dylib",
        content=b"runtime",
    )
    _sherpa_model_artifact(tmp_path, "fp32")

    output = tmp_path / "candidates"
    prepare_candidates(tmp_path, output)

    candidate = json.loads((output / "sherpa-fp32.json").read_text())
    assert candidate["name"] == "sherpa-fp32"
    assert candidate["provider"] == "sherpa-onnx"
    loaded, _, _ = asr_module._load_candidate(output / "sherpa-fp32.json")
    assert loaded["provider"] == "sherpa-onnx"
