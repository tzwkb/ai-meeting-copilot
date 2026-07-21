import hashlib
import json
import os
import re
import tempfile
import wave
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from copilot_service.bench.gold_mapping import canonical_path_collisions, canonical_source_path
from copilot_service.bench.schema_validation import validate_benchmark_document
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
_CONSENT_COMMON_KEYS = {
    "schema_version",
    "consent_record_id",
    "rights_basis",
    "retained_evidence_path",
    "retained_evidence_sha256",
    "expires_on",
    "revoked",
}
_CONSENT_BASIS_KEYS = {
    "public_license": {"license_id", "license_url", "source_revision", "licensed_material"},
    "employee_consent": {"employee_record_id", "consented_on", "consent_scope"},
    "reconstructed_fixture": {
        "reconstruction_script_sha256",
        "performer_consent_record_ids",
        "performed_on",
    },
}
_OPAQUE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_EMPLOYEE_SCOPE = {
    "benchmark_recording",
    "transcription",
    "local_processing",
    "retention",
}
_LICENSED_MATERIAL = {"audio", "transcript", "benchmark_use"}


@dataclass(frozen=True, slots=True)
class FixtureValidationResult:
    status: str
    missing_counts: dict[str, int]
    manifest_sha256: dict[str, str]


class ConsentValidationError(ValueError):
    def __init__(self, message: str, *, code: str = "invalid_consent_evidence") -> None:
        super().__init__(message)
        self.code = code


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
    try:
        validate_consent_record(
            asr_root,
            f"consent/{consent_record_id}.json",
            expected_id=consent_record_id,
            expected_basis=rights_basis,
        )
    except ConsentValidationError as error:
        counts[error.code] += 1


def _is_hash(value: object) -> bool:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _parse_date(value: object, field: str) -> date:
    if not isinstance(value, str):
        raise ConsentValidationError(f"{field} must be an ISO date")
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise ConsentValidationError(f"{field} must be an ISO date") from error


def _require_opaque_id(value: object, field: str) -> str:
    if not isinstance(value, str) or _OPAQUE_ID.fullmatch(value) is None:
        raise ConsentValidationError(f"{field} must be an opaque identifier")
    return value


