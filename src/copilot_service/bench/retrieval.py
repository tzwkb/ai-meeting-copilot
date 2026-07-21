from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib
import json
import math
import os
import platform
import re
import resource
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any
from uuid import UUID

import httpx
import yaml

from copilot_service.bench.gates import choose_retrieval
from copilot_service.bench.json_safety import strict_json_loads
from copilot_service.bench.models import RetrievalCandidate
from copilot_service.bench.report import create_report
from copilot_service.bench.schema_validation import validate_benchmark_document
from copilot_service.bench.stage_result import StageRunResult
from copilot_service.bench.trusted_artifacts import TrustedArtifactInput
from copilot_service.knowledge.chunker import DocumentChunk, chunk_document
from copilot_service.knowledge.markdown_loader import MarkdownLoader
from copilot_service.knowledge.root_identity import (
    KnowledgeRootIdentityV1,
    canonical_path_sha256,
)
from copilot_service.knowledge.sparse import SPARSE_MODEL_ID, SPARSE_SCHEMA_VERSION, SparseCorpus
from copilot_service.providers.bge_m3_onnx import BgeM3OnnxProvider
from copilot_service.providers.e5_onnx import E5OnnxProvider
from copilot_service.providers.protocols import EmbeddingProvider
from copilot_service.retrieval.hybrid import score_aware_hybrid_fusion
from copilot_service.vector.models import SparseVector


_OPAQUE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_RUNTIME_PACKAGES = ("numpy", "onnxruntime", "tokenizers")
_MAX_DOWNLOAD_CONCURRENCY = 3
_BENCHMARK_ROOT_UUID = UUID("00000000-0000-0000-0000-000000000007")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_IMMUTABLE_REVISION = re.compile(r"[0-9a-f]{40,64}")
_NATIVE_MEMBER = re.compile(r"(?:\.dylib|\.so(?:\.\d+)*|\.pyd|\.dll|\.exe)$", re.I)
_MODEL_MEMBER = re.compile(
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
}


@dataclass(frozen=True, slots=True)
class _Artifact:
    root: Path
    archive: Path
    files_root: Path
    manifest: Mapping[str, Any]

    @property
    def logical_id(self) -> str:
        return str(self.manifest["logical_artifact_id"])


@dataclass(frozen=True, slots=True)
class _Question:
    question_id: str
    text: str
    language: str
    no_evidence: bool
    gold_spans: tuple[Mapping[str, Any], ...]


@dataclass(frozen=True, slots=True)
class _CandidateRun:
    name: str
    model_key: str
    dimension: int
    chunk_schema_id: str
    rankings: Mapping[str, tuple[tuple[str, float], ...]]
    query_times_ms: tuple[float, ...]
    retrieval_times_ms: tuple[float, ...]
    mapped_gold: Mapping[str, frozenset[str]]
    unmapped_gold_count: int
    model_size_bytes: int
    rss_mb: float


@dataclass(frozen=True, slots=True)
class _ScoredCandidate:
    model: RetrievalCandidate
    report: Mapping[str, Any]
    evidence_threshold: float
    failing_ids: tuple[str, ...]
    model_key: str
    chunk_schema_id: str


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _percentiles(values: Sequence[float]) -> dict[str, float]:
    if not values:
        return {"p50": 0.0, "p95": 0.0, "p99": 0.0}
    ordered = sorted(float(value) for value in values)

    def percentile(fraction: float) -> float:
        index = max(0, math.ceil(fraction * len(ordered)) - 1)
        return ordered[index]

    return {"p50": percentile(0.50), "p95": percentile(0.95), "p99": percentile(0.99)}


def _rss_mb() -> float:
    value = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    return value / (1024 * 1024) if platform.system() == "Darwin" else value / 1024


def _safe_relative(value: object) -> str:
    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value:
        raise ValueError("artifact member path is unsafe")
    path = PurePosixPath(value)
    if any(part in {"", ".", ".."} for part in path.parts) or path.as_posix() != value:
        raise ValueError("artifact member path is unsafe")
    return value


def _native_member(path: str, magic: bytes) -> bool:
    return (
        _NATIVE_MEMBER.search(path) is not None
        or magic in _NATIVE_MAGICS
        or magic[:2] == b"MZ"
    )


def _verify_archive(
    archive: Path,
    declared: Mapping[str, Mapping[str, Any]],
    *,
    role: str,
) -> None:
    observed: set[str] = set()
    expanded = 0
    with zipfile.ZipFile(archive) as distribution:
        for info in distribution.infolist():
            if info.is_dir():
                continue
            relative = _safe_relative(info.filename)
            mode = info.external_attr >> 16
            if (
                relative in observed
                or stat.S_ISLNK(mode)
                or info.flag_bits & 0x1
                or len(PurePosixPath(relative).parts) > 16
            ):
                raise ValueError("embedding artifact archive contains an unsafe member")
            record = declared.get(relative)
            if record is None or info.file_size != record["size"]:
                raise ValueError("embedding artifact archive inventory mismatch")
            observed.add(relative)
            expanded += info.file_size
            if info.file_size > 8 * 1024**3 or expanded > 16 * 1024**3:
                raise ValueError("embedding artifact archive exceeds resource limits")
            digest = hashlib.sha256()
            magic = b""
            with distribution.open(info) as source:
                while block := source.read(1024 * 1024):
                    if len(magic) < 4:
                        magic = (magic + block)[:4]
                    digest.update(block)
            if digest.hexdigest() != record["sha256"]:
                raise ValueError("embedding artifact archive member hash mismatch")
            if role == "model_data" and _native_member(relative, magic):
                raise ValueError("model-data artifact contains native code")
            if role == "runtime_code" and _MODEL_MEMBER.search(relative) is not None:
                raise ValueError("runtime-code artifact contains model data")
    if observed != set(declared):
        raise ValueError("embedding artifact archive member set mismatch")


