from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import platform
import random
import re
import resource
import shutil
import stat
import tempfile
import time
import wave
import zipfile
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, cast
from uuid import UUID

import yaml

from copilot_service.bench.artifacts import validate_selected_artifact
from copilot_service.bench.gates import choose_asr
from copilot_service.bench.models import AsrCandidate
from copilot_service.bench.report import create_report
from copilot_service.bench.schema_validation import validate_benchmark_document
from copilot_service.bench.stage_result import StageRunResult
from copilot_service.bench.trusted_artifacts import TrustedArtifactInput
from copilot_service.domain.models import AudioChannel, TranscriptEvent
from copilot_service.ipc.audio_frame import AudioFrameHeader
from copilot_service.providers.protocols import SpeechToTextProvider
from copilot_service.providers.sherpa_zipformer import (
    SherpaModelFiles,
    SherpaZipformerProvider,
)
from copilot_service.providers.whisper_cpp import WhisperCppProvider


_SHA256 = re.compile(r"[0-9a-f]{64}")
_NATIVE_SUFFIX = re.compile(r"(?:\.dylib|\.so(?:\.\d+)*|\.pyd|\.dll|\.exe)$", re.I)
_MODEL_SUFFIX = re.compile(
    r"(?:\.onnx|\.bin|\.pt|\.pth|\.safetensors|\.mlmodel|\.mlpackage|\.mlmodelc)(?:/|$)",
    re.I,
)
_NATIVE_MAGICS = {
    b"\x7fELF",
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
    b"MZ\x90\x00",
}
_CANDIDATE_FIELDS = {
    "schema_version",
    "name",
    "provider",
    "model_id",
    "revision",
    "runtime_variant",
    "endpoint_silence_ms",
    "minimum_speech_ms",
    "confidence_threshold",
    "reset_policy",
    "artifact_directories",
    "provider_files",
    "compatibility_attestation",
}
_ATTESTATION_FIELDS = {
    "schema_version",
    "os",
    "os_version",
    "os_build",
    "input_artifact_sha256",
    "compile_status",
    "load_status",
    "inference_status",
    "output_schema_sha256",
}
_WHISPER_METAL_RUNTIME = "whisper-cpp/runtime/libwhisper"
_WHISPER_COREML_RUNTIME = "whisper-cpp/runtime/libwhisper-coreml"
_WHISPER_MODEL = "whisper-cpp/models/q5_0"
_WHISPER_COREML_MODEL = "whisper-coreml/encoder"
_WHISPER_METAL_ARTIFACT_ID = "whisper-cpp-runtime"
_WHISPER_COREML_ARTIFACT_ID = "whisper-cpp-runtime-coreml"


@dataclass(frozen=True, slots=True)
class ArtifactManifest:
    directory: Path
    artifact: dict[str, Any]
    macho_audit: tuple[dict[str, Any], ...]


@dataclass(slots=True)
class _CandidateMeasurement:
    name: str
    candidate: dict[str, Any]
    partial_ms: list[float]
    final_ms: list[float]
    chinese_cer_edits: int = 0
    chinese_cer_units: int = 0
    english_wer_edits: int = 0
    english_wer_units: int = 0
    mixed_cer_edits: int = 0
    mixed_cer_units: int = 0
    mixed_wer_edits: int = 0
    mixed_wer_units: int = 0
    term_hits: int = 0
    term_units: int = 0
    early_cuts: int = 0
    partial_regressions: int = 0
    partial_transitions: int = 0
    failing_ids: set[str] | None = None
    evaluated_ids: set[str] | None = None
    rss_start_mb: float = 0.0
    rss_end_mb: float = 0.0
    elapsed_seconds: float = 0.0
    measured_samples: int = 0
    model_size_mb: float = 0.0
    runtime_size_mb: float = 0.0
    queue_depth_max: int = 0

    def __post_init__(self) -> None:
        self.failing_ids = set()
        self.evaluated_ids = set()

    def as_gate_candidate(self) -> AsrCandidate:
        return AsrCandidate(
            self.name,
            self.cer_percent,
            self.wer_percent,
            self.term_recall_percent,
            _percentiles(self.partial_ms)["p95"],
            _percentiles(self.final_ms)["p95"],
            self.early_cut_percent,
            self.rss_slope_mb_min,
        )

    @property
    def cer_percent(self) -> float:
        return 100.0 * self.chinese_cer_edits / max(1, self.chinese_cer_units)

    @property
    def wer_percent(self) -> float:
        return 100.0 * self.english_wer_edits / max(1, self.english_wer_units)

    @property
    def mixed_cer_percent(self) -> float:
        return 100.0 * self.mixed_cer_edits / max(1, self.mixed_cer_units)

    @property
    def mixed_wer_percent(self) -> float:
        return 100.0 * self.mixed_wer_edits / max(1, self.mixed_wer_units)

    @property
    def term_recall_percent(self) -> float:
        return 100.0 * self.term_hits / max(1, self.term_units)

    @property
    def early_cut_percent(self) -> float:
        return 100.0 * self.early_cuts / max(1, self.measured_samples)

    @property
    def partial_stability_percent(self) -> float:
        return 100.0 * (1.0 - self.partial_regressions / max(1, self.partial_transitions))

    @property
    def rss_slope_mb_min(self) -> float:
        return max(0.0, self.rss_end_mb - self.rss_start_mb) / max(
            self.elapsed_seconds / 60.0, 1e-9
        )

    def metrics_entry(self) -> dict[str, Any]:
        assert self.failing_ids is not None
        return {
            "name": self.name,
            "timings": {
                "first-usable-partial-ms": _percentiles(self.partial_ms),
                "final-ms": _percentiles(self.final_ms),
            },
            "quality_metrics": {
                "cer-percent": self.cer_percent,
                "wer-percent": self.wer_percent,
                "mixed-cer-percent": self.mixed_cer_percent,
                "mixed-wer-percent": self.mixed_wer_percent,
                "term-recall-percent": self.term_recall_percent,
                "early-cut-percent": self.early_cut_percent,
                "partial-stability-percent": self.partial_stability_percent,
                "endpoint-silence-ms": float(self.candidate["endpoint_silence_ms"]),
            },
            "resource_metrics": {
                "rss-peak-mb": self.rss_end_mb,
                "rss-slope-mb-min": self.rss_slope_mb_min,
                "queue-depth-max": float(self.queue_depth_max),
                "model-size-mb": self.model_size_mb,
                "runtime-size-mb": self.runtime_size_mb,
            },
            "failing_sample_ids": sorted(self.failing_ids),
        }


