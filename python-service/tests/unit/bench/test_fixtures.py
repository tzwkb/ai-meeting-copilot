import hashlib
import json
import subprocess
import sys
import wave
from pathlib import Path
from typing import Any

import pytest

from copilot_service.bench.fixtures import validate_fixtures
from copilot_service.knowledge.normalization import NormalizedDocumentV1


SCENARIO_COUNTS = {
    "normal": 30,
    "accent_low_volume": 10,
    "term_number": 10,
    "correction_overlap": 10,
}


def _write_wav(path: Path, channels: int = 1) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as output:
        output.setnchannels(channels)
        output.setsampwidth(2)
        output.setframerate(16_000)
        output.writeframes(b"\x00\x00" * channels * 4)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def _build_valid_root(root: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    samples: list[dict[str, Any]] = []
    for language in ("chinese", "english", "mixed"):
        sample_number = 0
        for scenario, count in SCENARIO_COUNTS.items():
            for _ in range(count):
                sample_id = f"{language}-{sample_number:02d}"
                relative_audio = f"audio/{sample_id}.wav"
                audio_path = root / "private/asr" / relative_audio
                transcript_path = root / "private/asr/transcripts" / f"{sample_id}.txt"
                transcript_path.parent.mkdir(parents=True, exist_ok=True)
                transcript_path.write_text(sample_id, encoding="utf-8")
                consent_path = root / "private/asr/consent" / f"consent-{sample_id}.json"
                _write_json(
                    consent_path,
                    {
                        "schema_version": 1,
                        "consent_record_id": f"consent-{sample_id}",
                        "rights_basis": "employee_consent",
                        "evidence_sha256": "a" * 64,
                        "reviewed_at": "2026-07-17",
                    },
                )
                samples.append(
                    {
                        "sample_id": sample_id,
                        "audio_path": relative_audio,
                        "audio_sha256": _write_wav(audio_path),
                        "transcript_sha256": hashlib.sha256(transcript_path.read_bytes()).hexdigest(),
                        "language": language,
                        "scenario": scenario,
                        "rights_basis": "employee_consent",
                        "consent_record_id": f"consent-{sample_id}",
                    }
                )
                sample_number += 1
    asr = {"schema_version": 1, "samples": samples}
    _write_json(root / "private/asr/manifest.json", asr)

    source_path = root / "private/retrieval/documents/source.md"
    source_path.parent.mkdir(parents=True, exist_ok=True)
    source_path.write_bytes("Caf\u00e9 evidence\n".encode())
    document = NormalizedDocumentV1.from_bytes(source_path.read_bytes())
    questions: list[dict[str, Any]] = []
    languages = ["chinese"] * 34 + ["english"] * 33 + ["mixed"] * 33
    for index, language in enumerate(languages):
        no_evidence = index < 10
        gold_spans: list[dict[str, Any]] = []
        if not no_evidence:
            gold_spans.append(
                {
                    "normalization_schema_id": document.schema_id,
                    "source_path": "source.md",
                    "document_revision": document.revision,
                    "heading_path": [],
                    "start": 0,
                    "end": 4,
                    "span_sha256": hashlib.sha256("Caf\u00e9".encode()).hexdigest(),
                }
            )
        questions.append(
            {
                "question_id": f"q-{index:03d}",
                "question": f"private question {index}",
                "language": language,
                "no_evidence": no_evidence,
                "gold_spans": gold_spans,
            }
        )
    retrieval = {"schema_version": 1, "questions": questions}
    _write_json(root / "private/retrieval/questions.json", retrieval)
    return asr, retrieval


def test_valid_authorized_fixtures_pass(tmp_path: Path) -> None:
    _build_valid_root(tmp_path)
    result = validate_fixtures(tmp_path)
    assert result.status == "valid", result
    assert result.missing_counts == {}
    assert set(result.manifest_sha256) == {"asr", "retrieval"}


def test_missing_private_fixtures_produce_content_free_blocked_gate(tmp_path: Path) -> None:
    result = validate_fixtures(tmp_path, write_gate=True)
    assert result.status == "blocked_fixtures"
    assert result.missing_counts == {"asr_manifest": 1, "retrieval_questions": 1}
    gate_text = (tmp_path / "private/fixture-gate.json").read_text()
    assert "blocked_fixtures" in gate_text
    assert "private question" not in gate_text and "transcript_sha256" not in gate_text


def test_rejects_179_rows_and_duplicate_ids(tmp_path: Path) -> None:
    asr, _ = _build_valid_root(tmp_path)
    asr["samples"].pop()
    asr["samples"][1]["sample_id"] = asr["samples"][0]["sample_id"]
    _write_json(tmp_path / "private/asr/manifest.json", asr)
    result = validate_fixtures(tmp_path)
    assert result.status == "blocked_fixtures"
    assert result.missing_counts["asr_rows"] == 1
    assert result.missing_counts["duplicate_sample_ids"] == 1


def test_rejects_unknown_rights_basis_and_stereo_wav(tmp_path: Path) -> None:
    asr, _ = _build_valid_root(tmp_path)
    asr["samples"][0]["rights_basis"] = "verbal_ok"
    sample = asr["samples"][1]
    sample["audio_sha256"] = _write_wav(
        tmp_path / "private/asr" / sample["audio_path"], channels=2
    )
    _write_json(tmp_path / "private/asr/manifest.json", asr)
    result = validate_fixtures(tmp_path)
    assert result.missing_counts["invalid_rights_basis"] == 1
    assert result.missing_counts["invalid_audio_format"] == 1


def test_rejects_missing_consent_evidence_and_transcript_hash_mismatch(tmp_path: Path) -> None:
    asr, _ = _build_valid_root(tmp_path)
    sample = asr["samples"][0]
    consent = tmp_path / "private/asr/consent" / f"{sample['consent_record_id']}.json"
    consent.unlink()
    transcript = tmp_path / "private/asr/transcripts" / f"{sample['sample_id']}.txt"
    transcript.write_text("changed", encoding="utf-8")
    result = validate_fixtures(tmp_path)
    assert result.missing_counts["missing_consent_evidence"] == 1
    assert result.missing_counts["transcript_hash_mismatches"] == 1


def test_rejects_symlinked_retrieval_document(tmp_path: Path) -> None:
    _, retrieval = _build_valid_root(tmp_path)
    documents = tmp_path / "private/retrieval/documents"
    target = documents / "target.md"
    target.write_text("Caf\u00e9 evidence\n", encoding="utf-8")
    source = documents / "source.md"
    source.unlink()
    source.symlink_to(target)
    _write_json(tmp_path / "private/retrieval/questions.json", retrieval)
    result = validate_fixtures(tmp_path)
    assert result.missing_counts["unsafe_gold_documents"] >= 1


def test_importer_normalizes_audio_format_preserves_transcript_and_requires_evidence(
    tmp_path: Path,
) -> None:
    project_root = Path(__file__).parents[4]
    script = project_root / "scripts/fixtures/import-asr.py"
    intake = tmp_path / "intake"
    _write_wav(intake / "source.wav", channels=2)
    transcript = intake / "source.txt"
    transcript.write_bytes("exact transcript  \r\n".encode())
    evidence = intake / "evidence.json"
    _write_json(
        evidence,
        {
            "schema_version": 1,
            "consent_record_id": "consent-one",
            "rights_basis": "employee_consent",
            "evidence_sha256": "a" * 64,
            "reviewed_at": "2026-07-17",
        },
    )
    manifest = {
        "schema_version": 1,
        "samples": [
            {
                "sample_id": "one",
                "audio_path": "source.wav",
                "transcript_path": "source.txt",
                "language": "english",
                "scenario": "normal",
                "rights_basis": "employee_consent",
                "consent_record_id": "consent-one",
                "consent_evidence_path": "evidence.json",
            }
        ],
    }
    _write_json(intake / "manifest.json", manifest)
    output = tmp_path / "private/asr"
    completed = subprocess.run(
        [sys.executable, str(script), "--intake", str(intake), "--output", str(output)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    with wave.open(str(output / "audio/one.wav"), "rb") as audio:
        assert (audio.getnchannels(), audio.getframerate(), audio.getsampwidth()) == (1, 16_000, 2)
    assert (output / "transcripts/one.txt").read_bytes() == transcript.read_bytes()

    evidence.unlink()
    blocked_output = tmp_path / "blocked/asr"
    blocked = subprocess.run(
        [
            sys.executable,
            str(script),
            "--intake",
            str(intake),
            "--output",
            str(blocked_output),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert blocked.returncode == 2
    assert not blocked_output.exists()


@pytest.mark.parametrize("mutation", ["stale_revision", "invalid_span", "candidate_chunk_id"])
def test_rejects_invalid_retrieval_gold(tmp_path: Path, mutation: str) -> None:
    _, retrieval = _build_valid_root(tmp_path)
    gold = retrieval["questions"][10]["gold_spans"][0]
    if mutation == "stale_revision":
        gold["document_revision"] = "0" * 64
    elif mutation == "invalid_span":
        gold["end"] = 999
    else:
        gold["candidate_chunk_id"] = "candidate-specific"
    _write_json(tmp_path / "private/retrieval/questions.json", retrieval)
    result = validate_fixtures(tmp_path)
    expected = {
        "stale_revision": "stale_document_revisions",
        "invalid_span": "invalid_gold_spans",
        "candidate_chunk_id": "candidate_chunk_gold",
    }[mutation]
    assert result.status == "blocked_fixtures"
    assert result.missing_counts[expected] == 1
