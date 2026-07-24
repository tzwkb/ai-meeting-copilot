import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError

from copilot_service.domain.meeting_memory import (
    MeetingMemorySnapshotV1,
    MemoryAnchorV1,
    MemoryItemKind,
    MemoryItemV1,
    TranscriptLedgerStateV1,
    resolve_memory_anchor,
    sha256_text,
)
from copilot_service.domain.models import FinalRevisionCursor, SuggestionCursor
from copilot_service.storage.meeting_store import MeetingRecoveryError
from copilot_service.vector.models import SourceRef
from tests.factories import remote_final, suggestion_final
from tests.unit.storage.helpers import MEETING_ID, fixed_clock, make_store


def _source() -> SourceRef:
    return SourceRef(
        source_id="S1",
        chunk_id="1" * 64,
        document_id="doc-1",
        document_revision="rev-1",
        relative_path="plans/release.md",
        title="Release",
        heading_path=("Delivery",),
        source_start_char=0,
        source_end_char=12,
        content="Ship Friday",
        content_hash=sha256_text("Ship Friday"),
        modified_at="2026-07-17T08:00:00Z",
        score=0.8,
    )


def _replace_state(path: Path, heading: str, mutate: Callable[[dict[str, Any]], None]) -> None:
    markdown = path.read_text(encoding="utf-8")
    pattern = re.compile(rf"(## {re.escape(heading)}\n```json\n)(.*?)(\n```)", re.DOTALL)
    match = pattern.search(markdown)
    assert match is not None
    payload = json.loads(match.group(2))
    mutate(payload)
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    path.write_text(markdown[: match.start(2)] + canonical + markdown[match.end(2) :], "utf-8")


async def test_recovery_round_trips_epochs_revisions_unicode_cursors_and_sources(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path, fixed_clock())
    await store.start("发布 🚀")
    first = remote_final(text="Same text")
    revised = remote_final(revision=2, text="Ship Friday 🚀")
    same_other_id = remote_final(
        utterance_id="remote:421:520",
        end_sequence=520,
        text="Same text",
    )
    restarted = remote_final(
        session_id=UUID("22222222-2222-4222-8222-222222222222"),
        utterance_id=first.utterance_id,
        text="Same text",
    )
    await store.append_transcript(first)
    await store.append_transcript(revised)
    await store.append_transcript(same_other_id)
    await store.append_transcript(restarted)
    await store.append_suggestion(suggestion_final(), source_refs=(_source(),))
    anchor_one = MemoryAnchorV1(
        session_id=revised.session_id,
        utterance_id=revised.utterance_id,
        start_char=0,
        end_char=11,
        span_sha256=sha256_text("Ship Friday"),
    )
    anchor_two = MemoryAnchorV1(
        session_id=restarted.session_id,
        utterance_id=restarted.utterance_id,
        start_char=0,
        end_char=4,
        span_sha256=sha256_text("Same"),
    )
    snapshot = MeetingMemorySnapshotV1(
        ledger_generation=store.ledger_generation,
        items=(
            MemoryItemV1(kind=MemoryItemKind.DECISION, anchors=(anchor_one,)),
            MemoryItemV1(kind=MemoryItemKind.ACTION, anchors=(anchor_two,)),
        ),
    )
    await store.update_memory_snapshot(snapshot, store.ledger_generation)
    await store.checkpoint(force=True)

    recovered = await store.restore(MEETING_ID)

    assert recovered.ledger.entries[0].model_dump() == store.ledger.entries[0].model_dump()
    assert [entry.revision for entry in recovered.ledger.entries] == [1, 2, 1, 1]
    assert recovered.ledger.entries[0].utterance_id != recovered.ledger.entries[2].utterance_id
    assert recovered.ledger.entries[0].text == recovered.ledger.entries[2].text
    assert recovered.last_final_revision_cursor == FinalRevisionCursor(
        session_id=restarted.session_id,
        utterance_id=restarted.utterance_id,
        revision=1,
        end_sequence=420,
    )
    assert recovered.completed_suggestion_cursor == SuggestionCursor(
        session_id=first.session_id,
        trigger_utterance_id=first.utterance_id,
        trigger_revision=1,
        end_sequence=420,
    )
    assert recovered.suggestions[0].text == "answer"
    assert recovered.sources[0].relative_path == "plans/release.md"
    assert recovered.memory_snapshot is not None
    assert resolve_memory_anchor(recovered.ledger, anchor_one) == "Ship Friday"
    assert resolve_memory_anchor(recovered.ledger, anchor_two) == "Same"
    assert await store.append_transcript(restarted) is False
    path = store.inprogress_path
    assert path is not None
    markdown = path.read_text("utf-8")
    assert "service_emitted_monotonic_ns" not in markdown
    assert ".wav" not in markdown
    await store.stop(final_checkpoint=False)