def _safe_relative(value: object) -> str:
    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value:
        raise ValueError("candidate artifact path must be relative")
    path = PurePosixPath(value)
    if any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError("candidate artifact path must be relative")
    return value


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _load_object(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("JSON document must be an object")
    return value


def load_artifact_manifest(directory: Path) -> ArtifactManifest:
    directory = directory.resolve(strict=True)
    manifest = _load_object(directory / "artifact-manifest.json")
    if set(manifest) != {"schema_version", "artifact", "macho_audit"}:
        raise ValueError("artifact manifest has unknown or missing fields")
    if manifest["schema_version"] != 1 or isinstance(manifest["schema_version"], bool):
        raise ValueError("unsupported artifact manifest schema")
    artifact = manifest["artifact"]
    audit = manifest["macho_audit"]
    if not isinstance(artifact, dict) or not isinstance(audit, list):
        raise ValueError("invalid artifact manifest")
    files = artifact.get("files")
    if not isinstance(files, list):
        raise ValueError("artifact files must be an array")
    selected_members = []
    distribution = artifact.get("distribution_zip")
    if not isinstance(distribution, dict):
        raise ValueError("artifact distribution ZIP is required")
    for member in files:
        if not isinstance(member, dict):
            raise ValueError("artifact file entry must be an object")
        selected_members.append(
            {
                **member,
                "provenance_type": artifact.get("provenance_type"),
                "artifact_id": artifact.get("logical_artifact_id"),
                "distribution_zip_sha256": distribution.get("sha256"),
            }
        )
    validate_selected_artifact(
        {"schema_version": 1, "artifacts": [artifact], "selected_members": selected_members}
    )
    archive = directory / "distribution.zip"
    extracted = directory / "extracted"
    if not archive.is_file() or not extracted.is_dir():
        raise ValueError("artifact archive or extracted root is missing")
    if archive.stat().st_size != distribution["size"] or _sha256_file(archive) != distribution["sha256"]:
        raise ValueError("artifact distribution ZIP hash mismatch")
    expected_names = {file["path"] for file in files}
    observed_names: set[str] = set()
    with zipfile.ZipFile(archive) as source:
        for info in source.infolist():
            path = _safe_relative(info.filename)
            mode = info.external_attr >> 16
            if info.is_dir() or stat.S_ISLNK(mode):
                raise ValueError("artifact ZIP contains a directory or symlink member")
            if path in observed_names:
                raise ValueError("artifact ZIP contains duplicate members")
            observed_names.add(path)
        if observed_names != expected_names:
            raise ValueError("artifact ZIP members do not match its manifest")
    role = artifact["provenance_type"]
    audit_by_path = {
        row.get("path"): row for row in audit if isinstance(row, dict) and isinstance(row.get("path"), str)
    }
    for file in files:
        target = (extracted / _safe_relative(file["path"])).resolve(strict=True)
        target.relative_to(extracted.resolve(strict=True))
        if not target.is_file() or target.is_symlink():
            raise ValueError("artifact extracted member is unsafe")
        if target.stat().st_size != file["size"] or _sha256_file(target) != file["sha256"]:
            raise ValueError("artifact extracted member hash mismatch")
        with target.open("rb") as source:
            magic = source.read(4)
        native = _NATIVE_SUFFIX.search(file["path"]) is not None or magic in _NATIVE_MAGICS
        model = _MODEL_SUFFIX.search(file["path"]) is not None
        if role == "model_data" and native:
            raise ValueError("model_data artifact contains native runtime code")
        if role == "runtime_code" and model:
            raise ValueError("runtime_code artifact contains model data")
        if role == "runtime_code" and native:
            row = audit_by_path.get(file["path"])
            if row is None or set(row) != {"path", "architectures", "minos"}:
                raise ValueError("runtime native member lacks a Mach-O audit entry")
            if row["architectures"] != ["arm64"] or _version_tuple(row["minos"]) > (14, 2):
                raise ValueError("runtime native member failed arm64/minos audit")
    if set(audit_by_path) - expected_names:
        raise ValueError("Mach-O audit contains an unknown member")
    return ArtifactManifest(directory, deepcopy(artifact), tuple(deepcopy(audit)))


def build_selected_artifact(
    directories: Sequence[Path],
    *,
    compatibility_attestation: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, TrustedArtifactInput]]:
    artifacts: list[dict[str, Any]] = []
    members: list[dict[str, Any]] = []
    inputs: dict[str, TrustedArtifactInput] = {}
    for index, directory in enumerate(directories):
        manifest = load_artifact_manifest(directory)
        artifact = deepcopy(manifest.artifact)
        if compatibility_attestation is not None and index == len(directories) - 1:
            artifact["compatibility_attestation"] = dict(compatibility_attestation)
        artifact_id = artifact["logical_artifact_id"]
        if artifact_id in inputs:
            raise ValueError("candidate repeats a logical artifact ID")
        artifacts.append(artifact)
        distribution_hash = artifact["distribution_zip"]["sha256"]
        members.extend(
            {
                **file,
                "provenance_type": artifact["provenance_type"],
                "artifact_id": artifact_id,
                "distribution_zip_sha256": distribution_hash,
            }
            for file in artifact["files"]
        )
        inputs[artifact_id] = TrustedArtifactInput(
            archive_path=manifest.directory / "distribution.zip",
            extracted_root=manifest.directory / "extracted",
        )
    selected = {"schema_version": 1, "artifacts": artifacts, "selected_members": members}
    validate_selected_artifact(selected)
    return selected, inputs


