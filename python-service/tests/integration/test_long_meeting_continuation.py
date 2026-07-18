from __future__ import annotations

from pathlib import Path

import pytest

import copilot_service.runtime as runtime_module
from copilot_service.ipc.credential_pipe import CredentialVault
from copilot_service.metrics.logger import MetricsLogger
from copilot_service.orchestration.coordinator import RealtimeCoordinator
from copilot_service.orchestration.meeting_memory import MeetingMemory
from copilot_service.runtime import RuntimeManager
from copilot_service.storage.meeting_store import MeetingStore, StorageCheckpointError
from tests.factories import me_final
from tests.integration.test_runtime_composition import (
    FakeComponentFactory,
    FakeEmbedding,
    FakeGenerator,
    FakeIndexer,
    FakeRetriever,
    ScriptedSpeech,
    runtime_configuration,
    start_command,
)
from tests.unit.orchestration.coordinator_fakes import RecordingSink
from tests.unit.orchestration.fakes import FakeEmbeddingProvider
from tests.unit.storage.helpers import fixed_clock


FIRST_ID = "meeting-series-0001"
SECOND_ID = "meeting-series-0002"
THIRD_ID = "meeting-series-0003"


def make_store(root: Path, meeting_id: str) -> MeetingStore:
    return MeetingStore(
        output_root=root,
        clock=fixed_clock(),
        meeting_id=meeting_id,
        answer_language="auto",
        knowledge_index_version="knowledge-v1",
        asr_model="asr-v1",
        llm_model="llm-v1",
    )


def second_final():
    return me_final(
        utterance_id="me:421:520",
        text="boundary belongs to segment two",
        end_sequence=520,
        capture_start_monotonic_ns=1_100_000_000,
        capture_end_monotonic_ns=2_000_000_000,
    )


@pytest.mark.asyncio
async def test_boundary_final_is_persisted_only_after_linked_segment_rollover(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path, FIRST_ID)
    await store.start("Long Review")

    async def continue_segment(reason: str) -> None:
        await store.continue_segment(meeting_id=SECOND_ID, reason=reason)

    memory = MeetingMemory(
        FakeEmbeddingProvider(),
        maximum_events=1,
        continuation_handler=continue_segment,
    )
    coordinator = RealtimeCoordinator(
        embedding_provider=FakeEmbeddingProvider(),
        retriever=FakeRetriever(),
        meeting_memory=memory,
        generator=FakeGenerator(),
        meeting_store=store,
        event_sink=RecordingSink(),
        context_limits=runtime_module.ProviderContextLimits(8192),
        clock=fixed_clock(),
    )
    first = me_final(text="segment one only")
    boundary = second_final()

    await coordinator.on_transcript(first)
    await coordinator.on_transcript(boundary)
    assert await store.checkpoint(force=True) is True

    old = await store.restore(FIRST_ID)
    current = await store.restore(SECOND_ID)
    assert [entry.text for entry in old.ledger.entries] == [first.text]
    assert [entry.text for entry in current.ledger.entries] == [boundary.text]
    assert old.ended_at is not None
    assert old.next_segment_id == SECOND_ID
    assert current.previous_segment_id == FIRST_ID
    assert old.series_id == current.series_id == FIRST_ID
    assert (old.segment_number, current.segment_number) == (1, 2)
    assert old.continuation_reason == current.continuation_reason == "meeting_memory_limit"
    assert current.ledger_generation > old.ledger_generation
    assert len(tuple(tmp_path.rglob("*.inprogress.md"))) == 1
    assert len(
        [path for path in tmp_path.rglob("*.md") if not path.name.endswith(".inprogress.md")]
    ) == 1

    await coordinator.aclose()
    await memory.aclose()
    await store.stop(final_checkpoint=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_write", [1, 2], ids=["finalize", "start"])
async def test_rollover_failure_keeps_old_store_and_memory_intact(
    tmp_path: Path,
    failed_write: int,
) -> None:
    store = make_store(tmp_path, FIRST_ID)
    await store.start("Long Review")
    first = me_final(text="retained in old segment")
    await store.append_transcript(first)
    assert await store.checkpoint(force=True) is True
    original_path = store.inprogress_path
    writes = 0

    async def staged_writer(path: Path, data: str) -> None:
        nonlocal writes
        writes += 1
        if writes == failed_write:
            raise OSError("injected continuation failure")
        path.write_text(data, encoding="utf-8")

    store.atomic_writer = staged_writer

    async def continue_segment(reason: str) -> None:
        await store.continue_segment(meeting_id=SECOND_ID, reason=reason)

    memory = MeetingMemory(
        FakeEmbeddingProvider(),
        maximum_events=1,
        continuation_handler=continue_segment,
    )
    await memory.append_final(first)

    with pytest.raises(StorageCheckpointError):
        await memory.prepare_append(second_final())

    assert memory.event_count == 1
    assert memory.segment_number == 1
    assert store.meeting_id == FIRST_ID
    assert store.ledger.entries[0].text == first.text
    assert store.inprogress_path == original_path
    assert original_path is not None and original_path.exists()
    assert not [
        path for path in tmp_path.rglob("*.md") if not path.name.endswith(".inprogress.md")
    ]

    await memory.aclose()
    await store.stop(final_checkpoint=False)


@pytest.mark.asyncio
async def test_recovered_current_segment_preserves_series_and_can_continue_again(
    tmp_path: Path,
) -> None:
    first_store = make_store(tmp_path, FIRST_ID)
    await first_store.start("Long Review")
    await first_store.append_transcript(me_final(text="segment one"))
    assert await first_store.checkpoint(force=True) is True
    await first_store.continue_segment(
        meeting_id=SECOND_ID,
        reason="meeting_memory_limit",
    )
    await first_store.append_transcript(second_final())
    assert await first_store.checkpoint(force=True) is True
    recovered = await first_store.restore(SECOND_ID)
    await first_store.stop(final_checkpoint=False)

    resumed = make_store(tmp_path, SECOND_ID)
    await resumed.resume(recovered)
    await resumed.continue_segment(
        meeting_id=THIRD_ID,
        reason="meeting_memory_limit",
    )
    assert resumed.series_id == FIRST_ID
    assert resumed.segment_number == 3
    assert resumed.previous_segment_id == SECOND_ID
    assert resumed.ledger_generation == recovered.ledger_generation
    third = await resumed.restore(THIRD_ID)
    assert third.series_id == FIRST_ID
    assert third.segment_number == 3
    assert third.previous_segment_id == SECOND_ID
    await resumed.stop(final_checkpoint=False)


@pytest.mark.asyncio
async def test_runtime_manager_supplies_production_continuation_handler(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handlers: list[object] = []

    class TrackingMeetingMemory(MeetingMemory):
        def __init__(self, *args: object, **kwargs: object) -> None:
            handlers.append(kwargs.get("continuation_handler"))
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(runtime_module, "MeetingMemory", TrackingMeetingMemory)
    configuration = runtime_configuration(tmp_path)
    metrics = MetricsLogger(tmp_path / "metrics.jsonl")
    manager = RuntimeManager(
        configuration.profile,
        CredentialVault(),
        metrics,
        component_factory=FakeComponentFactory(
            ScriptedSpeech(), FakeEmbedding(), FakeIndexer()
        ),
        meeting_id_factory=iter((FIRST_ID, SECOND_ID)).__next__,
    )
    await manager.on_configuration(configuration)
    await manager.on_command(start_command(runtime_module.uuid4()))

    assert len(handlers) == 1
    assert callable(handlers[0])

    await manager.aclose()
    metrics.close()