async def test_persistence_models_forbid_duplicate_ids_bare_cursors_and_memory_prose(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path, fixed_clock())
    await store.start("Review")
    event = remote_final(text="trusted")
    await store.append_transcript(event)
    ledger_payload = store.ledger.model_dump(mode="json")
    ledger_payload["entries"].append(dict(ledger_payload["entries"][0]))
    with pytest.raises(ValidationError, match="unique"):
        TranscriptLedgerStateV1.model_validate(ledger_payload)
    bare_cursor = store.ledger.model_dump(mode="json")
    bare_cursor["last_final_revision_cursor"] = 420
    with pytest.raises(ValidationError):
        TranscriptLedgerStateV1.model_validate(bare_cursor)
    with pytest.raises(ValidationError):
        TranscriptLedgerStateV1.model_validate(
            {**store.ledger.model_dump(mode="json"), "schema_version": True}
        )
    anchor = {
        "session_id": str(event.session_id),
        "utterance_id": event.utterance_id,
        "start_char": 0,
        "end_char": 7,
        "span_sha256": sha256_text("trusted"),
    }
    with pytest.raises(ValidationError):
        MemoryItemV1.model_validate(
            {"kind": "decision", "anchors": [anchor], "claim": "unsupported prose"}
        )
    await store.stop(final_checkpoint=False)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda state: state["entries"][0].__setitem__("text", "tampered"),
        lambda state: state["entries"][0].__setitem__("end_sequence", 1),
        lambda state: state.__setitem__("ledger_generation", 999),
        lambda state: state.__setitem__("schema_version", 999),
        lambda state: state.__setitem__("last_final_revision_cursor", 420),
        lambda state: state.__setitem__(
            "last_final_revision_cursor",
            {
                "session_id": "11111111-1111-1111-1111-111111111111",
                "utterance_id": "remote:100:420",
                "revision": 1,
                "end_sequence": 999,
            },
        ),
    ],
    ids=[
        "text-hash",
        "sequence-bounds",
        "generation",
        "schema",
        "bare-cursor",
        "cursor-beyond-ledger",
    ],
)
async def test_corrupt_transcript_state_refuses_live_resume(
    tmp_path: Path, mutate: Callable[[dict[str, Any]], None]
) -> None:
    store = make_store(tmp_path, fixed_clock())
    await store.start("Review")
    await store.append_transcript(remote_final(text="trusted"))
    await store.checkpoint(force=True)
    path = store.inprogress_path
    assert path is not None
    _replace_state(path, "Transcript State", mutate)

    with pytest.raises(MeetingRecoveryError) as raised:
        await store.restore(MEETING_ID)

    assert raised.value.code == "transcript_state_unavailable"
    assert path.exists()
    await store.stop(final_checkpoint=False)


