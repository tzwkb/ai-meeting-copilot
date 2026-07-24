from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest

from copilot_service.domain.meeting_memory import (
    MeetingMemorySnapshotV1,
    TranscriptLedgerEntryV1,
    TranscriptLedgerStateV1,
    sha256_text,
)
from copilot_service.orchestration.meeting_memory import (
    MeetingMemory,
    MeetingSegmentLimitReached,
)
from tests.factories import me_final, remote_final
from tests.unit.orchestration.fakes import FakeEmbeddingProvider


def event(number: int, text: str, capture_end_ns: int):
    start = number * 100
    return remote_final(
        utterance_id=f"remote:{start}:{start + 20}",
        text=text,
        end_sequence=start + 20,
        capture_start_monotonic_ns=max(0, capture_end_ns - 1_000_000_000),
        capture_end_monotonic_ns=capture_end_ns,
    )


class BlockingEmbeddingProvider(FakeEmbeddingProvider):
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def embed_documents(
        self, texts: Sequence[str]
    ) -> Sequence[tuple[float, ...]]:
        self.started.set()
        await self.release.wait()
        return await super().embed_documents(texts)


@pytest.mark.asyncio
async def test_embedding_queue_depth_reports_current_items_not_capacity() -> None:
    memory = MeetingMemory(FakeEmbeddingProvider(), embedding_queue_capacity=17)

    assert memory.current_embedding_queue_depth == 0

    memory._embedding_queue.put_nowait((0, 1, "pending"))
    assert memory.current_embedding_queue_depth == 1
    await memory.aclose()


@pytest.mark.asyncio
async def test_embedding_queue_depth_includes_provider_work_in_flight() -> None:
    embedding = BlockingEmbeddingProvider()
    memory = MeetingMemory(embedding)
    await memory.append_final(event(1, "blocked", 1_000_000_000))
    await embedding.started.wait()
    try:
        assert memory.current_embedding_queue_depth == 1
    finally:
        embedding.release.set()
        await memory.wait_for_embeddings()
        await memory.aclose()
    assert memory.current_embedding_queue_depth == 0


@pytest.mark.asyncio
async def test_recall_finds_a_turn_from_45_minutes_ago_with_one_precomputed_query() -> None:
    embedding = FakeEmbeddingProvider()
    memory = MeetingMemory(embedding)
    old = event(1, "Project ORION German deadline is Thursday", 2_000_000_000)
    recent = event(2, "Now let us discuss another topic", 45 * 60 * 1_000_000_000)
    await memory.append_final(old)
    await memory.append_final(recent)
    await memory.wait_for_embeddings()
    query = await embedding.embed_query("ORION German deadline")
    recalled = await memory.recall(query, token_budget=500)
    assert [turn.utterance_id for turn in recalled.recent_turns] == [recent.utterance_id]
    assert recalled.recalls[0].ref_id == "M1"
    assert recalled.recalls[0].utterance_id == old.utterance_id
    await memory.aclose()


@pytest.mark.asyncio
async def test_microphone_final_remains_in_recent_context_for_the_next_question() -> None:
    embedding = FakeEmbeddingProvider()
    memory = MeetingMemory(embedding)
    mine = me_final(
        utterance_id="me:100:120",
        text="I committed to a Friday delivery.",
        end_sequence=120,
        capture_start_monotonic_ns=1_000_000_000,
        capture_end_monotonic_ns=2_000_000_000,
    )
    question = event(2, "Why did we choose that date?", 3_000_000_000)
    await memory.append_final(mine)
    await memory.append_final(question)
    await memory.wait_for_embeddings()

    query = await embedding.embed_query(question.text)
    recalled = await memory.recall(query, token_budget=500)

    assert [(turn.channel.value, turn.text) for turn in recalled.recent_turns] == [
        ("me", mine.text),
        ("remote", question.text),
    ]
    await memory.aclose()


@pytest.mark.asyncio
async def test_suggestions_cannot_enter_meeting_memory() -> None:
    memory = MeetingMemory(FakeEmbeddingProvider())
    with pytest.raises(ValueError, match="final transcripts"):
        await memory.append_final(event(1, "partial", 1_000_000_000).model_copy(update={"type": "transcript_partial"}))
    assert memory.event_count == 0
    await memory.aclose()