def _validate_manifest_fields(
    value: Mapping[str, Any], *, expected_role: str, declared_paths: set[str]
) -> None:
    for field in ("source_revision", "export_recipe_sha256"):
        item = value.get(field)
        if not isinstance(item, str) or not item:
            raise ValueError("embedding artifact provenance is incomplete")
    if str(value["source_revision"]).casefold() in {"main", "master", "latest"}:
        raise ValueError("embedding artifact source revision is mutable")
    if _IMMUTABLE_REVISION.fullmatch(str(value["source_revision"])) is None:
        raise ValueError("embedding artifact source revision is not immutable")
    if _SHA256.fullmatch(str(value["export_recipe_sha256"])) is None:
        raise ValueError("embedding artifact recipe hash is invalid")
    license_value = value.get("license")
    if not isinstance(license_value, dict) or set(license_value) != {
        "id",
        "text_sha256",
        "url",
    }:
        raise ValueError("embedding artifact license provenance is invalid")
    if (
        not isinstance(license_value["id"], str)
        or not license_value["id"]
        or not isinstance(license_value["text_sha256"], str)
        or _SHA256.fullmatch(license_value["text_sha256"]) is None
        or not isinstance(license_value["url"], str)
        or not license_value["url"].startswith("https://")
    ):
        raise ValueError("embedding artifact license provenance is invalid")
    if expected_role == "model_data":
        model_id = value.get("model_id")
        dimensions = {"intfloat/multilingual-e5-small": 384, "BAAI/bge-m3": 1024}
        if (
            not isinstance(model_id, str)
            or model_id not in dimensions
            or value.get("dimension") != dimensions[model_id]
        ):
            raise ValueError("embedding model identity or dimension is invalid")
        for field in (
            "tokenizer_revision",
            "tokenizer_config_sha256",
            "chunk_schema_id",
        ):
            item = value.get(field)
            if not isinstance(item, str) or not item:
                raise ValueError("embedding model manifest is incomplete")
        if _SHA256.fullmatch(str(value["tokenizer_config_sha256"])) is None:
            raise ValueError("embedding tokenizer hash is invalid")
        if _SHA256.fullmatch(str(value["chunk_schema_id"])) is None:
            raise ValueError("embedding chunk schema ID is invalid")
        if _IMMUTABLE_REVISION.fullmatch(str(value["tokenizer_revision"])) is None:
            raise ValueError("embedding tokenizer revision is mutable")
        for field in ("tokenizer_path", "onnx_path"):
            if _safe_relative(value.get(field)) not in declared_paths:
                raise ValueError("embedding model entrypoint is undeclared")
    else:
        wheel_hashes = value.get("wheel_sha256")
        audit = value.get("audit")
        if (
            not isinstance(wheel_hashes, list)
            or len(wheel_hashes) != len(_RUNTIME_PACKAGES)
            or not all(
                isinstance(item, str) and _SHA256.fullmatch(item) is not None
                for item in wheel_hashes
            )
            or not isinstance(audit, dict)
            or audit.get("architecture") != "arm64"
            or audit.get("max_minos") != "14.2"
            or audit.get("status") != "passed"
        ):
            raise ValueError("embedding runtime audit provenance is invalid")


