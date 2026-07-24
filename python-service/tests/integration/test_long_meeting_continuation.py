from __future__ import annotations

import asyncio
import contextlib
import threading
from pathlib import Path

import pytest

import copilot_service.runtime as runtime_module
from copilot_service.config import RecoveryCatalog
from copilot_service.domain.meeting_memory import MeetingMemorySnapshotV1
from copilot_service.ipc.credential_pipe import CredentialVault
from copilot_service.metrics.logger import MetricsLogger
from copilot_service.orchestration.coordinator import RealtimeCoordinator
from copilot_service.orchestration.meeting_memory import MeetingMemory
from copilot_service.runtime import RuntimeManager
from copilot_service.storage.meeting_store import (
    MeetingRecoveryError,
    MeetingStore,
    StorageCheckpointError,
)
from copilot_service.speech.echo import EchoClassification
from copilot_service.speech.pipeline import ProcessedTranscript
from tests.factories import me_final, remote_final, source_ref, suggestion_final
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
FOURTH_ID = "meeting-series-0004"


def make_store(
    root: Path,
    meeting_id: str,
    *,
    maximum_events: int = 10_000,
    maximum_transcript_bytes: int = 16 * 1024 * 1024,
) -> MeetingStore:
    return MeetingStore(
        output_root=root,
        clock=fixed_clock(),
        meeting_id=meeting_id,
        answer_language="auto",
        knowledge_index_version="knowledge-v1",
        asr_model="asr-v1",
        llm_model="llm-v1",
        maximum_events=maximum_events,
        maximum_transcript_bytes=maximum_transcript_bytes,
    )


def second_final():
    return me_final(
        utterance_id="me:421:520",
        text="boundary belongs to segment two",
        end_sequence=520,
        capture_start_monotonic_ns=1_100_000_000,
        capture_end_monotonic_ns=2_000_000_000,
    )


def make_coordinator(store: MeetingStore, memory: MeetingMemory) -> RealtimeCoordinator:
    return RealtimeCoordinator(
        embedding_provider=FakeEmbeddingProvider(),
        retriever=FakeRetriever(),
        meeting_memory=memory,
        generator=FakeGenerator(),
        meeting_store=store,
        event_sink=RecordingSink(),
        context_limits=runtime_module.ProviderContextLimits(8192),
        clock=fixed_clock(),
    )


