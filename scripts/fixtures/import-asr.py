#!/usr/bin/env python3
import argparse
import audioop
import hashlib
import json
import os
import shutil
import tempfile
import wave
from pathlib import Path
from typing import Any

from copilot_service.bench.fixtures import validate_consent_record


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _safe_intake_path(root: Path, relative: object) -> Path:
    if (
        not isinstance(relative, str)
        or not relative
        or relative.startswith("/")
        or "\\" in relative
        or ".." in Path(relative).parts
    ):
        raise ValueError("intake path must be a safe relative path")
    resolved = (root / relative).resolve(strict=True)
    resolved.relative_to(root.resolve(strict=True))
    return resolved


def _normalize_wav(source: Path, destination: Path) -> None:
    with wave.open(str(source), "rb") as input_audio:
        if input_audio.getcomptype() != "NONE":
            raise ValueError(f"compressed WAV is unsupported: {source}")
        channels = input_audio.getnchannels()
        width = input_audio.getsampwidth()
        rate = input_audio.getframerate()
        frames = input_audio.readframes(input_audio.getnframes())
    if channels == 2:
        frames = audioop.tomono(frames, width, 0.5, 0.5)
    elif channels != 1:
        raise ValueError(f"WAV must have one or two channels: {source}")
    if width != 2:
        frames = audioop.lin2lin(frames, width, 2)
        width = 2
    if rate != 16_000:
        frames, _ = audioop.ratecv(frames, width, 1, rate, 16_000, None)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(destination), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16_000)
        output.writeframes(frames)


def import_asr(intake: Path, output: Path) -> None:
    intake_manifest = intake / "manifest.json"
    value = json.loads(intake_manifest.read_text(encoding="utf-8"))
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "samples"}
        or not isinstance(value["schema_version"], int)
        or isinstance(value["schema_version"], bool)
        or value["schema_version"] != 1
    ):
        raise ValueError("invalid intake manifest")
    samples = value["samples"]
    if not isinstance(samples, list):
        raise ValueError("intake samples must be an array")
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.", dir=output.parent))
    imported: list[dict[str, Any]] = []
    imported_ids: set[str] = set()
    try:
        for row in samples:
            if not isinstance(row, dict):
                raise ValueError("intake sample must be an object")
            required = {
                "sample_id",
                "audio_path",
                "transcript_path",
                "language",
                "scenario",
                "rights_basis",
                "consent_record_id",
                "consent_evidence_path",
            }
            if set(row) != required:
                raise ValueError("intake sample has unknown or missing fields")
            sample_id = row["sample_id"]
            if (
                not isinstance(sample_id, str)
                or not sample_id
                or "/" in sample_id
                or "\\" in sample_id
                or "\x00" in sample_id
                or sample_id in imported_ids
            ):
                raise ValueError("invalid sample ID")
            imported_ids.add(sample_id)
            consent_record_id = row["consent_record_id"]
            if (
                not isinstance(consent_record_id, str)
                or not consent_record_id
                or "/" in consent_record_id
                or "\\" in consent_record_id
                or "\x00" in consent_record_id
            ):
                raise ValueError("invalid consent record ID")
            if row["rights_basis"] not in {
                "public_license",
                "employee_consent",
                "reconstructed_fixture",
            }:
                raise ValueError("invalid rights basis")
            if row["language"] not in {"chinese", "english", "mixed"}:
                raise ValueError("invalid language bucket")
            if row["scenario"] not in {
                "normal",
                "accent_low_volume",
                "term_number",
                "correction_overlap",
            }:
                raise ValueError("invalid scenario bucket")
            audio_source = _safe_intake_path(intake, row["audio_path"])
            transcript_source = _safe_intake_path(intake, row["transcript_path"])
            consent_record_relative = row["consent_evidence_path"]
            _safe_intake_path(intake, consent_record_relative)
            consent_record = validate_consent_record(
                intake,
                consent_record_relative,
                expected_id=consent_record_id,
                expected_basis=row["rights_basis"],
            )
            evidence_source = _safe_intake_path(
                intake, consent_record["retained_evidence_path"]
            )
            audio_destination = staging / "audio" / f"{sample_id}.wav"
            transcript_destination = staging / "transcripts" / f"{sample_id}.txt"
            evidence_destination = staging / "consent" / f"{consent_record_id}.json"
            _normalize_wav(audio_source, audio_destination)
            transcript_destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(transcript_source, transcript_destination)
            evidence_destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(
                _safe_intake_path(intake, consent_record_relative), evidence_destination
            )
            retained_destination = staging / consent_record["retained_evidence_path"]
            retained_destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(evidence_source, retained_destination)
            imported.append(
                {
                    "sample_id": sample_id,
                    "audio_path": f"audio/{sample_id}.wav",
                    "audio_sha256": _sha256(audio_destination),
                    "transcript_sha256": _sha256(transcript_destination),
                    "language": row["language"],
                    "scenario": row["scenario"],
                    "rights_basis": row["rights_basis"],
                    "consent_record_id": row["consent_record_id"],
                }
            )
        (staging / "manifest.json").write_text(
            json.dumps({"schema_version": 1, "samples": imported}, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        if output.exists():
            raise FileExistsError(f"output already exists: {output}")
        os.rename(staging, output)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description="Import authorized ASR fixtures")
    parser.add_argument("--intake", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        import_asr(args.intake, args.output)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
        parser.exit(2, f"ASR fixture import failed: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