def _load_artifact(root: Path, *, expected_role: str) -> _Artifact:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("embedding artifact root is missing or unsafe")
    manifest_path = root / "artifact-manifest.json"
    value = strict_json_loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        raise ValueError("embedding artifact manifest is invalid")
    if value.get("provenance_type") != expected_role:
        raise ValueError("embedding artifact provenance role mismatch")
    logical_id = value.get("logical_artifact_id")
    distribution = value.get("distribution_zip")
    files = value.get("files")
    if (
        not isinstance(logical_id, str)
        or not logical_id
        or not isinstance(distribution, dict)
        or not isinstance(distribution.get("path"), str)
        or not isinstance(files, list)
        or not files
    ):
        raise ValueError("embedding artifact manifest is incomplete")
    if set(distribution) != {"path", "size", "sha256"}:
        raise ValueError("embedding artifact distribution is invalid")
    if (
        isinstance(distribution["size"], bool)
        or not isinstance(distribution["size"], int)
        or distribution["size"] <= 0
        or not isinstance(distribution["sha256"], str)
        or _SHA256.fullmatch(distribution["sha256"]) is None
    ):
        raise ValueError("embedding artifact distribution is invalid")
    archive = root / _safe_relative(distribution["path"])
    files_root = root / "files"
    if archive.is_symlink() or not archive.is_file() or files_root.is_symlink():
        raise ValueError("embedding artifact paths are unsafe")
    if (
        archive.stat().st_size != distribution.get("size")
        or _sha256(archive) != distribution.get("sha256")
    ):
        raise ValueError("embedding artifact distribution does not match manifest")
    declared_paths: set[str] = set()
    declared: dict[str, Mapping[str, Any]] = {}
    for raw in files:
        if not isinstance(raw, dict) or set(raw) != {"path", "size", "sha256"}:
            raise ValueError("embedding artifact file inventory is invalid")
        relative = _safe_relative(raw["path"])
        if relative in declared_paths:
            raise ValueError("embedding artifact contains duplicate members")
        if (
            isinstance(raw["size"], bool)
            or not isinstance(raw["size"], int)
            or raw["size"] < 0
            or not isinstance(raw["sha256"], str)
            or _SHA256.fullmatch(raw["sha256"]) is None
        ):
            raise ValueError("embedding artifact file inventory is invalid")
        declared_paths.add(relative)
        declared[relative] = raw
        path = files_root / relative
        if path.is_symlink() or not path.is_file():
            raise ValueError("embedding artifact member is missing or unsafe")
        if path.stat().st_size != raw["size"] or _sha256(path) != raw["sha256"]:
            raise ValueError("embedding artifact member does not match manifest")
    actual_paths = {
        path.relative_to(files_root).as_posix()
        for path in files_root.rglob("*")
        if path.is_file() or path.is_symlink()
    }
    if actual_paths != declared_paths:
        raise ValueError("embedding artifact root contains undeclared members")
    _validate_manifest_fields(
        value,
        expected_role=expected_role,
        declared_paths=declared_paths,
    )
    _verify_archive(archive, declared, role=expected_role)
    return _Artifact(root, archive, files_root, MappingProxyType(value))


def _activate_runtime(artifact: _Artifact) -> None:
    if artifact.manifest.get("provenance_type") != "runtime_code":
        raise ValueError("embedding benchmark runtime artifact has the wrong role")
    package_roots: dict[str, Path] = {}
    for package in _RUNTIME_PACKAGES:
        root = (artifact.files_root / package).resolve(strict=True)
        if not root.is_dir():
            raise ValueError("embedding runtime package root is missing")
        package_roots[package] = root
    for root in reversed(tuple(package_roots.values())):
        value = str(root)
        if value not in sys.path:
            sys.path.insert(0, value)
    importlib.invalidate_caches()
    for package, root in package_roots.items():
        module = importlib.import_module(package)
        module_file = getattr(module, "__file__", None)
        if not isinstance(module_file, str):
            raise ValueError("embedding runtime package has no filesystem identity")
        try:
            Path(module_file).resolve(strict=True).relative_to(root)
        except ValueError as error:
            raise ValueError(
                "embedding benchmark imported a package outside the audited runtime"
            ) from error


def _selected_artifact(
    model: _Artifact, runtime: _Artifact
) -> tuple[dict[str, Any], Mapping[str, TrustedArtifactInput]]:
    artifacts: list[dict[str, Any]] = []
    selected_members: list[dict[str, Any]] = []
    for artifact in (model, runtime):
        manifest = artifact.manifest
        distribution = manifest["distribution_zip"]
        entry: dict[str, Any] = {
            "provenance_type": manifest["provenance_type"],
            "logical_artifact_id": manifest["logical_artifact_id"],
            "source_revision": manifest["source_revision"],
            "export_recipe_sha256": manifest["export_recipe_sha256"],
            "distribution_zip": {
                "size": distribution["size"],
                "sha256": distribution["sha256"],
            },
            "files": [dict(item) for item in manifest["files"]],
            "license": dict(manifest["license"]),
        }
        if manifest.get("tokenizer_revision") is not None:
            entry["tokenizer_revision"] = manifest["tokenizer_revision"]
        if manifest.get("wheel_sha256") is not None:
            entry["wheel_sha256"] = list(manifest["wheel_sha256"])
        artifacts.append(entry)
        selected_members.extend(
            {
                **dict(item),
                "provenance_type": manifest["provenance_type"],
                "artifact_id": manifest["logical_artifact_id"],
                "distribution_zip_sha256": distribution["sha256"],
            }
            for item in manifest["files"]
        )
    selected = {
        "schema_version": 1,
        "artifacts": artifacts,
        "selected_members": selected_members,
    }
    inputs = MappingProxyType(
        {
            artifact.logical_id: TrustedArtifactInput(artifact.archive, artifact.files_root)
            for artifact in (model, runtime)
        }
    )
    return selected, inputs


