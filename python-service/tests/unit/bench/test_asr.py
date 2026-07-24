import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from copilot_service.bench import asr as asr_module
from copilot_service.bench.asr import (
    build_selected_artifact,
    load_artifact_manifest,
    load_provider_from_candidate,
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


def _whisper_runtime_artifact(root: Path, *, coreml: bool) -> Path:
    directory = _artifact(
        root,
        (
            "whisper-cpp/runtime/libwhisper-coreml"
            if coreml
            else "whisper-cpp/runtime/libwhisper"
        ),
        artifact_id=(
            "whisper-cpp-runtime-coreml" if coreml else "whisper-cpp-runtime"
        ),
        role="runtime_code",
        member="whisper/libamc_whisper_bridge.dylib",
        content=b"coreml-runtime" if coreml else b"metal-runtime",
    )
    manifest_path = directory / "artifact-manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["artifact"]["export_recipe_sha256"] = _whisper_recipe_hash(
        coreml=coreml,
        fallback=False,
    )
    manifest_path.write_text(json.dumps(manifest))
    return directory


def _whisper_recipe_hash(*, coreml: bool, fallback: bool) -> str:
    recipe = {
        "cmake_generator": "Ninja",
        "CMAKE_BUILD_TYPE": "Release",
        "CMAKE_OSX_ARCHITECTURES": "arm64",
        "CMAKE_OSX_DEPLOYMENT_TARGET": "14.2",
        "BUILD_SHARED_LIBS": True,
        "GGML_METAL": True,
        "WHISPER_COREML": coreml,
        "WHISPER_COREML_ALLOW_FALLBACK": fallback,
        "WHISPER_BUILD_EXAMPLES": False,
        "WHISPER_BUILD_TESTS": False,
        "bridge_sampling_strategy": "beam_search",
        "bridge_beam_size": 5,
        "bridge_no_context": True,
        "bridge_single_segment": True,
        "bridge_initial_prompt_schema": "knowledge-terminology-v1",
        "source_revision": "a" * 40,
    }
    return hashlib.sha256(
        json.dumps(
            recipe,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()


def _coreml_encoder(root: Path) -> tuple[Path, str]:
    encoder = _artifact(
        root,
        "whisper-coreml/encoder",
        artifact_id="whisper-coreml-encoder",
        role="model_data",
        member="whisper-coreml/encoder.mlmodelc/model.mil",
        content=b"coreml",
    )
    manifest = json.loads((encoder / "artifact-manifest.json").read_text())
    return encoder, manifest["artifact"]["distribution_zip"]["sha256"]


def _write_coreml_attestation(root: Path, artifact_hash: str) -> Path:
    attestation = {
        "schema_version": 1,
        "os": "macOS",
        "os_version": "14.2.1",
        "os_build": "23C71",
        "input_artifact_sha256": artifact_hash,
        "compile_status": "passed",
        "load_status": "passed",
        "inference_status": "passed",
        "output_schema_sha256": "d" * 64,
    }
    path = root / "whisper-coreml/compatibility-14.2.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(attestation))
    return path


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
    _whisper_runtime_artifact(tmp_path, coreml=False)
    _whisper_runtime_artifact(tmp_path, coreml=True)
    _artifact(
        tmp_path,
        "whisper-cpp/models/q5_0",
        artifact_id="whisper-q5",
        role="model_data",
        member="whisper/ggml-model-q5_0.bin",
        content=b"weights",
    )
    _, distribution_hash = _coreml_encoder(tmp_path)
    attestation_path = _write_coreml_attestation(tmp_path, distribution_hash)
    output = tmp_path / "candidates"
    prepare_candidates(tmp_path, output)
    metal = json.loads((output / "whisper-metal.json").read_text())
    coreml = json.loads((output / "whisper-coreml.json").read_text())
    assert metal["artifact_directories"] == [
        "whisper-cpp/runtime/libwhisper",
        "whisper-cpp/models/q5_0",
    ]
    assert coreml["artifact_directories"] == [
        "whisper-cpp/runtime/libwhisper-coreml",
        "whisper-cpp/models/q5_0",
        "whisper-coreml/encoder",
    ]
    assert coreml["compatibility_attestation"]["input_artifact_sha256"] == distribution_hash
    attestation = json.loads(attestation_path.read_text())
    attestation["input_artifact_sha256"] = "0" * 64
    attestation_path.write_text(json.dumps(attestation))
    with pytest.raises(ValueError, match="attestation artifact hash"):
        prepare_candidates(tmp_path, tmp_path / "rejected")


def test_prepare_metal_candidate_rejects_legacy_shared_fallback_recipe(
    tmp_path: Path,
) -> None:
    runtime = _whisper_runtime_artifact(tmp_path, coreml=False)
    manifest_path = runtime / "artifact-manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["artifact"]["export_recipe_sha256"] = _whisper_recipe_hash(
        coreml=True,
        fallback=True,
    )
    manifest_path.write_text(json.dumps(manifest))
    _artifact(
        tmp_path,
        "whisper-cpp/models/q5_0",
        artifact_id="whisper-q5",
        role="model_data",
        member="whisper/ggml-model-q5_0.bin",
        content=b"weights",
    )

    with pytest.raises(ValueError, match="whisper runtime artifact recipe"):
        prepare_candidates(tmp_path, tmp_path / "candidates")


def test_load_candidate_rejects_whisper_runtime_recipe_drift(tmp_path: Path) -> None:
    runtime = _whisper_runtime_artifact(tmp_path, coreml=False)
    _artifact(
        tmp_path,
        "whisper-cpp/models/q5_0",
        artifact_id="whisper-q5",
        role="model_data",
        member="whisper/ggml-model-q5_0.bin",
        content=b"weights",
    )
    output = tmp_path / "candidates"
    prepare_candidates(tmp_path, output)
    manifest_path = runtime / "artifact-manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["artifact"]["export_recipe_sha256"] = _whisper_recipe_hash(
        coreml=True,
        fallback=True,
    )
    manifest_path.write_text(json.dumps(manifest))

    with pytest.raises(ValueError, match="whisper runtime artifact recipe"):
        asr_module._load_candidate(output / "whisper-metal.json")


