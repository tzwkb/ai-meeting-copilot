import hashlib
import json
import re
import wave
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from copilot_service.bench.gold_mapping import canonical_path_collisions, canonical_source_path
from copilot_service.knowledge.normalization import NormalizedDocumentV1

_SHA256 = re.compile(r"[0-9a-f]{64}")
_LANGUAGES = ("chinese", "english", "mixed")
_SCENARIO_COUNTS = {
    "normal": 30,
    "accent_low_volume": 10,
    "term_number": 10,
    "correction_overlap": 10,
}
_RIGHTS_BASES = {"public_license", "employee_consent", "reconstructed_fixture"}
_ASR_KEYS = {
    "sample_id",
    "audio_path",
    "audio_sha256",
    "transcript_sha256",
    "language",
    "scenario",
    "rights_basis",
    "consent_record_id",
}
_QUESTION_KEYS = {
    "question_id",
    "question",
    "language",
    "no_evidence",
    "gold_spans",
}
_GOLD_KEYS = {
    "normalization_schema_id",
    "source_path",
    "document_revision",
    "heading_path",
    "start",
    "end",
    "span_sha256",
}
_CONSENT_KEYS = {
    "schema_version",
    "consent_record_id",
    "rights_basis",
    "evidence_sha256",
    "reviewed_at",
}