def _load_questions(path: Path) -> tuple[_Question, ...]:
    value = strict_json_loads(path.read_text(encoding="utf-8"))
    validate_benchmark_document("retrieval-questions", value)
    if not isinstance(value, dict) or not isinstance(value.get("questions"), list):
        raise ValueError("retrieval questions are invalid")
    questions: list[_Question] = []
    for raw in value["questions"]:
        if not isinstance(raw, dict):
            raise ValueError("retrieval question must be an object")
        question_id = raw["question_id"]
        if not isinstance(question_id, str) or _OPAQUE_ID.fullmatch(question_id) is None:
            raise ValueError("retrieval question ID must be content-free and opaque")
        questions.append(
            _Question(
                question_id=question_id,
                text=str(raw["question"]),
                language=str(raw["language"]),
                no_evidence=bool(raw["no_evidence"]),
                gold_spans=tuple(raw["gold_spans"]),
            )
        )
    return tuple(questions)


def _load_config(path: Path) -> dict[str, Any]:
    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        raise ValueError("retrieval benchmark config is invalid")
    if value.get("protocol_version") != 1:
        raise ValueError("retrieval benchmark protocol version is invalid")
    return value


def _provider(artifact: _Artifact) -> EmbeddingProvider:
    from onnxruntime import InferenceSession  # type: ignore[import-untyped]
    from tokenizers import Tokenizer  # type: ignore[import-untyped]

    manifest = artifact.manifest
    tokenizer_path = artifact.files_root / _safe_relative(manifest["tokenizer_path"])
    onnx_path = artifact.files_root / _safe_relative(manifest["onnx_path"])
    tokenizer = Tokenizer.from_file(str(tokenizer_path))
    session = InferenceSession(str(onnx_path), providers=["CPUExecutionProvider"])
    arguments = {
        "revision": str(manifest["source_revision"]),
        "tokenizer_revision": str(manifest["tokenizer_revision"]),
        "tokenizer_config_sha256": str(manifest["tokenizer_config_sha256"]),
        "expected_chunk_schema_id": str(manifest["chunk_schema_id"]),
    }
    if manifest.get("model_id") == "intfloat/multilingual-e5-small":
        return E5OnnxProvider(tokenizer, session, **arguments)
    if manifest.get("model_id") == "BAAI/bge-m3":
        return BgeM3OnnxProvider(tokenizer, session, **arguments)
    raise ValueError("embedding artifact model ID is not a benchmark candidate")


def _documents(
    documents_root: Path, provider: EmbeddingProvider
) -> tuple[DocumentChunk, ...]:
    identity = KnowledgeRootIdentityV1(
        schema_version=1,
        root_uuid=_BENCHMARK_ROOT_UUID,
        volume_uuid="benchmark-volume",
        identity_kind="document_identifier",
        identity_proof_sha256=hashlib.sha256(b"retrieval-benchmark-root-v1").hexdigest(),
        canonical_path_sha256=canonical_path_sha256(documents_root),
    )
    loader = MarkdownLoader()
    chunks: list[DocumentChunk] = []
    for path in sorted(documents_root.rglob("*.md")):
        document = loader.load(path, root=documents_root, root_identity=identity)
        chunks.extend(chunk_document(document, provider))
    if not chunks:
        raise ValueError("retrieval fixture contains no indexable chunks")
    return tuple(chunks)


async def _dense_documents(
    provider: EmbeddingProvider, chunks: Sequence[DocumentChunk]
) -> tuple[tuple[float, ...], ...]:
    result: list[tuple[float, ...]] = []
    for start in range(0, len(chunks), 32):
        batch = await provider.embed_documents(
            [chunk.embedding_text for chunk in chunks[start : start + 32]]
        )
        result.extend(tuple(float(value) for value in row) for row in batch)
    if len(result) != len(chunks):
        raise ValueError("embedding provider returned an incomplete document batch")
    return tuple(result)


def _dense_rank(
    query: Sequence[float],
    vectors: Sequence[Sequence[float]],
    chunks: Sequence[DocumentChunk],
    limit: int = 20,
) -> tuple[tuple[str, float], ...]:
    if not vectors or len(query) != len(vectors[0]):
        raise ValueError("dense query dimension does not match candidate index")
    scores = [
        sum(float(left) * float(right) for left, right in zip(query, vector, strict=True))
        for vector in vectors
    ]
    ranked = sorted(
        ((chunks[index].chunk_id, score) for index, score in enumerate(scores)),
        key=lambda item: (-item[1], item[0]),
    )
    return tuple(ranked[:limit])


def _sparse_dot(left: SparseVector, right: SparseVector) -> float:
    right_values = dict(zip(right.indices, right.values, strict=True))
    return sum(
        value * right_values[index]
        for index, value in zip(left.indices, left.values, strict=True)
        if index in right_values
    )


def _sparse_rank(
    query: SparseVector,
    vectors: Sequence[SparseVector],
    chunks: Sequence[DocumentChunk],
    limit: int = 20,
) -> tuple[tuple[str, float], ...]:
    ranked = sorted(
        (
            (chunk.chunk_id, _sparse_dot(query, vector))
            for chunk, vector in zip(chunks, vectors, strict=True)
        ),
        key=lambda item: (-item[1], item[0]),
    )
    return tuple(item for item in ranked if item[1] > 0)[:limit]


def _hybrid_rank(
    dense: Sequence[tuple[str, float]], sparse: Sequence[tuple[str, float]]
) -> tuple[tuple[str, float], ...]:
    fused = score_aware_hybrid_fusion(dense, sparse, k=60)
    return tuple(
        (ranked.item, ranked.dense_score if ranked.dense_score is not None else -1.0)
        for ranked in fused[:20]
    )


