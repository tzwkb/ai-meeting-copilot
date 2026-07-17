from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from copilot_service.storage.atomic import AtomicStage, atomic_replace


STAGES = (
    AtomicStage.BEFORE_WRITE,
    AtomicStage.AFTER_WRITE,
    AtomicStage.AFTER_FILE_FSYNC,
    AtomicStage.BEFORE_REPLACE,
    AtomicStage.AFTER_REPLACE,
)


def _document(generation: int) -> str:
    state = json.dumps(
        {
            "completed_suggestion_cursor": None,
            "entries": [],
            "last_final_revision_cursor": None,
            "ledger_generation": generation,
            "schema_version": 1,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return (
        "---\n"
        "meeting_id: atomic-test\n"
        "title: Atomic Test\n"
        "started_at: '2026-07-17T12:00:00+00:00'\n"
        "ended_at: null\n"
        "answer_language: auto\n"
        "knowledge_index_version: knowledge-v1\n"
        "asr_model: asr-v1\n"
        "llm_model: llm-v1\n"
        f"ledger_generation: {generation}\n"
        "last_final_revision_cursor: null\n"
        "completed_suggestion_cursor: null\n"
        "---\n\n# Atomic Test\n\n## Transcript\n\n## Transcript State\n"
        f"```json\n{state}\n```\n\n"
        "## Suggestions\n\n## Meeting Memory\n\n## Meeting Memory State\n"
        f"```json\n{{\"items\":[],\"ledger_generation\":{generation},\"schema_version\":1}}\n```\n"
    )


def _parse_complete(path: Path) -> int:
    text = path.read_text("utf-8")
    assert text.startswith("---\n")
    _, frontmatter, body = text.split("---\n", 2)
    metadata = yaml.safe_load(frontmatter)
    assert isinstance(metadata, dict)
    assert set(metadata) == {
        "meeting_id",
        "title",
        "started_at",
        "ended_at",
        "answer_language",
        "knowledge_index_version",
        "asr_model",
        "llm_model",
        "ledger_generation",
        "last_final_revision_cursor",
        "completed_suggestion_cursor",
    }
    assert "## Transcript State\n```json\n" in body
    return int(metadata["ledger_generation"])


def _worker(path: Path, marker: Path, target: AtomicStage) -> None:
    def stop_at(stage: AtomicStage) -> None:
        if stage != target:
            return
        marker.write_text(stage.value, "utf-8")
        marker_fd = os.open(marker, os.O_RDONLY)
        try:
            os.fsync(marker_fd)
        finally:
            os.close(marker_fd)
        os.kill(os.getpid(), signal.SIGSTOP)

    atomic_replace(path, _document(2), stage_hook=stop_at)


@pytest.mark.parametrize("stage", STAGES, ids=lambda stage: stage.value)
def test_process_kill_at_every_atomic_stage_keeps_previous_or_new_checkpoint(
    tmp_path: Path, stage: AtomicStage
) -> None:
    path = tmp_path / "meeting.inprogress.md"
    marker = tmp_path / "stage.marker"
    atomic_replace(path, _document(1))
    process = subprocess.Popen(
        [sys.executable, __file__, "--worker", str(path), str(marker), stage.value],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 5
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert marker.exists(), f"worker did not reach {stage.value}"
    process.kill()
    process.wait(timeout=5)

    generation = _parse_complete(path)
    assert generation in {1, 2}
    assert path.stat().st_mode & 0o777 == 0o600
    if stage != AtomicStage.AFTER_REPLACE:
        assert generation == 1


if __name__ == "__main__" and len(sys.argv) == 5 and sys.argv[1] == "--worker":
    _worker(Path(sys.argv[2]), Path(sys.argv[3]), AtomicStage(sys.argv[4]))