@pytest.mark.asyncio
async def test_sqlite_memory_index_never_creates_a_database_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("SQLITE_TMPDIR", str(tmp_path))
    memory = MeetingMemory(FakeEmbeddingProvider())
    for index in range(200):
        await memory.append_final(
            event(index + 1, f"ORION owner record {index}", (index + 1) * 1_000_000_000)
        )
    await memory.wait_for_embeddings()
    query = await FakeEmbeddingProvider().embed_query("ORION owner")
    await memory.recall(query, token_budget=500)
    await memory.aclose()
    assert list(tmp_path.rglob("*")) == []


@pytest.mark.asyncio
async def test_hard_cap_requires_successful_linked_continuation() -> None:
    reasons: list[str] = []

    async def continue_segment(reason: str) -> None:
        reasons.append(reason)

    memory = MeetingMemory(
        FakeEmbeddingProvider(), maximum_events=2, continuation_handler=continue_segment
    )
    await memory.append_final(event(1, "one", 1_000_000_000))
    await memory.append_final(event(2, "two", 2_000_000_000))
    await memory.append_final(event(3, "three", 3_000_000_000))
    assert reasons == ["meeting_memory_limit"]
    assert memory.segment_number == 2
    assert memory.event_count == 1
    await memory.aclose()


@pytest.mark.asyncio
async def test_hard_cap_without_store_continuation_does_not_evict_facts() -> None:
    memory = MeetingMemory(FakeEmbeddingProvider(), maximum_events=1)
    await memory.append_final(event(1, "one", 1_000_000_000))
    with pytest.raises(MeetingSegmentLimitReached):
        await memory.append_final(event(2, "two", 2_000_000_000))
    assert memory.event_count == 1
    await memory.aclose()


@dataclass
class Recovered:
    ledger: TranscriptLedgerStateV1
    memory_snapshot: MeetingMemorySnapshotV1 | None
    segment_number: int = 1


@pytest.mark.asyncio
async def test_restore_rebuilds_memory_from_typed_ledger() -> None:
    source = event(1, "ORION deadline Thursday", 2_000_000_000)
    entry = TranscriptLedgerEntryV1(
        session_id=source.session_id,
        utterance_id=source.utterance_id,
        channel=source.channel,
        revision=source.revision,
        first_sequence=source.start_sequence,
        end_sequence=source.end_sequence,
        capture_start_monotonic_ns=source.capture_start_monotonic_ns,
        capture_end_monotonic_ns=source.capture_end_monotonic_ns,
        wall_time=datetime(2026, 7, 17, tzinfo=UTC),
        language=source.language,
        confidence=source.confidence,
        text=source.text,
        text_sha256=sha256_text(source.text),
    )
    ledger = TranscriptLedgerStateV1(ledger_generation=1, entries=(entry,))
    memory = MeetingMemory(FakeEmbeddingProvider())
    await memory.restore(Recovered(ledger, None))
    await memory.wait_for_embeddings()
    query = await FakeEmbeddingProvider().embed_query("ORION deadline")
    result = await memory.recall(query, 500)
    assert result.recent_turns[0].utterance_id == source.utterance_id
    assert memory.ledger_generation == 1
    await memory.aclose()


@pytest.mark.asyncio
async def test_restore_ignores_live_caps_and_never_invokes_continuation_handler() -> None:
    reasons: list[str] = []

    async def continue_segment(reason: str) -> None:
        reasons.append(reason)

    first = event(1, "one", 1_000_000_000)
    second = event(2, "two", 2_000_000_000)
    entries = tuple(
        TranscriptLedgerEntryV1(
            session_id=source.session_id,
            utterance_id=source.utterance_id,
            channel=source.channel,
            revision=source.revision,
            first_sequence=source.start_sequence,
            end_sequence=source.end_sequence,
            capture_start_monotonic_ns=source.capture_start_monotonic_ns,
            capture_end_monotonic_ns=source.capture_end_monotonic_ns,
            wall_time=datetime(2026, 7, 17, tzinfo=UTC),
            language=source.language,
            confidence=source.confidence,
            text=source.text,
            text_sha256=sha256_text(source.text),
        )
        for source in (first, second)
    )
    recovered = Recovered(
        TranscriptLedgerStateV1(ledger_generation=9, entries=entries),
        None,
        segment_number=4,
    )
    memory = MeetingMemory(
        FakeEmbeddingProvider(),
        maximum_events=1,
        continuation_handler=continue_segment,
    )

    await memory.restore(recovered)

    assert reasons == []
    assert memory.event_count == 2
    assert memory.ledger_generation == 9
    assert memory.segment_number == 4
    await memory.aclose()