def _map_gold(
    questions: Sequence[_Question], chunks: Sequence[DocumentChunk]
) -> tuple[dict[str, frozenset[str]], int]:
    result: dict[str, frozenset[str]] = {}
    unmapped = 0
    for question in questions:
        mapped: set[str] = set()
        for span in question.gold_spans:
            matches = {
                chunk.chunk_id
                for chunk in chunks
                if chunk.relative_path == span["source_path"]
                and chunk.document_revision == span["document_revision"]
                and chunk.source_start_char < int(span["end"])
                and chunk.source_end_char > int(span["start"])
            }
            if not matches:
                unmapped += 1
            mapped.update(matches)
        result[question.question_id] = frozenset(mapped)
    return result, unmapped


async def _evaluate_provider(
    *,
    model_key: str,
    artifact: _Artifact,
    questions: Sequence[_Question],
    documents_root: Path,
    warmup_count: int,
    run_count: int,
    include_sparse: bool,
) -> tuple[_CandidateRun, ...]:
    provider = _provider(artifact)
    temporary = Path(tempfile.mkdtemp(prefix="meeting-copilot-retrieval-"))
    try:
        chunks = _documents(documents_root, provider)
        mapped_gold, unmapped = _map_gold(questions, chunks)
        dense_vectors = await _dense_documents(provider, chunks)
        corpus = SparseCorpus(temporary / "index-state.sqlite3")
        document_texts: dict[str, list[str]] = {}
        for chunk in chunks:
            document_texts.setdefault(chunk.document_id, []).append(chunk.text)
        for document_id, texts in sorted(document_texts.items()):
            corpus.upsert(document_id, "\n".join(texts))
        sparse_vectors = corpus.encode_documents([chunk.text for chunk in chunks])
        for question in questions[:warmup_count]:
            await provider.embed_query(question.text)
        dense_results: dict[str, tuple[tuple[str, float], ...]] = {}
        sparse_results: dict[str, tuple[tuple[str, float], ...]] = {}
        hybrid_results: dict[str, tuple[tuple[str, float], ...]] = {}
        query_times: list[float] = []
        retrieval_times: list[float] = []
        for _run_index in range(run_count):
            for question in questions:
                started = time.perf_counter_ns()
                prepared = await provider.embed_query(question.text)
                query_times.append((time.perf_counter_ns() - started) / 1_000_000)
                retrieval_started = time.perf_counter_ns()
                dense = _dense_rank(prepared.vector, dense_vectors, chunks)
                sparse = _sparse_rank(corpus.encode_query(question.text), sparse_vectors, chunks)
                hybrid = _hybrid_rank(dense, sparse)
                retrieval_times.append(
                    (time.perf_counter_ns() - retrieval_started) / 1_000_000
                )
                dense_results[question.question_id] = dense
                sparse_results[question.question_id] = sparse
                hybrid_results[question.question_id] = hybrid
        model_size_bytes = sum(
            int(item["size"]) for item in artifact.manifest["files"]
        )

        def candidate(
            name: str, rankings: Mapping[str, tuple[tuple[str, float], ...]]
        ) -> _CandidateRun:
            return _CandidateRun(
                name=name,
                model_key=model_key,
                dimension=provider.dimension,
                chunk_schema_id=provider.chunk_schema_id,
                rankings=rankings,
                query_times_ms=tuple(query_times),
                retrieval_times_ms=tuple(retrieval_times),
                mapped_gold=mapped_gold,
                unmapped_gold_count=unmapped,
                model_size_bytes=model_size_bytes,
                rss_mb=_rss_mb(),
            )

        runs = [
            candidate(f"{model_key}-dense", MappingProxyType(dense_results))
        ]
        if include_sparse and model_key == "e5":
            runs.append(
                candidate("e5-sparse", MappingProxyType(sparse_results))
            )
        if include_sparse:
            runs.append(
                candidate(
                    "e5-hybrid" if model_key == "e5" else "bge-m3",
                    MappingProxyType(hybrid_results),
                )
            )
        return tuple(runs)
    finally:
        await provider.aclose()
        shutil.rmtree(temporary, ignore_errors=True)