async def start_blocked_rollover(
    store: MeetingStore,
    *,
    next_id: str = SECOND_ID,
) -> tuple[asyncio.Task[Path], asyncio.Event]:
    entered = asyncio.Event()
    release = asyncio.Event()

    async def writer(path: Path, data: str) -> None:
        entered.set()
        await release.wait()
        path.write_text(data, encoding="utf-8")

    store.atomic_writer = writer
    task = asyncio.create_task(
        store.continue_segment(
            meeting_id=next_id,
            reason="meeting_memory_limit",
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=1)
    return task, release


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
async def test_late_transcript_waits_for_rollover_and_is_persisted_in_new_segment(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path, FIRST_ID)
    await store.start("Long Review")
    first = me_final(text="first")
    late = second_final()
    await store.append_transcript(first)
    assert await store.checkpoint(force=True) is True
    rollover, release = await start_blocked_rollover(store)

    late_append = asyncio.create_task(store.append_transcript(late))
    await asyncio.sleep(0)
    release.set()
    assert await asyncio.wait_for(late_append, timeout=1) is True
    await asyncio.wait_for(rollover, timeout=1)
    assert await store.checkpoint(force=True) is True

    old = await store.restore(FIRST_ID)
    current = await store.restore(SECOND_ID)
    assert [entry.text for entry in old.ledger.entries] == [first.text]
    assert [entry.text for entry in current.ledger.entries] == [late.text]
    await store.stop(final_checkpoint=False)


@pytest.mark.asyncio
async def test_late_suggestion_is_not_acknowledged_then_lost_during_rollover(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path, FIRST_ID)
    await store.start("Long Review")
    await store.append_transcript(remote_final())
    assert await store.checkpoint(force=True) is True
    rollover, release = await start_blocked_rollover(store)

    late_append = asyncio.create_task(
        store.append_suggestion(suggestion_final(), source_refs=(source_ref(),))
    )
    await asyncio.sleep(0)
    release.set()
    accepted = await asyncio.wait_for(late_append, timeout=1)
    await asyncio.wait_for(rollover, timeout=1)

    assert accepted is False
    await store.stop(final_checkpoint=False)


@pytest.mark.asyncio
async def test_late_memory_snapshot_is_not_acknowledged_then_lost_during_rollover(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path, FIRST_ID)
    await store.start("Long Review")
    await store.append_transcript(remote_final())
    assert await store.checkpoint(force=True) is True
    snapshot = MeetingMemorySnapshotV1(ledger_generation=store.ledger_generation)
    rollover, release = await start_blocked_rollover(store)

    late_update = asyncio.create_task(
        store.update_memory_snapshot(snapshot, store.ledger_generation)
    )
    await asyncio.sleep(0)
    release.set()
    accepted = await asyncio.wait_for(late_update, timeout=1)
    await asyncio.wait_for(rollover, timeout=1)

    assert accepted is False
    await store.stop(final_checkpoint=False)


@pytest.mark.asyncio
async def test_external_checkpoint_waits_for_rollover_and_never_recreates_old_path(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path, FIRST_ID)
    await store.start("Long Review")
    await store.append_transcript(remote_final())
    assert await store.checkpoint(force=True) is True
    old_path = store.inprogress_path
    assert old_path is not None
    calls: list[Path] = []
    entered = (asyncio.Event(), asyncio.Event())
    release = (asyncio.Event(), asyncio.Event())

    async def writer(path: Path, data: str) -> None:
        index = len(calls)
        calls.append(path)
        if index < 2:
            entered[index].set()
            await release[index].wait()
        path.write_text(data, encoding="utf-8")

    store.atomic_writer = writer
    rollover = asyncio.create_task(
        store.continue_segment(
            meeting_id=SECOND_ID,
            reason="meeting_memory_limit",
        )
    )
    await asyncio.wait_for(entered[0].wait(), timeout=1)
    checkpoint = asyncio.create_task(store.checkpoint(force=True))
    await asyncio.sleep(0)
    release[0].set()
    await asyncio.wait_for(entered[1].wait(), timeout=1)
    release[1].set()
    await asyncio.wait_for(asyncio.gather(rollover, checkpoint), timeout=1)

    assert calls[1:]
    assert all(path != old_path for path in calls[1:])
    assert calls[-1] == store.inprogress_path
    assert not old_path.exists()
    assert len(tuple(tmp_path.rglob("*.inprogress.md"))) == 1
    await store.stop(final_checkpoint=False)


@pytest.mark.asyncio
async def test_concurrent_rollovers_cannot_reuse_the_same_segment_id(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path, FIRST_ID)
    await store.start("Long Review")
    await store.append_transcript(remote_final())
    assert await store.checkpoint(force=True) is True
    rollover, release = await start_blocked_rollover(store)

    duplicate = asyncio.create_task(
        store.continue_segment(
            meeting_id=SECOND_ID,
            reason="meeting_memory_limit",
        )
    )
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait_for(rollover, timeout=1)
    with pytest.raises(ValueError, match="meeting_id must be unique"):
        await asyncio.wait_for(duplicate, timeout=1)

    assert store.meeting_id == SECOND_ID
    assert store.segment_number == 2
    await store.stop(final_checkpoint=False)


@pytest.mark.asyncio
async def test_oversized_final_rolls_once_and_store_and_memory_stay_aligned(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path, FIRST_ID, maximum_transcript_bytes=3)
    await store.start("Long Review")
    ids = iter((SECOND_ID, THIRD_ID))

    async def continue_segment(reason: str) -> None:
        await store.continue_segment(meeting_id=next(ids), reason=reason)

    memory = MeetingMemory(
        FakeEmbeddingProvider(),
        maximum_transcript_bytes=3,
        continuation_handler=continue_segment,
    )
    coordinator = make_coordinator(store, memory)
    first = me_final(text="a")
    oversized = second_final().model_copy(update={"text": "1234"})

    await coordinator.on_transcript(first)
    await coordinator.on_transcript(oversized)
    assert await store.checkpoint(force=True) is True

    assert store.meeting_id == SECOND_ID
    assert store.segment_number == memory.segment_number == 2
    assert memory.event_count == 1
    assert memory.transcript_bytes == 4
    current = await store.restore(SECOND_ID)
    assert [entry.text for entry in current.ledger.entries] == ["1234"]
    await coordinator.aclose()
    await memory.aclose()
    await store.stop(final_checkpoint=False)


@pytest.mark.asyncio
async def test_context_ineligible_final_still_rolls_persisted_store_boundary(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path, FIRST_ID, maximum_events=1)
    await store.start("Long Review")

    async def continue_segment(reason: str) -> None:
        await store.continue_segment(meeting_id=SECOND_ID, reason=reason)

    memory = MeetingMemory(
        FakeEmbeddingProvider(), continuation_handler=continue_segment
    )
    coordinator = make_coordinator(store, memory)
    first = me_final(text="ineligible one")
    boundary = second_final()

    for event in (first, boundary):
        await coordinator.on_transcript(
            ProcessedTranscript(
                event=event,
                should_generate=False,
                context_eligible=False,
                echo=EchoClassification.DUPLICATE,
            )
        )
    assert await store.checkpoint(force=True) is True

    old = await store.restore(FIRST_ID)
    current = await store.restore(SECOND_ID)
    assert [entry.text for entry in old.ledger.entries] == [first.text]
    assert [entry.text for entry in current.ledger.entries] == [boundary.text]
    assert memory.event_count == 0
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
@pytest.mark.parametrize(
    "cancel_stage",
    ("finalize", "rename", "autosave_restart", "start"),
)
async def test_cancelled_rollover_restores_store_memory_and_files(
    tmp_path: Path,
    cancel_stage: str,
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
    coordinator = make_coordinator(store, memory)
    first = me_final(text="retained after cancellation")
    boundary = second_final()
    await coordinator.on_transcript(first)
    assert await store.checkpoint(force=True) is True
    original_path = store.inprogress_path
    assert original_path is not None
    entered = asyncio.Event()
    settled = asyncio.Event()
    release_async = asyncio.Event()
    release_thread = threading.Event()
    event_loop = asyncio.get_running_loop()
    original_writer = store.atomic_writer
    original_rename = store._rename_and_fsync
    original_start = store.autosave.start

    if cancel_stage in {"finalize", "start"}:
        writes = 0
        target_write = 1 if cancel_stage == "finalize" else 2

        async def staged_writer(path: Path, data: str) -> None:
            nonlocal writes
            writes += 1
            if writes == target_write:
                entered.set()
                try:
                    await release_async.wait()
                finally:
                    settled.set()
            path.write_text(data, encoding="utf-8")

        store.atomic_writer = staged_writer
        release_stage = release_async.set
    elif cancel_stage == "rename":

        def staged_rename(source: Path, destination: Path) -> None:
            event_loop.call_soon_threadsafe(entered.set)
            release_thread.wait()
            try:
                original_rename(source, destination)
            finally:
                event_loop.call_soon_threadsafe(settled.set)

        store._rename_and_fsync = staged_rename  # type: ignore[method-assign]
        release_stage = release_thread.set
    else:

        async def staged_start() -> None:
            await original_start()
            entered.set()
            try:
                await release_async.wait()
            finally:
                settled.set()

        store.autosave.start = staged_start  # type: ignore[method-assign]
        release_stage = release_async.set

    rollover = asyncio.create_task(coordinator.on_transcript(boundary))
    await asyncio.wait_for(entered.wait(), timeout=1)
    rollover.cancel()
    release_stage()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(rollover, timeout=2)
    await asyncio.wait_for(settled.wait(), timeout=1)
    store.atomic_writer = original_writer
    store._rename_and_fsync = original_rename  # type: ignore[method-assign]
    store.autosave.start = original_start  # type: ignore[method-assign]

    try:
        assert store.meeting_id == FIRST_ID
        assert store.segment_number == memory.segment_number == 1
        assert store.next_segment_id is None
        assert memory.event_count == 1
        assert [entry.text for entry in store.ledger.entries] == [first.text]
        assert original_path.exists()
        assert tuple(tmp_path.rglob("*.inprogress.md")) == (original_path,)
        assert not [
            path
            for path in tmp_path.rglob("*.md")
            if not path.name.endswith(".inprogress.md")
        ]
        assert await store.checkpoint(force=True) is True
        recovered = await store.restore(FIRST_ID)
        assert recovered.ended_at is None
        assert recovered.next_segment_id is None
        assert recovered.known_segment_ids == (FIRST_ID,)

        await coordinator.on_transcript(boundary)
        assert store.meeting_id == SECOND_ID
        assert store.segment_number == memory.segment_number == 2
        assert memory.event_count == 1
        assert [entry.text for entry in store.ledger.entries] == [boundary.text]
        assert await store.checkpoint(force=True) is True
        current = await store.restore(SECOND_ID)
        assert [entry.text for entry in current.ledger.entries] == [boundary.text]
    finally:
        await coordinator.aclose()
        await memory.aclose()
        await store.stop(final_checkpoint=False)


@pytest.mark.asyncio
async def test_cancelled_rollover_with_failed_rollback_poison_store_and_queued_same_id(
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
    coordinator = make_coordinator(store, memory)
    await coordinator.on_transcript(me_final(text="segment one"))
    assert await store.checkpoint(force=True) is True
    original_path = store.inprogress_path
    assert original_path is not None
    archive_path = original_path.with_name(
        original_path.name.removesuffix(".inprogress.md") + ".md"
    )
    original_rename = store._rename_and_fsync
    entered = asyncio.Event()
    release = asyncio.Event()
    writes = 0

    async def staged_writer(path: Path, data: str) -> None:
        nonlocal writes
        writes += 1
        if writes == 2:
            entered.set()
            await release.wait()
        path.write_text(data, encoding="utf-8")

    def failing_rollback_rename(source: Path, destination: Path) -> None:
        if source == archive_path and destination == original_path:
            raise OSError("injected rollback failure")
        original_rename(source, destination)

    store.atomic_writer = staged_writer
    store._rename_and_fsync = failing_rollback_rename  # type: ignore[method-assign]
    rollover = asyncio.create_task(coordinator.on_transcript(second_final()))
    await asyncio.wait_for(entered.wait(), timeout=1)
    queued_continuation = asyncio.create_task(
        store.continue_segment(
            meeting_id=SECOND_ID,
            reason="meeting_memory_limit",
        )
    )
    await asyncio.sleep(0)
    rollover.cancel()
    release.set()

    try:
        with pytest.raises(StorageCheckpointError) as raised:
            await asyncio.wait_for(rollover, timeout=2)
        assert raised.value.code == "storage_continuation_rollback_failed"
        assert raised.value.retryable is False
        with pytest.raises(StorageCheckpointError) as queued:
            await asyncio.wait_for(queued_continuation, timeout=1)
        assert queued.value.code == "storage_continuation_rollback_failed"
        assert queued.value.retryable is False
        assert writes == 2
        with pytest.raises(StorageCheckpointError) as poisoned:
            await asyncio.wait_for(
                store.append_transcript(second_final()),
                timeout=1,
            )
        assert poisoned.value.code == "storage_continuation_rollback_failed"
        assert poisoned.value.retryable is False
    finally:
        store._rename_and_fsync = original_rename  # type: ignore[method-assign]
        with contextlib.suppress(StorageCheckpointError):
            await coordinator.aclose()
        await memory.aclose()
        await store.stop(final_checkpoint=False)


@pytest.mark.asyncio
async def test_failed_rollback_restart_poison_precedes_stale_segment_discards(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path, FIRST_ID)
    await store.start("Long Review")
    await store.append_transcript(me_final(text="segment one"))
    assert await store.checkpoint(force=True) is True
    original_writer = store.atomic_writer
    original_start = store.autosave.start
    entered = asyncio.Event()
    release = asyncio.Event()
    writes = 0
    starts = 0

    async def staged_writer(path: Path, data: str) -> None:
        nonlocal writes
        writes += 1
        if writes == 2:
            entered.set()
            await release.wait()
        path.write_text(data, encoding="utf-8")

    async def failing_rollback_start() -> None:
        nonlocal starts
        starts += 1
        if starts == 2:
            raise OSError("injected rollback restart failure")
        await original_start()

    store.atomic_writer = staged_writer
    store.autosave.start = failing_rollback_start  # type: ignore[method-assign]
    rollover = asyncio.create_task(
        store.continue_segment(
            meeting_id=SECOND_ID,
            reason="meeting_memory_limit",
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=1)
    assert store.meeting_id == SECOND_ID
    queued_suggestion = asyncio.create_task(store.append_suggestion(suggestion_final()))
    queued_memory = asyncio.create_task(
        store.update_memory_snapshot(
            MeetingMemorySnapshotV1(ledger_generation=store.ledger_generation),
            store.ledger_generation,
        )
    )
    queued_final_stop = asyncio.create_task(store.stop(final_checkpoint=True))
    await asyncio.sleep(0)
    rollover.cancel()
    release.set()

    try:
        with pytest.raises(StorageCheckpointError) as raised:
            await asyncio.wait_for(rollover, timeout=2)
        assert raised.value.code == "storage_continuation_rollback_failed"
        assert raised.value.retryable is False
        for queued in (queued_suggestion, queued_memory, queued_final_stop):
            with pytest.raises(StorageCheckpointError) as poisoned:
                await asyncio.wait_for(queued, timeout=1)
            assert poisoned.value.code == "storage_continuation_rollback_failed"
            assert poisoned.value.retryable is False
        assert writes == 2
    finally:
        store.atomic_writer = original_writer
        store.autosave.start = original_start  # type: ignore[method-assign]
        with contextlib.suppress(StorageCheckpointError):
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
    assert third.known_segment_ids == (FIRST_ID, SECOND_ID, THIRD_ID)
    await resumed.stop(final_checkpoint=False)


async def create_three_segment_chain(root: Path):
    store = make_store(root, FIRST_ID)
    await store.start("Long Review")
    await store.append_transcript(me_final(text="segment one"))
    assert await store.checkpoint(force=True) is True
    await store.continue_segment(
        meeting_id=SECOND_ID,
        reason="meeting_memory_limit",
    )
    await store.append_transcript(second_final())
    assert await store.checkpoint(force=True) is True
    await store.continue_segment(
        meeting_id=THIRD_ID,
        reason="meeting_memory_limit",
    )
    third = me_final(
        utterance_id="me:521:620",
        text="segment three",
        end_sequence=620,
        capture_start_monotonic_ns=2_100_000_000,
        capture_end_monotonic_ns=3_000_000_000,
    )
    await store.append_transcript(third)
    assert await store.checkpoint(force=True) is True
    recovered = await store.restore(THIRD_ID)
    await store.stop(final_checkpoint=False)
    return recovered


@pytest.mark.asyncio
async def test_recovery_rejects_duplicate_current_segment_documents(
    tmp_path: Path,
) -> None:
    recovered = await create_three_segment_chain(tmp_path)
    duplicate = recovered.path.with_name("duplicate-current.inprogress.md")
    duplicate.write_text(recovered.path.read_text(encoding="utf-8"), encoding="utf-8")
    store = make_store(tmp_path, THIRD_ID)

    with pytest.raises(
        MeetingRecoveryError,
        match="meeting_continuation_chain_invalid",
    ):
        await store.restore(THIRD_ID)


@pytest.mark.asyncio
async def test_production_recovery_catalog_preserves_the_full_segment_chain(
    tmp_path: Path,
) -> None:
    await create_three_segment_chain(tmp_path)

    recovered = RecoveryCatalog(tmp_path).restore(THIRD_ID)

    assert recovered.known_segment_ids == (FIRST_ID, SECOND_ID, THIRD_ID)


@pytest.mark.asyncio
async def test_runtime_recovery_reserves_every_historical_segment_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configuration = runtime_configuration(tmp_path)
    await create_three_segment_chain(configuration.meeting_output_root)
    recovered = RecoveryCatalog(configuration.meeting_output_root).restore(THIRD_ID)
    handlers: list[object] = []

    class TrackingMeetingMemory(MeetingMemory):
        def __init__(self, *args: object, **kwargs: object) -> None:
            handlers.append(kwargs.get("continuation_handler"))
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(runtime_module, "MeetingMemory", TrackingMeetingMemory)
    metrics = MetricsLogger(tmp_path / "metrics-chain.jsonl")
    manager = RuntimeManager(
        configuration.profile,
        CredentialVault(),
        metrics,
        component_factory=FakeComponentFactory(
            ScriptedSpeech(), FakeEmbedding(), FakeIndexer()
        ),
        meeting_id_factory=iter((FIRST_ID, FOURTH_ID)).__next__,
    )
    await manager.on_configuration(configuration)
    await manager.on_restore(recovered)
    handler = handlers[0]
    assert callable(handler)

    await handler("meeting_memory_limit")

    session = manager._session
    assert session is not None
    assert session.store.meeting_id == FOURTH_ID
    await manager.aclose()
    metrics.close()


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
