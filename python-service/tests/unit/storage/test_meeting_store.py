import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from copilot_service.domain.meeting_memory import (
    MeetingMemorySnapshotV1,
    MemoryAnchorV1,
    MemoryItemKind,
    MemoryItemV1,
    sha256_text,
)
from copilot_service.storage.meeting_store import MeetingStore, StorageCheckpointError
from tests.factories import partial, remote_final, source_ref, suggestion_final
from tests.unit.storage.helpers import fixed_clock, make_store


async def test_store_auto_checkpoints_at_five_seconds_and_finalizes(tmp_path: Path) -> None:
    clock = fixed_clock()
    store = make_store(tmp_path, clock)
    await store.start("Thursday Review")
    await store.append_transcript(remote_final(text="Can we ship?"))

    await clock.advance_and_run(4.9)
    assert not list(tmp_path.rglob("*.inprogress.md"))
    await clock.advance_and_run(0.1)
    await clock.advance_and_run(0)

    checkpoints = list(tmp_path.rglob("*.inprogress.md"))
    assert len(checkpoints) == 1
    output = await store.finalize()
    assert output.name == "1200-Thursday Review.md"
    assert output.exists()
    assert not list(tmp_path.rglob("*.inprogress.md"))
    assert not list(tmp_path.rglob("*.wav"))


async def test_store_rejects_partial_events_and_idempotently_replays_finals(tmp_path: Path) -> None:
    store = make_store(tmp_path, fixed_clock())
    await store.start("Review")
    event = remote_final(text="same final")

    assert await store.append_transcript(event) is True
    assert await store.append_transcript(event) is False
    assert store.ledger_generation == 1
    with pytest.raises(ValueError, match="final"):
        await store.append_transcript(partial("remote:100:420", 1, "partial"))

    await store.stop(final_checkpoint=False)


async def test_new_request_replaces_selected_suggestion_and_sources_across_recovery(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path, fixed_clock())
    await store.start("Review")
    await store.append_transcript(remote_final(text="What changed?"))
    original = suggestion_final(request_id="request-1", text="Old answer [S1].")
    replacement = suggestion_final(
        request_id="forced-1",
        text="Replacement answer [S2].",
        knowledge_source_ids=["S2"],
    )
    original_source = source_ref("S1")
    replacement_source = replace(
        source_ref("S2"),
        chunk_id="2" * 64,
        relative_path="plans/replacement.md",
        title="Replacement",
    )

    assert await store.append_suggestion(
        original,
        source_refs=(original_source,),
    ) is True
    assert await store.append_suggestion(
        replacement,
        source_refs=(replacement_source,),
    ) is True
    assert await store.checkpoint(force=True) is True
    await store.stop(final_checkpoint=False)

    restarted = make_store(tmp_path, fixed_clock())
    recovered = await restarted.restore(restarted.meeting_id)
    await restarted.resume(recovered)

    assert [(item.request_id, item.text) for item in recovered.suggestions] == [
        ("forced-1", "Replacement answer [S2].")
    ]
    assert [
        (item.request_id, item.source_id, item.relative_path)
        for item in recovered.sources
    ] == [("forced-1", "S2", "plans/replacement.md")]
    assert await restarted.append_suggestion(
        replacement,
        source_refs=(replacement_source,),
    ) is False
    await restarted.stop(final_checkpoint=False)


async def test_same_request_id_with_conflicting_suggestion_is_rejected(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path, fixed_clock())
    await store.start("Review")
    await store.append_transcript(remote_final(text="What changed?"))
    original = suggestion_final(request_id="request-1", text="Old answer [S1].")
    await store.append_suggestion(original, source_refs=(source_ref(),))

    with pytest.raises(ValueError, match="suggestion identity conflicts"):
        await store.append_suggestion(
            original.model_copy(update={"text": "Conflicting answer [S1]."}),
            source_refs=(source_ref(),),
        )

    await store.stop(final_checkpoint=False)


async def test_assembled_question_is_recovered_and_rendered_with_final_answer(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path, fixed_clock())
    await store.start("Interview")
    await store.append_transcript(remote_final(text="具体流程是什么"))
    suggestion = suggestion_final(
        assembly_id="assembly-interview-1",
        assembly_revision=2,
        assembled_question="你平时怎么挖掘 Alpha\n具体流程是什么",
    )

    assert await store.append_suggestion(
        suggestion,
        source_refs=(source_ref(),),
    )
    assert await store.checkpoint(force=True)
    markdown = next(tmp_path.rglob("*.inprogress.md")).read_text("utf-8")
    recovered = await store.restore(store.meeting_id)

    assert recovered.suggestions[0].assembly_id == "assembly-interview-1"
    assert recovered.suggestions[0].assembly_revision == 2
    assert (
        recovered.suggestions[0].assembled_question
        == "你平时怎么挖掘 Alpha\n具体流程是什么"
    )
    assert "Question: 你平时怎么挖掘 Alpha\n  具体流程是什么" in markdown
    await store.stop(final_checkpoint=False)