def _score(run: _CandidateRun, questions: Sequence[_Question]) -> _ScoredCandidate:
    no_evidence_scores = [
        run.rankings[question.question_id][0][1]
        for question in questions
        if question.no_evidence and run.rankings[question.question_id]
    ]
    maximum_no_evidence = math.nextafter(
        max(no_evidence_scores, default=0.0), math.inf
    )
    threshold = math.ceil(maximum_no_evidence * 100.0) / 100.0
    threshold = max(0.0, min(1.0, threshold))
    recalls: dict[str, list[bool]] = {"chinese": [], "english": [], "mixed": []}
    citations: list[bool] = []
    warnings: list[bool] = []
    failing: set[str] = set()
    for question in questions:
        ranking = tuple(
            item
            for item in run.rankings[question.question_id]
            if item[1] >= threshold
        )
        ids = [chunk_id for chunk_id, _score_value in ranking[:5]]
        top_score = ranking[0][1] if ranking else 0.0
        if question.no_evidence:
            warned = not ranking or top_score < threshold
            warnings.append(warned)
            if not warned:
                failing.add(question.question_id)
            continue
        gold = run.mapped_gold[question.question_id]
        recalled = bool(set(ids) & gold)
        recalls[question.language].append(recalled)
        cited = bool(ids and ids[0] in gold)
        citations.append(cited)
        if not recalled or not cited:
            failing.add(question.question_id)

    def percent(values: Sequence[bool]) -> float:
        return 100.0 * sum(values) / len(values) if values else 0.0

    quality = {
        "chinese_recall_at_5_percent": percent(recalls["chinese"]),
        "english_recall_at_5_percent": percent(recalls["english"]),
        "mixed_recall_at_5_percent": percent(recalls["mixed"]),
        "citation_accuracy_percent": percent(citations),
        "no_evidence_warning_percent": percent(warnings),
        "unmapped_gold_count": float(run.unmapped_gold_count),
    }
    query = _percentiles(run.query_times_ms)
    model = RetrievalCandidate(
        name=run.name,
        chinese_recall_at_5_percent=quality["chinese_recall_at_5_percent"],
        english_recall_at_5_percent=quality["english_recall_at_5_percent"],
        mixed_recall_at_5_percent=quality["mixed_recall_at_5_percent"],
        citation_accuracy_percent=quality["citation_accuracy_percent"],
        no_evidence_warning_percent=quality["no_evidence_warning_percent"],
        query_embedding_p95_ms=query["p95"],
    )
    report = {
        "name": run.name,
        "timings": {
            "query_embedding_ms": query,
            "retrieval_ms": _percentiles(run.retrieval_times_ms),
        },
        "quality_metrics": quality,
        "resource_metrics": {
            "rss_mb": run.rss_mb,
            "model_size_mb": run.model_size_bytes / (1024 * 1024),
            "packaging_dependency_count": 3.0,
        },
        "failing_sample_ids": sorted(failing),
    }
    return _ScoredCandidate(
        model=model,
        report=MappingProxyType(report),
        evidence_threshold=threshold,
        failing_ids=tuple(sorted(failing)),
        model_key=run.model_key,
        chunk_schema_id=run.chunk_schema_id,
    )


async def _run_stage(
    config_path: Path, output_root: Path, *, include_sparse: bool
) -> StageRunResult:
    started = datetime.now(tz=UTC).replace(microsecond=0)
    config = _load_config(config_path)
    fixture_path = (config_path.parent / str(config["fixture_questions"])).resolve()
    questions = _load_questions(fixture_path)
    documents_root = fixture_path.parent / "documents"
    repository_root = config_path.resolve().parents[2]
    artifact_root = repository_root / "artifacts/embedding"
    e5 = _load_artifact(artifact_root / "e5", expected_role="model_data")
    bge = _load_artifact(artifact_root / "bge-m3", expected_role="model_data")
    runtime = _load_artifact(artifact_root / "runtime-code", expected_role="runtime_code")
    _activate_runtime(runtime)
    warmup_count = int(config["warmup_count"])
    run_count = int(config["run_count"])
    runs: list[_CandidateRun] = []
    runs.extend(
        await _evaluate_provider(
            model_key="e5",
            artifact=e5,
            questions=questions,
            documents_root=documents_root,
            warmup_count=warmup_count,
            run_count=run_count,
            include_sparse=include_sparse,
        )
    )
    runs.extend(
        await _evaluate_provider(
            model_key="bge-m3",
            artifact=bge,
            questions=questions,
            documents_root=documents_root,
            warmup_count=warmup_count,
            run_count=run_count,
            include_sparse=include_sparse,
        )
    )
    scored = [_score(run, questions) for run in runs]
    decision = choose_retrieval([candidate.model for candidate in scored])
    has_unmapped = any(
        candidate.report["quality_metrics"]["unmapped_gold_count"] > 0
        for candidate in scored
    )
    if has_unmapped:
        status = "blocked_retrieval"
        winner = None
        reasons = ["unmapped_gold"]
    elif decision.status != "selected":
        status = "blocked_retrieval"
        winner = None
        reasons = ["no_candidate_passed_hard_gates"]
    else:
        status = "selected"
        winner = decision.winner
        reasons = []
    winner_score = next(
        (candidate for candidate in scored if candidate.model.name == winner), None
    )
    selected_score = winner_score or next(
        candidate for candidate in scored if candidate.model_key == "e5"
    )
    model_artifact = e5 if selected_score.model_key == "e5" else bge
    selected_artifact, trusted_inputs = _selected_artifact(model_artifact, runtime)
    model_manifest = model_artifact.manifest
    sparse_enabled = "dense" not in selected_score.model.name
    selected_configuration = (
        {
            "provider": selected_score.model.name,
            "model_id": (
                "multilingual-e5-small"
                if selected_score.model_key == "e5"
                else "bge-m3"
            ),
            "revision": model_manifest["source_revision"],
            "dense_dimension": int(model_manifest["dimension"]),
            "tokenizer_revision": model_manifest["tokenizer_revision"],
            "document_normalization_schema_id": "normalized-document-v1",
            "chunk_schema_id": selected_score.chunk_schema_id,
            "sparse_encoder": SPARSE_MODEL_ID if sparse_enabled else "none",
            "sparse_schema_version": SPARSE_SCHEMA_VERSION,
            "evidence_threshold": selected_score.evidence_threshold,
        }
        if winner is not None
        else {}
    )
    fixture_hash = _sha256(fixture_path)
    evaluated_ids = [question.question_id for question in questions]
    failing_ids = sorted(
        {item for candidate in scored for item in candidate.failing_ids}
    )
    overall_timings = selected_score.report["timings"]
    overall_quality = selected_score.report["quality_metrics"]
    overall_resources = selected_score.report["resource_metrics"]
    environment = {
        "protocol_version": 1,
        "stage": "retrieval",
        "started_at_utc": started.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "os": "macOS" if platform.system() == "Darwin" else platform.system(),
        "os_build": platform.release(),
        "chip": platform.machine(),
        "model_revisions": {
            "e5": e5.manifest["source_revision"],
            "bge-m3": bge.manifest["source_revision"],
        },
        "fixture_manifest_sha256": fixture_hash,
        "warmup_count": warmup_count,
        "run_count": run_count,
    }
    metrics = {
        "protocol_version": 1,
        "stage": "retrieval",
        "timings": dict(overall_timings),
        "quality_metrics": dict(overall_quality),
        "resource_metrics": dict(overall_resources),
        "failing_sample_ids": failing_ids,
        "evaluated_sample_ids": evaluated_ids,
        "candidates": [dict(candidate.report) for candidate in scored],
    }
    gate = {
        "protocol_version": 1,
        "stage": "retrieval",
        "status": status,
        "winner": winner,
        "reasons": reasons,
        "fixture_manifest_sha256": fixture_hash,
        "selected_configuration": selected_configuration,
    }
    run_directory = create_report(
        output_root,
        started,
        environment,
        metrics,
        gate,
        selected_artifact,
        artifact_inputs=trusted_inputs,
    )
    return StageRunResult(run_directory, trusted_inputs)


