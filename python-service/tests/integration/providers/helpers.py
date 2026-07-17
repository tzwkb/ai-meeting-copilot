from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from copilot_service.bench.asr import load_provider_from_candidate
from copilot_service.domain.models import AudioChannel
from copilot_service.ipc.audio_frame import AudioFrameHeader


@dataclass(frozen=True, slots=True)
class ProviderFixtureResult:
    final_count: int
    partial_count: int
    character_error_percent: float
    first_partial_ms: float
    final_ms: float
    audio_files_written: int


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _audio_files(root: Path) -> set[Path]:
    extensions = {".wav", ".pcm", ".m4a", ".mp3", ".aac", ".flac"}
    return {path.relative_to(root) for path in root.rglob("*") if path.suffix.lower() in extensions}


def _edit_distance(left: str, right: str) -> int:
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


def _load_row(root: Path, sample_id: str) -> tuple[dict[str, Any], Path, Path]:
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    rows = sorted(manifest["samples"], key=lambda item: item["sample_id"])
    if sample_id == "first_eligible":
        if not rows:
            raise ValueError("authorized ASR manifest contains no eligible row")
        row = rows[0]
    else:
        row = next((item for item in rows if item["sample_id"] == sample_id), None)
        if row is None:
            raise ValueError("sample ID is not declared by the authorized ASR manifest")
    audio = (root / row["audio_path"]).resolve(strict=True)
    audio.relative_to(root.resolve(strict=True))
    transcript = (root / "transcripts" / f"{row['sample_id']}.txt").resolve(strict=True)
    transcript.relative_to(root.resolve(strict=True))
    if _sha256(audio) != row["audio_sha256"] or _sha256(transcript) != row["transcript_sha256"]:
        raise ValueError("authorized fixture hash mismatch")
    return row, audio, transcript


async def run_provider_fixture(sample_id: str, provider_name: str) -> ProviderFixtureResult:
    fixture_root_value = os.environ.get("AMC_AUTHORIZED_ASR_FIXTURE_ROOT")
    candidate_root_value = os.environ.get("AMC_ASR_CANDIDATE_ROOT")
    if not fixture_root_value or not candidate_root_value:
        raise RuntimeError("authorized fixture and candidate roots must be configured")
    fixture_root = Path(fixture_root_value)
    candidate_root = Path(candidate_root_value)
    _, audio_path, transcript_path = _load_row(fixture_root, sample_id)
    provider = load_provider_from_candidate(candidate_root / f"{provider_name}.json")
    partial_count = 0
    finals: list[str] = []
    first_partial_ns: int | None = None
    started_ns = time.perf_counter_ns()
    final_ns = started_ns
    with tempfile.TemporaryDirectory(prefix="meeting-copilot-asr-fixture-") as directory:
        temporary_root = Path(directory)
        before = _audio_files(temporary_root)
        try:
            await provider.warmup()
            with wave.open(str(audio_path), "rb") as source:
                sequence = 0
                while pcm := source.readframes(320):
                    if len(pcm) < 640:
                        pcm += bytes(640 - len(pcm))
                    header = AudioFrameHeader(
                        AudioChannel.REMOTE,
                        0,
                        sequence,
                        sequence * 20_000_000,
                        320,
                        640,
                    )
                    for event in await provider.push_audio(header, pcm):
                        if event.type == "transcript_partial":
                            partial_count += 1
                            first_partial_ns = first_partial_ns or time.perf_counter_ns()
                        else:
                            finals.append(event.text)
                            final_ns = time.perf_counter_ns()
                    sequence += 1
            for event in await provider.flush(AudioChannel.REMOTE):
                if event.type == "transcript_partial":
                    partial_count += 1
                    first_partial_ns = first_partial_ns or time.perf_counter_ns()
                else:
                    finals.append(event.text)
                    final_ns = time.perf_counter_ns()
        finally:
            await provider.aclose()
        written = len(_audio_files(temporary_root) - before)
    expected = transcript_path.read_text(encoding="utf-8").strip()
    actual = finals[-1].strip() if finals else ""
    error = 100.0 * _edit_distance(expected, actual) / max(1, len(expected))
    first_partial_ms = (
        (first_partial_ns - started_ns) / 1_000_000 if first_partial_ns is not None else 0.0
    )
    return ProviderFixtureResult(
        final_count=len(finals),
        partial_count=partial_count,
        character_error_percent=error,
        first_partial_ms=first_partial_ms,
        final_ms=(final_ns - started_ns) / 1_000_000,
        audio_files_written=written,
    )