def _version_tuple(value: object) -> tuple[int, ...]:
    if not isinstance(value, str) or re.fullmatch(r"\d+(?:\.\d+)*", value) is None:
        raise ValueError("invalid minimum OS version")
    return tuple(int(item) for item in value.split("."))


def _attestation(path: Path, expected_hash: str) -> dict[str, Any]:
    value = _load_object(path)
    if set(value) != _ATTESTATION_FIELDS or value["schema_version"] != 1:
        raise ValueError("Core ML attestation has unknown or missing fields")
    if (
        value["os"] != "macOS"
        or not isinstance(value["os_version"], str)
        or not value["os_version"].startswith("14.2.")
        or not isinstance(value["os_build"], str)
        or not value["os_build"]
    ):
        raise ValueError("Core ML attestation must come from macOS 14.2.x")
    if value["input_artifact_sha256"] != expected_hash:
        raise ValueError("Core ML attestation artifact hash does not match")
    if any(value[field] != "passed" for field in ("compile_status", "load_status", "inference_status")):
        raise ValueError("Core ML attestation did not pass every probe")
    if _SHA256.fullmatch(str(value["output_schema_sha256"])) is None:
        raise ValueError("Core ML output schema hash is invalid")
    return {
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "os_version": value["os_version"],
        "os_build": value["os_build"],
        "input_artifact_sha256": value["input_artifact_sha256"],
        "compile_status": value["compile_status"],
        "load_status": value["load_status"],
        "inference_status": value["inference_status"],
        "output_schema_sha256": value["output_schema_sha256"],
    }


def _first_file(directory: Path, predicate: Callable[[str], bool]) -> str:
    manifest = load_artifact_manifest(directory)
    matches = [
        file["path"]
        for file in manifest.artifact["files"]
        if isinstance(file.get("path"), str) and predicate(file["path"])
    ]
    if len(matches) != 1:
        raise ValueError("candidate artifact does not contain one expected provider file")
    return cast(str, matches[0])