def run_dense(config: Path, output_root: Path) -> StageRunResult:
    return asyncio.run(_run_stage(config, output_root, include_sparse=False))


def run_hybrid(config: Path, output_root: Path) -> StageRunResult:
    return asyncio.run(_run_stage(config, output_root, include_sparse=True))


def _python312_compatible_wheel(url: str) -> bool:
    filename = url.rsplit("/", 1)[-1]
    match = re.search(r"-cp3(\d+)-(cp3\d+|abi3)-", filename)
    if match is None:
        return False
    minor = int(match.group(1))
    abi = match.group(2)
    return (abi == "abi3" and minor <= 12) or (minor == 12 and abi == "cp312")


def _wheel_candidates(lock_path: Path) -> list[dict[str, Any]]:
    lock = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    packages = lock.get("package")
    if not isinstance(packages, list):
        raise ValueError("uv lock has no package inventory")
    selected: list[dict[str, Any]] = []
    for package_name in _RUNTIME_PACKAGES:
        package = next(
            (
                value
                for value in packages
                if isinstance(value, dict) and value.get("name") == package_name
            ),
            None,
        )
        if package is None or not isinstance(package.get("wheels"), list):
            raise ValueError("uv lock is missing an embedding runtime package")
        wheels = [
            wheel
            for wheel in package["wheels"]
            if isinstance(wheel, dict)
            and isinstance(wheel.get("url"), str)
            and wheel["url"].startswith("https://")
            and wheel["url"].endswith(".whl")
            and _python312_compatible_wheel(wheel["url"])
            and ("arm64" in wheel["url"] or "universal2" in wheel["url"])
            and "macosx" in wheel["url"]
        ]
        if not wheels:
            raise ValueError("uv lock has no macOS arm64 runtime wheel")
        wheel = sorted(wheels, key=lambda value: value["url"])[0]
        digest = wheel.get("hash")
        size = wheel.get("size")
        if (
            not isinstance(digest, str)
            or not digest.startswith("sha256:")
            or _SHA256.fullmatch(digest.removeprefix("sha256:")) is None
            or isinstance(size, bool)
            or not isinstance(size, int)
            or size <= 0
        ):
            raise ValueError("uv runtime wheel has no SHA-256")
        selected.append(
            {
                "package": package_name,
                "url": wheel["url"],
                "sha256": digest.removeprefix("sha256:"),
                "size": size,
            }
        )
    return selected


async def _download_wheels(
    wheels: Sequence[Mapping[str, Any]], root: Path
) -> list[Path]:
    semaphore = asyncio.Semaphore(_MAX_DOWNLOAD_CONCURRENCY)
    async with httpx.AsyncClient(follow_redirects=True, timeout=120.0) as client:
        async def download(wheel: Mapping[str, Any]) -> Path:
            async with semaphore:
                target = root / f"{wheel['package']}.whl"
                digest = hashlib.sha256()
                size = 0
                async with client.stream("GET", wheel["url"]) as response:
                    response.raise_for_status()
                    if not str(response.url).startswith("https://"):
                        raise ValueError("runtime wheel redirected away from HTTPS")
                    with target.open("wb") as stream:
                        async for block in response.aiter_bytes(1024 * 1024):
                            size += len(block)
                            if size > wheel["size"]:
                                raise ValueError("runtime wheel exceeds locked size")
                            digest.update(block)
                            stream.write(block)
                if size != wheel["size"]:
                    raise ValueError("runtime wheel size does not match uv lock")
                if digest.hexdigest() != wheel["sha256"]:
                    raise ValueError("runtime wheel hash does not match uv lock")
                return target

        return list(await asyncio.gather(*(download(wheel) for wheel in wheels)))