def validate_consent_record(
    root: Path,
    record_relative_path: str,
    *,
    expected_id: object,
    expected_basis: object,
    as_of: date | None = None,
) -> dict[str, Any]:
    reference_date = as_of or datetime.now(UTC).date()
    try:
        canonical_record_path = canonical_source_path(record_relative_path)
    except (TypeError, ValueError) as error:
        raise ConsentValidationError("consent record path is unsafe") from error
    record_path = _safe_child(root, canonical_record_path)
    if (
        record_path is None
        or not record_path.is_file()
        or _contains_symlink(root, canonical_record_path)
    ):
        raise ConsentValidationError(
            "consent record is missing or unsafe", code="missing_consent_evidence"
        )
    try:
        record = _load_object(record_path)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
        raise ConsentValidationError("consent record is not valid JSON") from error
    try:
        validate_benchmark_document("consent-record", record)
    except ValueError as error:
        raise ConsentValidationError("consent record schema is invalid") from error
    record_id = _require_opaque_id(record.get("consent_record_id"), "consent_record_id")
    expected_record_id = _require_opaque_id(expected_id, "expected consent_record_id")
    if record_id != expected_record_id:
        raise ConsentValidationError("consent record ID does not match manifest")
    basis = record.get("rights_basis")
    if (
        not isinstance(basis, str)
        or basis not in _CONSENT_BASIS_KEYS
        or basis != expected_basis
    ):
        raise ConsentValidationError("consent rights basis does not match manifest")
    expected_fields = _CONSENT_COMMON_KEYS | _CONSENT_BASIS_KEYS[basis]
    schema_version = record.get("schema_version")
    if (
        set(record) != expected_fields
        or not isinstance(schema_version, int)
        or isinstance(schema_version, bool)
        or schema_version != 1
    ):
        raise ConsentValidationError("consent record has unknown or missing basis fields")
    if record.get("revoked") is not False:
        raise ConsentValidationError("consent record is revoked")
    if _parse_date(record.get("expires_on"), "expires_on") < reference_date:
        raise ConsentValidationError("consent record is expired")

    evidence_relative = record.get("retained_evidence_path")
    if not isinstance(evidence_relative, str):
        raise ConsentValidationError("retained evidence path is unsafe")
    try:
        canonical_evidence_path = canonical_source_path(evidence_relative)
    except (TypeError, ValueError) as error:
        raise ConsentValidationError("retained evidence path is unsafe") from error
    if not canonical_evidence_path.startswith("rights-evidence/"):
        raise ConsentValidationError("retained evidence must be under rights-evidence")
    evidence_path = _safe_child(root, canonical_evidence_path)
    if (
        evidence_path is None
        or not evidence_path.is_file()
        or _contains_symlink(root, canonical_evidence_path)
    ):
        raise ConsentValidationError(
            "retained evidence is missing or unsafe", code="missing_consent_evidence"
        )
    expected_hash = record.get("retained_evidence_sha256")
    try:
        actual_hash = _sha256_file(evidence_path)
    except OSError as error:
        raise ConsentValidationError("retained evidence cannot be read") from error
    if not _is_hash(expected_hash) or actual_hash != expected_hash:
        raise ConsentValidationError("retained evidence SHA-256 does not match actual bytes")

    if basis == "public_license":
        if not all(
            isinstance(record[field], str) and record[field]
            for field in ("license_id", "source_revision")
        ):
            raise ConsentValidationError("public-license identity fields are required")
        license_url = record.get("license_url")
        if not isinstance(license_url, str):
            raise ConsentValidationError("public-license URL must be canonical HTTPS")
        parsed_url = urlsplit(license_url)
        if parsed_url.scheme != "https" or not parsed_url.netloc or parsed_url.username:
            raise ConsentValidationError("public-license URL must be canonical HTTPS")
        materials = record.get("licensed_material")
        if (
            not isinstance(materials, list)
            or not all(isinstance(item, str) for item in materials)
            or set(materials) != _LICENSED_MATERIAL
        ):
            raise ConsentValidationError("public license must cover audio, transcript, and benchmark use")
    elif basis == "employee_consent":
        _require_opaque_id(record.get("employee_record_id"), "employee_record_id")
        if _parse_date(record.get("consented_on"), "consented_on") > reference_date:
            raise ConsentValidationError("employee consent date is in the future")
        scope = record.get("consent_scope")
        if (
            not isinstance(scope, list)
            or not all(isinstance(item, str) for item in scope)
            or set(scope) != _EMPLOYEE_SCOPE
        ):
            raise ConsentValidationError("employee consent scope is incomplete")
    else:
        if not _is_hash(record.get("reconstruction_script_sha256")):
            raise ConsentValidationError("reconstruction script hash is required")
        performer_ids = record.get("performer_consent_record_ids")
        if not isinstance(performer_ids, list) or not performer_ids:
            raise ConsentValidationError("performer consent IDs are required")
        for performer_id in performer_ids:
            _require_opaque_id(performer_id, "performer consent ID")
        if _parse_date(record.get("performed_on"), "performed_on") > reference_date:
            raise ConsentValidationError("reconstruction date is in the future")
    return record


def _validate_asr(path: Path, counts: Counter[str]) -> None:
    try:
        manifest = _load_object(path)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        counts["invalid_asr_manifest"] += 1
        return
    try:
        validate_benchmark_document("asr-manifest", manifest)
    except ValueError:
        counts["invalid_asr_manifest"] += 1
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
        counts["invalid_document_paths"] += 1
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
    try:
        validate_benchmark_document("retrieval-questions", manifest)
    except ValueError:
        counts["invalid_retrieval_manifest"] += 1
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
        canonical_paths: list[str] = []
        for relative in raw_paths:
            try:
                canonical_paths.append(canonical_source_path(relative))
            except ValueError:
                counts["invalid_document_paths"] += 1
        _increment(
            counts,
            "canonical_document_path_collisions",
            len(canonical_path_collisions(canonical_paths)),
        )
        _increment(
            counts,
            "unsafe_gold_documents",
            sum(
                1
                for relative in canonical_paths
                if _contains_symlink(documents_root, relative)
            ),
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
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{gate.name}.", dir=gate.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(
                {
                    "status": result.status,
                    "missing_counts": result.missing_counts,
                    "manifest_sha256": result.manifest_sha256,
                },
                output,
                sort_keys=True,
                separators=(",", ":"),
            )
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, gate)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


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