def _whisper_runtime_recipe_sha256(source_revision: str, *, coreml: bool) -> str:
    recipe = {
        "cmake_generator": "Ninja",
        "CMAKE_BUILD_TYPE": "Release",
        "CMAKE_OSX_ARCHITECTURES": "arm64",
        "CMAKE_OSX_DEPLOYMENT_TARGET": "14.2",
        "BUILD_SHARED_LIBS": True,
        "GGML_METAL": True,
        "WHISPER_COREML": coreml,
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


def _require_whisper_runtime(
    directory: Path,
    expected_artifact_id: str,
    *,
    coreml: bool,
) -> ArtifactManifest:
    manifest = load_artifact_manifest(directory)
    if manifest.artifact.get("logical_artifact_id") != expected_artifact_id:
        raise ValueError("whisper runtime artifact identity is invalid")
    source_revision = manifest.artifact.get("source_revision")
    if not isinstance(source_revision, str) or not source_revision:
        raise ValueError("whisper runtime artifact source revision is invalid")
    if manifest.artifact.get("export_recipe_sha256") != _whisper_runtime_recipe_sha256(
        source_revision,
        coreml=coreml,
    ):
        raise ValueError("whisper runtime artifact recipe is not strict")
    return manifest


def _candidate(
    *,
    name: str,
    provider: str,
    model_id: str,
    revision: str,
    runtime_variant: str,
    directories: Sequence[Path],
    artifact_root: Path,
    provider_files: Mapping[str, str],
    compatibility_attestation: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "name": name,
        "provider": provider,
        "model_id": model_id,
        "revision": revision,
        "runtime_variant": runtime_variant,
        "endpoint_silence_ms": 275,
        "minimum_speech_ms": 200,
        "confidence_threshold": 0.0,
        "reset_policy": "generation-scoped",
        "artifact_directories": [
            directory.resolve(strict=True).relative_to(artifact_root.resolve(strict=True)).as_posix()
            for directory in directories
        ],
        "provider_files": dict(provider_files),
        "compatibility_attestation": (
            dict(compatibility_attestation) if compatibility_attestation is not None else None
        ),
    }


def prepare_candidates(artifact_root: Path, output: Path) -> None:
    artifact_root = artifact_root.resolve(strict=True)
    runtime = artifact_root / _WHISPER_METAL_RUNTIME
    coreml_runtime = artifact_root / _WHISPER_COREML_RUNTIME
    q5 = artifact_root / _WHISPER_MODEL
    if not runtime.is_dir() or not q5.is_dir():
        raise ValueError("whisper.cpp runtime and Q5_0 artifacts are required")
    _require_whisper_runtime(
        runtime,
        _WHISPER_METAL_ARTIFACT_ID,
        coreml=False,
    )
    model_manifest = load_artifact_manifest(q5)
    library_file = _first_file(
        runtime, lambda value: value.endswith("libamc_whisper_bridge.dylib")
    )
    model_file = _first_file(q5, lambda value: value.endswith(".bin"))
    values = [
        _candidate(
            name="whisper-metal",
            provider="whisper-cpp",
            model_id="whisper-large-v3-turbo-q5_0",
            revision=model_manifest.artifact["source_revision"],
            runtime_variant="metal",
            directories=[runtime, q5],
            artifact_root=artifact_root,
            provider_files={"library": library_file, "model": model_file},
        )
    ]
    coreml = artifact_root / _WHISPER_COREML_MODEL
    attestation_path = artifact_root / "whisper-coreml/compatibility-14.2.json"
    coreml_requested = coreml.is_dir() or attestation_path.is_file()
    coreml_complete = (
        coreml_runtime.is_dir() and coreml.is_dir() and attestation_path.is_file()
    )
    if coreml_requested and not coreml_complete:
        raise ValueError("Core ML candidate inputs are incomplete")
    if coreml_complete:
        _require_whisper_runtime(
            coreml_runtime,
            _WHISPER_COREML_ARTIFACT_ID,
            coreml=True,
        )
        coreml_manifest = load_artifact_manifest(coreml)
        attestation = _attestation(
            attestation_path,
            coreml_manifest.artifact["distribution_zip"]["sha256"],
        )
        coreml_library_file = _first_file(
            coreml_runtime,
            lambda value: value.endswith("libamc_whisper_bridge.dylib"),
        )
        values.append(
            _candidate(
                name="whisper-coreml",
                provider="whisper-cpp",
                model_id="whisper-large-v3-turbo-q5_0",
                revision=model_manifest.artifact["source_revision"],
                runtime_variant="coreml-metal",
                directories=[coreml_runtime, q5, coreml],
                artifact_root=artifact_root,
                provider_files={
                    "library": coreml_library_file,
                    "model": model_file,
                    "coreml": "whisper-coreml/encoder.mlmodelc",
                },
                compatibility_attestation=attestation,
            )
        )
    sherpa_runtime = artifact_root / "sherpa-zipformer/runtime"
    for variant in ("fp32", "int8"):
        model = artifact_root / f"sherpa-zipformer/models/{variant}"
        if not sherpa_runtime.is_dir() or not model.is_dir():
            continue
        model_artifact = load_artifact_manifest(model).artifact
        files = {
            key: _first_file(
                model,
                lambda value: value.endswith(suffix),
            )
            for key, suffix in {
                "encoder": "encoder.onnx",
                "decoder": "decoder.onnx",
                "joiner": "joiner.onnx",
                "tokens": "tokens.txt",
            }.items()
        }
        values.append(
            _candidate(
                name=f"sherpa-{variant}",
                provider="sherpa-onnx",
                model_id="zipformer-bilingual-zh-en-2023-02-20",
                revision=model_artifact["source_revision"],
                runtime_variant=variant,
                directories=[sherpa_runtime, model],
                artifact_root=artifact_root,
                provider_files=files,
            )
        )
    for value in values:
        candidate_directories = [
            artifact_root / relative for relative in value["artifact_directories"]
        ]
        compatibility = value["compatibility_attestation"]
        build_selected_artifact(
            candidate_directories,
            compatibility_attestation=(
                compatibility if isinstance(compatibility, dict) else None
            ),
        )
    if output.exists():
        raise FileExistsError("candidate output already exists")
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.", dir=output.parent))
    try:
        for value in values:
            (staging / f"{value['name']}.json").write_text(
                json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n",
                encoding="utf-8",
            )
        os.rename(staging, output)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _load_candidate(path: Path) -> tuple[dict[str, Any], Path, list[Path]]:
    value = _load_object(path)
    if set(value) != _CANDIDATE_FIELDS or value["schema_version"] != 1:
        raise ValueError("ASR candidate has unknown or missing fields")
    if value["name"] != path.stem:
        raise ValueError("ASR candidate filename does not match its name")
    if value["provider"] not in {"whisper-cpp", "sherpa-onnx"}:
        raise ValueError("unsupported ASR candidate provider")
    if not isinstance(value["revision"], str) or value["revision"].casefold() in {
        "",
        "main",
        "master",
        "latest",
    }:
        raise ValueError("candidate requires an immutable revision")
    artifact_root = path.parent.parent.resolve(strict=True)
    relative_directories = value["artifact_directories"]
    if not isinstance(relative_directories, list) or not relative_directories:
        raise ValueError("candidate requires ordered artifacts")
    directories = []
    for relative in relative_directories:
        directory = (artifact_root / _safe_relative(relative)).resolve(strict=True)
        directory.relative_to(artifact_root)
        load_artifact_manifest(directory)
        directories.append(directory)
    if value["provider"] == "whisper-cpp":
        expected_runtime = {
            "metal": (
                [_WHISPER_METAL_RUNTIME, _WHISPER_MODEL],
                _WHISPER_METAL_ARTIFACT_ID,
            ),
            "coreml-metal": (
                [_WHISPER_COREML_RUNTIME, _WHISPER_MODEL, _WHISPER_COREML_MODEL],
                _WHISPER_COREML_ARTIFACT_ID,
            ),
        }.get(value["runtime_variant"])
        if expected_runtime is None:
            raise ValueError("unsupported whisper runtime artifact variant")
        expected_directories, expected_artifact_id = expected_runtime
        if relative_directories != expected_directories:
            raise ValueError("whisper runtime artifact set does not match its variant")
        _require_whisper_runtime(
            directories[0],
            expected_artifact_id,
            coreml=value["runtime_variant"] == "coreml-metal",
        )
    compatibility = value["compatibility_attestation"]
    if value["runtime_variant"] == "coreml-metal":
        if not isinstance(compatibility, dict):
            raise ValueError("Core ML candidate requires a compatibility attestation")
        if set(compatibility) != {
            "sha256",
            "os_version",
            "os_build",
            "input_artifact_sha256",
            "compile_status",
            "load_status",
            "inference_status",
            "output_schema_sha256",
        } or not all(
            _SHA256.fullmatch(str(compatibility[field])) is not None
            for field in ("sha256", "input_artifact_sha256", "output_schema_sha256")
        ):
            raise ValueError("Core ML candidate attestation summary is invalid")
        if (
            not isinstance(compatibility["os_version"], str)
            or re.fullmatch(r"14\.2\.\d+", compatibility["os_version"]) is None
            or not isinstance(compatibility["os_build"], str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", compatibility["os_build"])
            is None
            or any(
            compatibility[field] != "passed"
            for field in ("compile_status", "load_status", "inference_status")
            )
        ):
            raise ValueError("Core ML candidate attestation did not pass on macOS 14.2.x")
        final_distribution = load_artifact_manifest(directories[-1]).artifact["distribution_zip"]
        if compatibility.get("input_artifact_sha256") != final_distribution["sha256"]:
            raise ValueError("Core ML candidate attestation is stale")
    elif compatibility is not None:
        raise ValueError("non-Core ML candidate cannot carry a compatibility attestation")
    return value, artifact_root, directories


def _provider_file(artifact_root: Path, directories: Sequence[Path], relative: str) -> Path:
    safe = _safe_relative(relative)
    matches = []
    for directory in directories:
        candidate = (directory / "extracted" / safe).resolve()
        try:
            candidate.relative_to((directory / "extracted").resolve(strict=True))
        except ValueError:
            continue
        if candidate.is_file():
            matches.append(candidate)
    if len(matches) != 1:
        raise ValueError("provider file is missing or ambiguous")
    matches[0].relative_to(artifact_root)
    return matches[0]


def _provider_directory(
    artifact_root: Path, directories: Sequence[Path], relative: str
) -> Path:
    safe = _safe_relative(relative)
    matches = []
    for directory in directories:
        candidate = (directory / "extracted" / safe).resolve()
        try:
            candidate.relative_to((directory / "extracted").resolve(strict=True))
        except ValueError:
            continue
        if candidate.is_dir():
            matches.append(candidate)
    if len(matches) != 1:
        raise ValueError("provider directory is missing or ambiguous")
    matches[0].relative_to(artifact_root)
    return matches[0]


def load_provider_from_candidate(
    candidate_path: Path, *, endpoint_silence_ms: int | None = None
) -> SpeechToTextProvider:
    value, artifact_root, directories = _load_candidate(candidate_path.resolve(strict=True))
    files = value["provider_files"]
    if not isinstance(files, dict) or not all(isinstance(item, str) for item in files.values()):
        raise ValueError("candidate provider files are invalid")
    common = {
        "revision": value["revision"],
        "runtime_variant": value["runtime_variant"],
        "endpoint_silence_ms": (
            value["endpoint_silence_ms"]
            if endpoint_silence_ms is None
            else endpoint_silence_ms
        ),
        "minimum_speech_ms": value["minimum_speech_ms"],
        "confidence_threshold": value["confidence_threshold"],
    }
    if value["provider"] == "whisper-cpp":
        expected = (
            {"library", "model", "coreml"}
            if value["runtime_variant"] == "coreml-metal"
            else {"library", "model"}
        )
        if set(files) != expected:
            raise ValueError("whisper candidate provider files are incomplete")
        return WhisperCppProvider(
            library_path=_provider_file(artifact_root, directories, files["library"]),
            model_path=_provider_file(artifact_root, directories, files["model"]),
            coreml_model_path=(
                _provider_directory(artifact_root, directories, files["coreml"])
                if "coreml" in files
                else None
            ),
            **common,
        )
    if set(files) != {"encoder", "decoder", "joiner", "tokens"}:
        raise ValueError("sherpa candidate provider files are incomplete")
    return SherpaZipformerProvider(
        runtime_root=(directories[0] / "extracted").resolve(strict=True),
        model_files=SherpaModelFiles(
            *(
                _provider_file(artifact_root, directories, files[key])
                for key in ("encoder", "decoder", "joiner", "tokens")
            )
        ),
        **common,
    )


def _hash_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _load_fixture_manifest(config_path: Path, config: dict[str, Any]) -> tuple[Path, dict[str, Any], str]:
    relative = config.get("fixture_manifest")
    if not isinstance(relative, str):
        raise ValueError("ASR benchmark fixture manifest is required")
    path = (config_path.parent / relative).resolve(strict=True)
    value = _load_object(path)
    validate_benchmark_document("asr-manifest", value)
    return path, value, _hash_bytes(path.read_bytes())


def _validate_benchmark_config(value: object) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != {
        "schema_version",
        "protocol_version",
        "fixture_manifest",
        "warmup_count",
        "run_count",
        "randomize_candidate_order",
        "hard_gates",
        "selection",
    }:
        raise ValueError("ASR benchmark config has unknown or missing fields")
    if value["schema_version"] != 1 or value["protocol_version"] != 1:
        raise ValueError("unsupported ASR benchmark config")
    if not isinstance(value["warmup_count"], int) or value["warmup_count"] < 0:
        raise ValueError("invalid warmup count")
    if not isinstance(value["run_count"], int) or value["run_count"] <= 0:
        raise ValueError("invalid run count")
    return cast(dict[str, Any], value)


async def _feed_sample(
    provider: SpeechToTextProvider,
    row: Mapping[str, Any],
    fixture_root: Path,
    *,
    capture_metrics: bool,
) -> tuple[list[TranscriptEvent], str, float, float]:
    audio = (fixture_root / _safe_relative(row["audio_path"])).resolve(strict=True)
    audio.relative_to(fixture_root.resolve(strict=True))
    transcript = (fixture_root / "transcripts" / f"{row['sample_id']}.txt").resolve(strict=True)
    transcript.relative_to(fixture_root.resolve(strict=True))
    if _sha256_file(audio) != row["audio_sha256"] or _sha256_file(transcript) != row["transcript_sha256"]:
        raise ValueError("authorized ASR fixture hash mismatch")
    reference = transcript.read_text(encoding="utf-8").strip()
    session = UUID(bytes=hashlib.sha256(str(row["sample_id"]).encode()).digest()[:16])
    await provider.reset(str(session), "benchmark_sample")
    events: list[TranscriptEvent] = []
    started_ns = time.perf_counter_ns()
    first_partial_ns: int | None = None
    last_frame_ns = started_ns
    with wave.open(str(audio), "rb") as source:
        if (
            source.getnchannels() != 1
            or source.getframerate() != 16_000
            or source.getsampwidth() != 2
            or source.getcomptype() != "NONE"
        ):
            raise ValueError("ASR fixture must be 16 kHz mono PCM S16LE WAV")
        sequence = 0
        while pcm := source.readframes(320):
            if len(pcm) < 640:
                pcm += bytes(640 - len(pcm))
            last_frame_ns = time.perf_counter_ns()
            emitted = await provider.push_audio(
                AudioFrameHeader(
                    AudioChannel.REMOTE,
                    0,
                    sequence,
                    sequence * 20_000_000,
                    320,
                    640,
                ),
                pcm,
            )
            for event in emitted:
                if event.type == "transcript_partial" and first_partial_ns is None:
                    first_partial_ns = time.perf_counter_ns()
                events.append(event)
            sequence += 1
    events.extend(await provider.flush(AudioChannel.REMOTE))
    ended_ns = time.perf_counter_ns()
    partial_ms = 0.0
    if capture_metrics:
        partial_ms = (
            (first_partial_ns - started_ns) / 1_000_000
            if first_partial_ns is not None
            else (ended_ns - started_ns) / 1_000_000
        )
    final_ms = (ended_ns - last_frame_ns) / 1_000_000 if capture_metrics else 0.0
    return events, reference, partial_ms, final_ms


async def _measure_candidate(
    candidate_path: Path,
    rows: list[dict[str, Any]],
    fixture_root: Path,
    *,
    warmup_count: int,
    run_count: int,
    seed: int,
    endpoint_silence_ms: int,
) -> _CandidateMeasurement:
    candidate, _, directories = _load_candidate(candidate_path)
    candidate = dict(candidate)
    candidate["endpoint_silence_ms"] = endpoint_silence_ms
    provider = load_provider_from_candidate(
        candidate_path, endpoint_silence_ms=endpoint_silence_ms
    )
    result = _CandidateMeasurement(candidate["name"], candidate, [], [])
    for directory in directories:
        artifact = load_artifact_manifest(directory).artifact
        size_mb = artifact["distribution_zip"]["size"] / (1024 * 1024)
        if artifact["provenance_type"] == "model_data":
            result.model_size_mb += size_mb
        else:
            result.runtime_size_mb += size_mb
    try:
        await provider.warmup()
        if rows:
            for _ in range(warmup_count):
                await _feed_sample(provider, rows[0], fixture_root, capture_metrics=False)
        result.rss_start_mb = _rss_mb()
        started = time.perf_counter()
        for run_index in range(run_count):
            ordered = list(rows)
            random.Random(seed + run_index).shuffle(ordered)
            for row in ordered:
                events, reference, partial_ms, final_ms = await _feed_sample(
                    provider, row, fixture_root, capture_metrics=True
                )
                result.partial_ms.append(partial_ms)
                result.final_ms.append(final_ms)
                result.measured_samples += 1
                assert result.evaluated_ids is not None and result.failing_ids is not None
                result.evaluated_ids.add(row["sample_id"])
                finals = [event.text for event in events if event.type == "transcript_final"]
                if len(finals) != 1:
                    result.early_cuts += 1
                    result.failing_ids.add(row["sample_id"])
                actual = finals[-1] if finals else ""
                if row["language"] in {"chinese", "mixed"}:
                    left, right = _characters(reference), _characters(actual)
                    character_edits = _edit_distance(left, right)
                    if row["language"] == "chinese":
                        result.chinese_cer_edits += character_edits
                        result.chinese_cer_units += len(left)
                    else:
                        result.mixed_cer_edits += character_edits
                        result.mixed_cer_units += len(left)
                    if character_edits / max(1, len(left)) > 0.15:
                        result.failing_ids.add(row["sample_id"])
                if row["language"] in {"english", "mixed"}:
                    left_words, right_words = _words(reference), _words(actual)
                    word_edits = _edit_distance(left_words, right_words)
                    if row["language"] == "english":
                        result.english_wer_edits += word_edits
                        result.english_wer_units += len(left_words)
                    else:
                        result.mixed_wer_edits += word_edits
                        result.mixed_wer_units += len(left_words)
                    if word_edits / max(1, len(left_words)) > 0.18:
                        result.failing_ids.add(row["sample_id"])
                if row["scenario"] == "term_number":
                    terms = _terms(reference)
                    recognized = _terms(actual)
                    term_hits = len(terms & recognized)
                    result.term_hits += term_hits
                    result.term_units += len(terms)
                    if term_hits / max(1, len(terms)) < 0.90:
                        result.failing_ids.add(row["sample_id"])
                partials = [event.text for event in events if event.type == "transcript_partial"]
                for previous, current in zip(partials, partials[1:], strict=False):
                    result.partial_transitions += 1
                    if not current.startswith(previous):
                        result.partial_regressions += 1
        result.elapsed_seconds = time.perf_counter() - started
        result.rss_end_mb = _rss_mb()
        result.queue_depth_max = int(getattr(provider, "max_queue_depth", 0))
    finally:
        await provider.aclose()
    return result


async def _run_async(config_path: Path, output_root: Path) -> StageRunResult:
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        raise ValueError("ASR benchmark requires macOS arm64")
    config = _validate_benchmark_config(yaml.safe_load(config_path.read_text(encoding="utf-8")))
    manifest_path, manifest, fixture_hash = _load_fixture_manifest(config_path, config)
    rows = cast(list[dict[str, Any]], manifest["samples"])
    candidate_root = config_path.resolve(strict=True).parents[2] / "artifacts/asr/candidates"
    candidates = sorted(candidate_root.glob("*.json"))
    if not candidates:
        raise ValueError("no prepared ASR candidates")
    started = datetime.now(UTC).replace(microsecond=0)
    measurements = []
    seed = int(fixture_hash[:16], 16)
    if config["randomize_candidate_order"]:
        random.Random(seed).shuffle(candidates)
    for path in candidates:
        tuned = []
        for endpoint_silence_ms in (200, 275, 350):
            tuned.append(
                await _measure_candidate(
                    path,
                    rows,
                    manifest_path.parent,
                    warmup_count=config["warmup_count"],
                    run_count=config["run_count"],
                    seed=seed + endpoint_silence_ms,
                    endpoint_silence_ms=endpoint_silence_ms,
                )
            )
        measurements.append(
            min(
                tuned,
                key=lambda measurement: (
                    measurement.early_cut_percent > 1.0,
                    measurement.early_cut_percent,
                    _percentiles(measurement.final_ms)["p95"],
                ),
            )
        )
    decision = choose_asr([measurement.as_gate_candidate() for measurement in measurements])
    selected_measurement = next(
        (measurement for measurement in measurements if measurement.name == decision.winner),
        measurements[0],
    )
    selected_path = candidate_root / f"{selected_measurement.name}.json"
    selected_candidate, _, selected_directories = _load_candidate(selected_path)
    compatibility = selected_candidate["compatibility_attestation"]
    selected_artifact, artifact_inputs = build_selected_artifact(
        selected_directories,
        compatibility_attestation=(
            compatibility if isinstance(compatibility, dict) else None
        ),
    )
    top = selected_measurement.metrics_entry()
    all_failing = sorted(
        {sample for measurement in measurements for sample in measurement.failing_ids or set()}
    )
    all_evaluated = sorted(
        {sample for measurement in measurements for sample in measurement.evaluated_ids or set()}
    )
    metrics = {
        "protocol_version": 1,
        "stage": "asr",
        "timings": top["timings"],
        "quality_metrics": top["quality_metrics"],
        "resource_metrics": top["resource_metrics"],
        "failing_sample_ids": all_failing,
        "evaluated_sample_ids": all_evaluated,
        "candidates": [measurement.metrics_entry() for measurement in measurements],
    }
    selected_configuration = (
        {
            "provider": selected_candidate["provider"],
            "model_id": selected_candidate["model_id"],
            "revision": selected_candidate["revision"],
            "runtime_variant": selected_candidate["runtime_variant"],
            "first_usable_partial_p95_ms": _percentiles(selected_measurement.partial_ms)["p95"],
            "endpoint_silence_ms": selected_measurement.candidate["endpoint_silence_ms"],
            "minimum_speech_ms": selected_candidate["minimum_speech_ms"],
            "confidence_threshold": selected_candidate["confidence_threshold"],
            "reset_policy": selected_candidate["reset_policy"],
        }
        if decision.status == "selected"
        else {}
    )
    gate = {
        "protocol_version": 1,
        "stage": "asr",
        "status": decision.status,
        "winner": decision.winner,
        "reasons": [] if decision.status == "selected" else ["no_candidate_passed_hard_gates"],
        "fixture_manifest_sha256": fixture_hash,
        "selected_configuration": selected_configuration,
    }
    environment = {
        "protocol_version": 1,
        "stage": "asr",
        "started_at_utc": started.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "os": "macOS",
        "os_build": _opaque(platform.release()),
        "chip": _opaque(platform.machine()),
        "model_revisions": {
            measurement.name: _opaque(measurement.candidate["revision"])
            for measurement in measurements
        },
        "fixture_manifest_sha256": fixture_hash,
        "warmup_count": config["warmup_count"],
        "run_count": config["run_count"],
    }
    run_directory = create_report(
        output_root,
        started,
        environment,
        metrics,
        gate,
        selected_artifact,
        artifact_inputs=artifact_inputs,
    )
    return StageRunResult(run_directory, artifact_inputs)


def run(config: Path, output_root: Path) -> StageRunResult:
    return asyncio.run(_run_async(config.resolve(strict=True), output_root))


def _rss_mb() -> float:
    usage = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    return usage / (1024 * 1024) if platform.system() == "Darwin" else usage / 1024


def _opaque(value: object) -> str:
    normalized = re.sub(r"[^A-Za-z0-9._:-]", "-", str(value))[:64]
    return normalized or "unknown"


def _percentiles(values: Sequence[float]) -> dict[str, float]:
    finite = sorted(value for value in values if math.isfinite(value) and value >= 0)
    if not finite:
        return {"p50": 0.0, "p95": 0.0, "p99": 0.0}

    def percentile(fraction: float) -> float:
        index = fraction * (len(finite) - 1)
        lower = math.floor(index)
        upper = math.ceil(index)
        if lower == upper:
            return finite[lower]
        return finite[lower] + (finite[upper] - finite[lower]) * (index - lower)

    return {"p50": percentile(0.50), "p95": percentile(0.95), "p99": percentile(0.99)}


def _edit_distance(left: Sequence[Any], right: Sequence[Any]) -> int:
    previous = list(range(len(right) + 1))
    for row, left_item in enumerate(left, start=1):
        current = [row]
        for column, right_item in enumerate(right, start=1):
            current.append(
                min(
                    current[-1] + 1,
                    previous[column] + 1,
                    previous[column - 1] + (left_item != right_item),
                )
            )
        previous = current
    return previous[-1]


def _characters(text: str) -> list[str]:
    return [item.casefold() for item in text if not item.isspace()]


def _words(text: str) -> list[str]:
    return re.findall(r"[\w'-]+", text.casefold(), flags=re.UNICODE)


def _terms(text: str) -> set[str]:
    latin = {item.casefold() for item in re.findall(r"[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*", text)}
    cjk = re.findall(r"[\u3400-\u9fff]", text)
    return latin | set(cjk) | {"".join(cjk[index : index + 2]) for index in range(len(cjk) - 1)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m copilot_service.bench.asr")
    subcommands = parser.add_subparsers(dest="command", required=True)
    prepare = subcommands.add_parser("prepare-candidates")
    prepare.add_argument("--artifact-root", type=Path, required=True)
    prepare.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        prepare_candidates(args.artifact_root, args.output)
    except (OSError, ValueError, json.JSONDecodeError, zipfile.BadZipFile):
        parser.exit(2, "ASR candidate preparation failed\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "ArtifactManifest",
    "build_selected_artifact",
    "load_artifact_manifest",
    "load_provider_from_candidate",
    "prepare_candidates",
    "run",
]