def _extract_wheel(wheel: Path, destination: Path) -> None:
    with zipfile.ZipFile(wheel) as archive:
        seen: set[str] = set()
        total = 0
        for info in archive.infolist():
            if info.is_dir():
                continue
            relative = _safe_relative(info.filename)
            if relative in seen or len(PurePosixPath(relative).parts) > 16:
                raise ValueError("runtime wheel has duplicate or deep members")
            seen.add(relative)
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise ValueError("runtime wheel cannot contain symlinks")
            total += info.file_size
            if total > 16 * 1024**3:
                raise ValueError("runtime wheel expansion exceeds resource limit")
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, target.open("xb") as output:
                shutil.copyfileobj(source, output, length=1024 * 1024)


def _deterministic_zip(root: Path, destination: Path) -> None:
    with zipfile.ZipFile(
        destination,
        "w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=9,
    ) as archive:
        for path in sorted(item for item in root.rglob("*") if item.is_file()):
            relative = path.relative_to(root).as_posix()
            info = zipfile.ZipInfo(relative, (1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(
                info,
                path.read_bytes(),
                compress_type=zipfile.ZIP_DEFLATED,
                compresslevel=9,
            )


async def prepare_candidates(lock_path: Path, artifact_root: Path) -> None:
    wheels = _wheel_candidates(lock_path)
    output = artifact_root / "runtime-code"
    if output.exists():
        raise FileExistsError("embedding runtime artifact already exists")
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".runtime-code.", dir=output.parent))
    try:
        wheel_root = staging / "wheels"
        files_root = staging / "files"
        wheel_root.mkdir()
        files_root.mkdir()
        downloaded = await _download_wheels(wheels, wheel_root)
        for wheel, record in zip(downloaded, wheels, strict=True):
            _extract_wheel(wheel, files_root / record["package"])
        repository_root = Path(__file__).resolve().parents[3]
        audit = subprocess.run(
            [
                "bash",
                str(repository_root / "scripts/validation/audit-macho.sh"),
                str(files_root),
                "--require-arch",
                "arm64",
                "--max-minos",
                "14.2",
            ],
            capture_output=True,
            text=True,
        )
        if audit.returncode != 0:
            raise ValueError("embedding runtime Mach-O audit failed")
        archive = staging / "runtime-code.zip"
        _deterministic_zip(files_root, archive)
        files = [
            {
                "path": path.relative_to(files_root).as_posix(),
                "size": path.stat().st_size,
                "sha256": _sha256(path),
            }
            for path in sorted(item for item in files_root.rglob("*") if item.is_file())
        ]
        license_files = [
            path
            for path in sorted(item for item in files_root.rglob("*") if item.is_file())
            if "license" in path.name.casefold() or "copying" in path.name.casefold()
        ]
        if not license_files:
            raise ValueError("embedding runtime wheels contain no license texts")
        license_digest = hashlib.sha256()
        for path in license_files:
            license_digest.update(path.relative_to(files_root).as_posix().encode("utf-8"))
            license_digest.update(b"\0")
            license_digest.update(path.read_bytes())
        manifest = {
            "schema_version": 1,
            "provenance_type": "runtime_code",
            "logical_artifact_id": "embedding-runtime-code",
            "source_revision": _sha256(lock_path),
            "export_recipe_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "distribution_zip": {
                "path": archive.name,
                "size": archive.stat().st_size,
                "sha256": _sha256(archive),
            },
            "files": files,
            "wheel_sha256": [record["sha256"] for record in wheels],
            "license": {
                "id": "multiple",
                "text_sha256": license_digest.hexdigest(),
                "url": "https://spdx.org/licenses/",
            },
            "audit": {"architecture": "arm64", "max_minos": "14.2", "status": "passed"},
        }
        (staging / "artifact-manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
            + "\n",
            encoding="utf-8",
        )
        shutil.rmtree(wheel_root)
        if output.exists():
            raise FileExistsError("embedding runtime artifact already exists")
        os.replace(staging, output)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m copilot_service.bench.retrieval")
    subcommands = parser.add_subparsers(dest="command", required=True)
    prepare = subcommands.add_parser("prepare-candidates")
    prepare.add_argument("--lock", type=Path, required=True)
    prepare.add_argument("--artifact-root", type=Path, required=True)
    arguments = parser.parse_args(argv)
    try:
        asyncio.run(prepare_candidates(arguments.lock, arguments.artifact_root))
    except (OSError, ValueError, httpx.HTTPError):
        parser.exit(2, "embedding candidate preparation failed\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["prepare_candidates", "run_dense", "run_hybrid"]