async def test_human_readable_transcript_edits_are_ignored(tmp_path: Path) -> None:
    store = make_store(tmp_path, fixed_clock())
    await store.start("Review")
    await store.append_transcript(remote_final(text="authoritative"))
    await store.checkpoint(force=True)
    path = store.inprogress_path
    assert path is not None
    markdown = path.read_text("utf-8")
    path.write_text(markdown.replace("Remote: authoritative", "Remote: display edit"), "utf-8")

    recovered = await store.restore(MEETING_ID)

    assert recovered.ledger.entries[0].text == "authoritative"
    await store.stop(final_checkpoint=False)


async def test_legacy_markdown_without_continuation_metadata_uses_safe_defaults(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path, fixed_clock())
    await store.start("Review")
    await store.append_transcript(remote_final(text="legacy"))
    assert await store.checkpoint(force=True) is True
    path = store.inprogress_path
    assert path is not None
    markdown = path.read_text("utf-8")
    keys = (
        "series_id",
        "segment_number",
        "previous_segment_id",
        "next_segment_id",
        "continuation_reason",
    )
    legacy = "\n".join(
        line for line in markdown.splitlines() if not line.startswith(keys)
    ) + "\n"
    path.write_text(legacy, "utf-8")

    recovered = await store.restore(MEETING_ID)

    assert recovered.series_id == MEETING_ID
    assert recovered.segment_number == 1
    assert recovered.previous_segment_id is None
    assert recovered.next_segment_id is None
    assert recovered.continuation_reason is None
    await store.stop(final_checkpoint=False)


async def test_noncanonical_transcript_json_refuses_recovery(tmp_path: Path) -> None:
    store = make_store(tmp_path, fixed_clock())
    await store.start("Review")
    await store.append_transcript(remote_final(text="authoritative"))
    await store.checkpoint(force=True)
    path = store.inprogress_path
    assert path is not None
    markdown = path.read_text("utf-8")
    marker = "## Transcript State\n```json\n"
    start = markdown.index(marker) + len(marker)
    path.write_text(markdown[:start] + " " + markdown[start:], "utf-8")

    with pytest.raises(MeetingRecoveryError) as raised:
        await store.restore(MEETING_ID)

    assert raised.value.code == "transcript_state_unavailable"
    await store.stop(final_checkpoint=False)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda state: state.__setitem__("schema_version", 2),
        lambda state: state["items"][0]["anchors"][0].__setitem__(
            "span_sha256", "0" * 64
        ),
    ],
    ids=["unknown-schema", "invalid-anchor"],
)
async def test_corrupt_memory_state_is_discarded_without_losing_ledger(
    tmp_path: Path, mutate: Callable[[dict[str, Any]], None]
) -> None:
    store = make_store(tmp_path, fixed_clock())
    await store.start("Review")
    event = remote_final(text="Ship Friday")
    await store.append_transcript(event)
    anchor = MemoryAnchorV1(
        session_id=event.session_id,
        utterance_id=event.utterance_id,
        start_char=0,
        end_char=11,
        span_sha256=sha256_text("Ship Friday"),
    )
    snapshot = MeetingMemorySnapshotV1(
        ledger_generation=store.ledger_generation,
        items=(MemoryItemV1(kind=MemoryItemKind.DECISION, anchors=(anchor,)),),
    )
    await store.update_memory_snapshot(snapshot, store.ledger_generation)
    await store.checkpoint(force=True)
    path = store.inprogress_path
    assert path is not None
    _replace_state(path, "Meeting Memory State", mutate)

    recovered = await store.restore(MEETING_ID)

    assert recovered.ledger.entries[0].text == "Ship Friday"
    assert recovered.memory_snapshot is None
    assert recovered.warnings == ("memory_snapshot_unavailable",)
    await store.stop(final_checkpoint=False)


@pytest.mark.parametrize("meeting_id", ["../escape", "/tmp/file", "a/b", ".", ".."])
async def test_restore_accepts_only_server_issued_meeting_ids(
    tmp_path: Path, meeting_id: str
) -> None:
    store = make_store(tmp_path, fixed_clock())
    with pytest.raises(ValueError, match="server-issued"):
        await store.restore(meeting_id)