@dataclass(frozen=True, slots=True)
class FixtureValidationResult:
    status: str
    missing_counts: dict[str, int]
    manifest_sha256: dict[str, str]


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _load_object(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("manifest must contain a JSON object")
    return value


def _increment(counts: Counter[str], key: str, amount: int = 1) -> None:
    if amount > 0:
        counts[key] += amount


def _validate_wav(path: Path) -> bool:
    try:
        with wave.open(str(path), "rb") as audio:
            return (
                audio.getnchannels() == 1
                and audio.getframerate() == 16_000
                and audio.getsampwidth() == 2
                and audio.getcomptype() == "NONE"
            )
    except (EOFError, wave.Error):
        return False


def _safe_child(root: Path, relative: str) -> Path | None:
    try:
        canonical = canonical_source_path(relative)
        candidate = (root / canonical).resolve(strict=True)
        candidate.relative_to(root.resolve(strict=True))
    except (FileNotFoundError, ValueError):
        return None
    return candidate


def _contains_symlink(root: Path, relative: str) -> bool:
    current = root
    try:
        parts = Path(canonical_source_path(relative)).parts
    except ValueError:
        return False
    for part in parts:
        current /= part
        if current.is_symlink():
            return True
    return False


def _validate_consent(
    asr_root: Path,
    consent_record_id: object,
    rights_basis: object,
    counts: Counter[str],
) -> None:
    if not isinstance(consent_record_id, str) or not consent_record_id:
        return
    relative = f"consent/{consent_record_id}.json"
    evidence = _safe_child(asr_root, relative)
    if evidence is None or _contains_symlink(asr_root, relative):
        counts["missing_consent_evidence"] += 1
        return
    try:
        value = _load_object(evidence)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        counts["invalid_consent_evidence"] += 1
        return
    if (
        set(value) != _CONSENT_KEYS
        or value.get("schema_version") != 1
        or value.get("consent_record_id") != consent_record_id
        or value.get("rights_basis") != rights_basis
        or not _is_hash(value.get("evidence_sha256"))
        or not isinstance(value.get("reviewed_at"), str)
        or not value["reviewed_at"]
    ):
        counts["invalid_consent_evidence"] += 1


def _is_hash(value: object) -> bool:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _validate_asr(path: Path, counts: Counter[str]) -> None:
    try:
        manifest = _load_object(path)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        counts["invalid_asr_manifest"] += 1
        return
    if set(manifest) != {"schema_version", "samples"} or manifest.get("schema_version") != 1:
        counts["invalid_asr_manifest"] += 1
        return
    samples = manifest.get("samples")
    if not isinstance(samples, list):
        counts["invalid_asr_manifest"] += 1
        return
    _increment(counts, "asr_rows", 180 - len(samples))
    if len(samples) > 180:
        counts["excess_asr_rows"] += len(samples) - 180

    ids: list[str] = []
    buckets: Counter[tuple[str, str]] = Counter()
    asr_root = path.parent
    for row in samples:
        if not isinstance(row, dict) or set(row) != _ASR_KEYS:
            counts["invalid_asr_rows"] += 1
            continue
        sample_id = row.get("sample_id")
        if (
            isinstance(sample_id, str)
            and sample_id
            and "/" not in sample_id
            and "\\" not in sample_id
            and "\x00" not in sample_id
        ):
            ids.append(sample_id)
        else:
            counts["invalid_sample_ids"] += 1
        language = row.get("language")
        scenario = row.get("scenario")
        if language in _LANGUAGES and scenario in _SCENARIO_COUNTS:
            buckets[(language, scenario)] += 1
        else:
            counts["invalid_asr_buckets"] += 1
        if row.get("rights_basis") not in _RIGHTS_BASES:
            counts["invalid_rights_basis"] += 1
        if not isinstance(row.get("consent_record_id"), str) or not row["consent_record_id"]:
            counts["missing_consent_records"] += 1
        _validate_consent(asr_root, row.get("consent_record_id"), row.get("rights_basis"), counts)
        for field in ("audio_sha256", "transcript_sha256"):
            value = row.get(field)
            if not isinstance(value, str) or _SHA256.fullmatch(value) is None:
                counts["invalid_fixture_hashes"] += 1

        relative_audio = row.get("audio_path")
        audio = _safe_child(asr_root, relative_audio) if isinstance(relative_audio, str) else None
        if audio is None:
            counts["missing_audio_files"] += 1
        else:
            if _sha256_file(audio) != row.get("audio_sha256"):
                counts["audio_hash_mismatches"] += 1
            if not _validate_wav(audio):
                counts["invalid_audio_format"] += 1
        if isinstance(sample_id, str):
            transcript = _safe_child(asr_root, f"transcripts/{sample_id}.txt")
            if transcript is None:
                counts["missing_transcript_files"] += 1
            elif _sha256_file(transcript) != row.get("transcript_sha256"):
                counts["transcript_hash_mismatches"] += 1

    _increment(counts, "duplicate_sample_ids", len(ids) - len(set(ids)))
    for language in _LANGUAGES:
        for scenario, expected in _SCENARIO_COUNTS.items():
            actual = buckets[(language, scenario)]
            _increment(counts, f"asr_{language}_{scenario}", expected - actual)
            if actual > expected:
                counts["excess_asr_buckets"] += actual - expected


def _validate_gold(
    value: object,
    documents_root: Path,
    documents: dict[str, NormalizedDocumentV1],
    counts: Counter[str],
) -> None:
    if not isinstance(value, dict):
        counts["invalid_gold_spans"] += 1
        return
    if "candidate_chunk_id" in value:
        counts["candidate_chunk_gold"] += 1
        return
    if set(value) != _GOLD_KEYS:
        counts["invalid_gold_spans"] += 1
        return
    try:
        source_path = canonical_source_path(value["source_path"])
    except (TypeError, ValueError):
        counts["invalid_gold_spans"] += 1
        return
    source = _safe_child(documents_root, source_path)
    if _contains_symlink(documents_root, source_path):
        counts["unsafe_gold_documents"] += 1
        return
    if source is None:
        counts["missing_gold_documents"] += 1
        return
    try:
        document = documents.get(source_path)
        if document is None:
            document = NormalizedDocumentV1.from_bytes(source.read_bytes())
            documents[source_path] = document
    except (OSError, UnicodeDecodeError):
        counts["invalid_gold_documents"] += 1
        return
    if value.get("normalization_schema_id") != document.schema_id:
        counts["invalid_normalization_schemas"] += 1
    if value.get("document_revision") != document.revision:
        counts["stale_document_revisions"] += 1
    start = value.get("start")
    end = value.get("end")
    if (
        not isinstance(start, int)
        or isinstance(start, bool)
        or not isinstance(end, int)
        or isinstance(end, bool)
        or start < 0
        or end <= start
        or end > len(document.text)
    ):
        counts["invalid_gold_spans"] += 1
        return
    expected_hash = hashlib.sha256(document.text[start:end].encode("utf-8")).hexdigest()
    if value.get("span_sha256") != expected_hash:
        counts["gold_span_hash_mismatches"] += 1
    heading_path = value.get("heading_path")
    if not isinstance(heading_path, list) or not all(isinstance(item, str) for item in heading_path):
        counts["invalid_heading_paths"] += 1


def _validate_retrieval(path: Path, counts: Counter[str]) -> None:
    try:
        manifest = _load_object(path)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        counts["invalid_retrieval_manifest"] += 1
        return
    if set(manifest) != {"schema_version", "questions"} or manifest.get("schema_version") != 1:
        counts["invalid_retrieval_manifest"] += 1
        return
    questions = manifest.get("questions")
    if not isinstance(questions, list):
        counts["invalid_retrieval_manifest"] += 1
        return
    _increment(counts, "retrieval_rows", 100 - len(questions))
    if len(questions) > 100:
        counts["excess_retrieval_rows"] += len(questions) - 100
    languages: Counter[str] = Counter()
    no_evidence_count = 0
    ids: list[str] = []
    documents: dict[str, NormalizedDocumentV1] = {}
    documents_root = path.parent / "documents"
    if documents_root.is_dir():
        raw_paths = [
            item.relative_to(documents_root).as_posix()
            for item in documents_root.rglob("*")
            if item.is_file() or item.is_symlink()
        ]
        _increment(
            counts,
            "canonical_document_path_collisions",
            len(canonical_path_collisions(raw_paths)),
        )
        _increment(
            counts,
            "unsafe_gold_documents",
            sum(1 for relative in raw_paths if _contains_symlink(documents_root, relative)),
        )
    for question in questions:
        if not isinstance(question, dict) or set(question) != _QUESTION_KEYS:
            counts["invalid_retrieval_questions"] += 1
            continue
        question_id = question.get("question_id")
        if isinstance(question_id, str) and question_id:
            ids.append(question_id)
        else:
            counts["invalid_question_ids"] += 1
        language = question.get("language")
        if language in _LANGUAGES:
            languages[language] += 1
        else:
            counts["invalid_retrieval_languages"] += 1
        no_evidence = question.get("no_evidence")
        gold_spans = question.get("gold_spans")
        if not isinstance(no_evidence, bool) or not isinstance(gold_spans, list):
            counts["invalid_retrieval_questions"] += 1
            continue
        if no_evidence:
            no_evidence_count += 1
            if gold_spans:
                counts["invalid_no_evidence_gold"] += 1
        elif not gold_spans:
            counts["missing_gold_spans"] += 1
        for gold in gold_spans:
            _validate_gold(gold, documents_root, documents, counts)
    _increment(counts, "duplicate_question_ids", len(ids) - len(set(ids)))
    for language in _LANGUAGES:
        _increment(counts, f"retrieval_{language}", 30 - languages[language])
    if no_evidence_count != 10:
        counts["no_evidence_questions"] += abs(10 - no_evidence_count)


def _write_gate(root: Path, result: FixtureValidationResult) -> None:
    gate = fixture_gate_path(root)
    gate.parent.mkdir(parents=True, exist_ok=True)
    temporary = gate.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(
            {
                "status": result.status,
                "missing_counts": result.missing_counts,
                "manifest_sha256": result.manifest_sha256,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n",
        encoding="utf-8",
    )
    temporary.replace(gate)


def fixture_gate_path(root: Path) -> Path:
    return root / "private/fixture-gate.json"


def validate_fixtures(root: Path, *, write_gate: bool = False) -> FixtureValidationResult:
    counts: Counter[str] = Counter()
    hashes: dict[str, str] = {}
    asr = root / "private/asr/manifest.json"
    retrieval = root / "private/retrieval/questions.json"
    if not asr.is_file():
        counts["asr_manifest"] += 1
    else:
        hashes["asr"] = _sha256_file(asr)
        _validate_asr(asr, counts)
    if not retrieval.is_file():
        counts["retrieval_questions"] += 1
    else:
        hashes["retrieval"] = _sha256_file(retrieval)
        _validate_retrieval(retrieval, counts)
    result = FixtureValidationResult(
        status="blocked_fixtures" if counts else "valid",
        missing_counts=dict(sorted(counts.items())),
        manifest_sha256=hashes,
    )
    if write_gate:
        _write_gate(root, result)
    return result