async def test_invalid_replacement_keeps_current_suggestion_and_sources(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path, fixed_clock())
    await store.start("Review")
    await store.append_transcript(remote_final(text="What changed?"))
    original = suggestion_final(request_id="request-1", text="Old answer [S1].")
    await store.append_suggestion(original, source_refs=(source_ref("S1"),))
    invalid_replacement = suggestion_final(
        request_id="forced-1",
        text="Replacement answer [S2].",
        knowledge_source_ids=["S2"],
    )

    with pytest.raises(ValueError, match="source references must match"):
        await store.append_suggestion(
            invalid_replacement,
            source_refs=(source_ref("S1"),),
        )
    assert await store.checkpoint(force=True) is True

    recovered = await store.restore(store.meeting_id)
    assert [(item.request_id, item.text) for item in recovered.suggestions] == [
        ("request-1", "Old answer [S1].")
    ]
    assert [(item.request_id, item.source_id) for item in recovered.sources] == [
        ("request-1", "S1")
    ]
    await store.stop(final_checkpoint=False)


async def test_memory_snapshot_requires_current_generation_and_marks_dirty(tmp_path: Path) -> None:
    clock = fixed_clock()
    store = make_store(tmp_path, clock)
    await store.start("Review")
    event = remote_final(text="Ship Friday 🚀")
    await store.append_transcript(event)
    anchor = MemoryAnchorV1(
        session_id=event.session_id,
        utterance_id=event.utterance_id,
        start_char=0,
        end_char=11,
        span_sha256=sha256_text("Ship Friday"),
    )
    current = MeetingMemorySnapshotV1(
        ledger_generation=store.ledger_generation,
        items=(MemoryItemV1(kind=MemoryItemKind.DECISION, anchors=(anchor,)),),
    )

    assert await store.checkpoint(force=True) is True
    assert store.autosave.dirty is False
    assert await store.update_memory_snapshot(current, store.ledger_generation) is True
    assert store.autosave.dirty is True
    await clock.advance_and_run(5)
    await clock.advance_and_run(0)
    assert "Ship Friday" in next(tmp_path.rglob("*.inprogress.md")).read_text("utf-8")
    stale = MeetingMemorySnapshotV1(ledger_generation=0, items=())
    assert await store.update_memory_snapshot(stale, 0) is False

    await store.stop(final_checkpoint=False)


async def test_pause_forces_a_checkpoint_before_returning(tmp_path: Path) -> None:
    store = make_store(tmp_path, fixed_clock())
    await store.start("Review")
    await store.append_transcript(remote_final())

    assert await store.pause() is True
    assert len(list(tmp_path.rglob("*.inprogress.md"))) == 1
    await store.stop(final_checkpoint=False)


async def test_finalize_preserves_inprogress_file_when_forced_save_fails(tmp_path: Path) -> None:
    writes = 0

    async def failing_writer(_path: Path, _data: str) -> None:
        nonlocal writes
        writes += 1
        if writes > 1:
            raise OSError("disk full")
        _path.write_text(_data, encoding="utf-8")

    store = make_store(tmp_path, fixed_clock())
    store.atomic_writer = failing_writer
    await store.start("Review")
    await store.append_transcript(remote_final())
    assert await store.checkpoint(force=True) is True
    await store.append_suggestion(suggestion_final(), source_refs=(source_ref(),))

    with pytest.raises(StorageCheckpointError) as raised:
        await store.finalize()

    assert raised.value.retryable is True
    assert list(tmp_path.rglob("*.inprogress.md"))
    assert not [path for path in tmp_path.rglob("*.md") if ".inprogress" not in path.name]
    await store.stop(final_checkpoint=False)


async def test_finalize_timeout_preserves_last_successful_inprogress_file(tmp_path: Path) -> None:
    blocked = False
    release = asyncio.Event()

    async def writer(path: Path, data: str) -> None:
        nonlocal blocked
        if path.exists():
            blocked = True
            await release.wait()
        else:
            path.write_text(data, "utf-8")

    clock = fixed_clock()
    store = MeetingStore(
        output_root=tmp_path,
        clock=clock,
        meeting_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        answer_language="auto",
        knowledge_index_version="knowledge-v1",
        asr_model="asr-v1",
        llm_model="llm-v1",
        atomic_writer=writer,
        finalize_timeout_seconds=0.01,
    )
    await store.start("Review")
    await store.append_transcript(remote_final())
    assert await store.checkpoint(force=True) is True
    await store.append_suggestion(suggestion_final(), source_refs=(source_ref(),))

    with pytest.raises(StorageCheckpointError) as raised:
        await store.finalize()

    assert blocked is True
    assert raised.value.code == "storage_checkpoint_timeout"
    assert list(tmp_path.rglob("*.inprogress.md"))
    await store.stop(final_checkpoint=False)


async def test_duplicate_filename_gets_meeting_id_suffix(tmp_path: Path) -> None:
    first = make_store(tmp_path, fixed_clock())
    await first.start("Review")
    await first.append_transcript(remote_final())
    first_output = await first.finalize()

    second = make_store(tmp_path, fixed_clock())
    await second.start("Review")
    await second.append_transcript(remote_final())
    second_output = await second.finalize()

    assert first_output.name == "1200-Review.md"
    assert second_output.name == "1200-Review-aaaaaaaa.md"