@pytest.mark.parametrize("missing", ["runtime", "encoder", "attestation"])
def test_prepare_coreml_candidate_fails_closed_for_partial_inputs(
    tmp_path: Path,
    missing: str,
) -> None:
    _whisper_runtime_artifact(tmp_path, coreml=False)
    if missing != "runtime":
        _whisper_runtime_artifact(tmp_path, coreml=True)
    _artifact(
        tmp_path,
        "whisper-cpp/models/q5_0",
        artifact_id="whisper-q5",
        role="model_data",
        member="whisper/ggml-model-q5_0.bin",
        content=b"weights",
    )
    artifact_hash = "e" * 64
    if missing != "encoder":
        _, artifact_hash = _coreml_encoder(tmp_path)
    if missing != "attestation":
        _write_coreml_attestation(tmp_path, artifact_hash)

    with pytest.raises(ValueError, match="Core ML candidate inputs are incomplete"):
        prepare_candidates(tmp_path, tmp_path / "candidates")


@pytest.mark.parametrize(
    ("candidate_name", "forged_runtime"),
    [
        ("whisper-metal", "whisper-cpp/runtime/libwhisper-coreml"),
        ("whisper-coreml", "whisper-cpp/runtime/libwhisper"),
    ],
)
def test_whisper_candidate_rejects_wrong_runtime_artifact(
    tmp_path: Path,
    candidate_name: str,
    forged_runtime: str,
) -> None:
    _whisper_runtime_artifact(tmp_path, coreml=False)
    _whisper_runtime_artifact(tmp_path, coreml=True)
    _artifact(
        tmp_path,
        "whisper-cpp/models/q5_0",
        artifact_id="whisper-q5",
        role="model_data",
        member="whisper/ggml-model-q5_0.bin",
        content=b"weights",
    )
    _, distribution_hash = _coreml_encoder(tmp_path)
    _write_coreml_attestation(tmp_path, distribution_hash)
    output = tmp_path / "candidates"
    prepare_candidates(tmp_path, output)
    candidate_path = output / f"{candidate_name}.json"
    candidate = json.loads(candidate_path.read_text())
    candidate["artifact_directories"][0] = forged_runtime
    candidate_path.write_text(json.dumps(candidate))

    with pytest.raises(ValueError, match="whisper runtime artifact"):
        asr_module._load_candidate(candidate_path)


@pytest.mark.parametrize("candidate_name", ["whisper-metal", "whisper-coreml"])
def test_whisper_candidate_rejects_inexact_artifact_set(
    tmp_path: Path,
    candidate_name: str,
) -> None:
    _whisper_runtime_artifact(tmp_path, coreml=False)
    _whisper_runtime_artifact(tmp_path, coreml=True)
    _artifact(
        tmp_path,
        "whisper-cpp/models/q5_0",
        artifact_id="whisper-q5",
        role="model_data",
        member="whisper/ggml-model-q5_0.bin",
        content=b"weights",
    )
    _, distribution_hash = _coreml_encoder(tmp_path)
    _write_coreml_attestation(tmp_path, distribution_hash)
    output = tmp_path / "candidates"
    prepare_candidates(tmp_path, output)
    candidate_path = output / f"{candidate_name}.json"
    candidate = json.loads(candidate_path.read_text())
    if candidate_name == "whisper-metal":
        candidate["artifact_directories"].append(
            "whisper-cpp/runtime/libwhisper-coreml"
        )
    else:
        candidate["artifact_directories"].pop(1)
    candidate_path.write_text(json.dumps(candidate))

    with pytest.raises(ValueError, match="whisper runtime artifact set"):
        asr_module._load_candidate(candidate_path)


def test_prepare_sherpa_candidate_uses_production_provider_identity(tmp_path: Path) -> None:
    _whisper_runtime_artifact(tmp_path, coreml=False)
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


def test_load_sherpa_candidate_passes_verified_runtime_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _whisper_runtime_artifact(tmp_path, coreml=False)
    _artifact(
        tmp_path,
        "whisper-cpp/models/q5_0",
        artifact_id="whisper-q5",
        role="model_data",
        member="whisper/ggml-large-v3-turbo-q5_0.bin",
        content=b"weights",
    )
    runtime = _artifact(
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
    captured: dict[str, object] = {}

    def fake_provider(**kwargs: object) -> object:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(asr_module, "SherpaZipformerProvider", fake_provider)
    load_provider_from_candidate(output / "sherpa-fp32.json")

    assert captured["runtime_root"] == (runtime / "extracted").resolve(strict=True)
