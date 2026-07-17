import random
from types import SimpleNamespace
from typing import cast
from uuid import UUID, uuid5

import pytest

from copilot_service.config import RuntimeConfigurationError
from copilot_service.domain.models import (
    AudioChannel,
    FinalRevisionCursor,
    ResetAudioStreamCommand,
    ResumeCheckpointCommand,
    SequenceCursor,
    SuggestionCursor,
)
from copilot_service.ipc.gateway import (
    AudioResetLedger,
    AudioSequenceWindow,
    ReplayGuard,
    deterministic_utterance_id,
    restore_checkpoint_state,
)
from copilot_service.storage.meeting_markdown import RecoveredMeeting


_NAMESPACE = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")


def _session(index: int) -> UUID:
    return uuid5(_NAMESPACE, f"capture-epoch-{index}")


def test_ten_thousand_seeded_replay_finals_have_no_duplicates_or_lost_uncompleted() -> None:
    randomizer = random.Random(20260717)
    eligible = 0
    triggered = 0
    duplicate_triggers = 0

    for epoch in range(100):
        session_id = _session(epoch)
        completed_index = randomizer.randrange(-1, 100)
        completed_cursor = (
            SuggestionCursor(
                session_id=session_id,
                trigger_utterance_id=deterministic_utterance_id(
                    AudioChannel.REMOTE,
                    completed_index * 10,
                    completed_index * 10 + 9,
                ),
                trigger_revision=1,
                end_sequence=completed_index * 10 + 9,
            )
            if completed_index >= 0
            else None
        )
        guard = ReplayGuard(
            active_session_id=session_id,
            completed_cursor=completed_cursor,
        )

        ack_sequence = max(0, completed_index * 10)
        command = ResumeCheckpointCommand(
            protocol_version=1,
            type="resume_checkpoint",
            meeting_id=f"meeting-{epoch}",
            ledger_generation=3,
            last_audio_ack=SequenceCursor(
                session_id=session_id,
                sequence=ack_sequence,
            ),
            latest_silence=SequenceCursor(
                session_id=session_id,
                sequence=max(0, ack_sequence - 1),
            ),
            last_context_final=None,
            last_suggestion=completed_cursor,
        )
        persisted_final = FinalRevisionCursor(
            session_id=session_id,
            utterance_id=deterministic_utterance_id(AudioChannel.REMOTE, 0, 999),
            revision=1,
            end_sequence=999,
        )
        persisted = cast(
            RecoveredMeeting,
            SimpleNamespace(
                meeting_id=f"meeting-{epoch}",
                ledger_generation=4,
                last_final_revision_cursor=persisted_final,
                completed_suggestion_cursor=completed_cursor,
            ),
        )
        restored, active = restore_checkpoint_state(command, persisted)
        assert restored.ledger_generation == 4
        assert restored.last_context_final == persisted_final
        assert restored.last_audio_ack == command.last_audio_ack
        assert active == session_id

        for utterance_index in range(100):
            first_sequence = utterance_index * 10
            end_sequence = first_sequence + 9
            utterance_id = deterministic_utterance_id(
                AudioChannel.REMOTE,
                first_sequence,
                end_sequence,
            )
            should_trigger = utterance_index > completed_index
            if should_trigger:
                eligible += 1
            first_result = guard.may_trigger_final(
                session_id=session_id,
                utterance_id=utterance_id,
                revision=1,
                end_sequence=end_sequence,
            )
            assert first_result is should_trigger
            if not first_result:
                continue
            triggered += 1
            guard.mark_completed(
                session_id=session_id,
                utterance_id=utterance_id,
                revision=1,
                end_sequence=end_sequence,
            )
            if guard.may_trigger_final(
                session_id=session_id,
                utterance_id=utterance_id,
                revision=1,
                end_sequence=end_sequence,
            ):
                duplicate_triggers += 1

    assert eligible == triggered
    assert duplicate_triggers == 0


def test_new_capture_epoch_reusing_sequences_is_not_suppressed_by_old_cursor() -> None:
    old_session = _session(1)
    new_session = _session(2)
    utterance_id = deterministic_utterance_id(AudioChannel.REMOTE, 0, 99)
    guard = ReplayGuard(
        active_session_id=new_session,
        completed_cursor=SuggestionCursor(
            session_id=old_session,
            trigger_utterance_id=utterance_id,
            trigger_revision=1,
            end_sequence=99,
        ),
        completed_identities={(old_session, utterance_id, 1)},
    )

    assert guard.may_trigger_final(
        session_id=new_session,
        utterance_id=utterance_id,
        revision=1,
        end_sequence=99,
    )


def test_no_trigger_frames_can_rebuild_context_but_never_trigger() -> None:
    session_id = _session(1)
    guard = ReplayGuard(active_session_id=session_id)

    assert not guard.may_trigger_final(
        session_id=session_id,
        utterance_id=deterministic_utterance_id(AudioChannel.REMOTE, 10, 20),
        revision=1,
        end_sequence=20,
        no_trigger=True,
    )


@pytest.mark.parametrize(
    "reason",
    ["replay_overflow", "capture_overrun", "device_change", "clock_discontinuity"],
)
def test_audio_reset_opens_one_new_sequence_window_and_rejects_late_frames(
    reason: str,
) -> None:
    session_id = _session(1)
    command = ResetAudioStreamCommand(
        protocol_version=1,
        type="reset_audio_stream",
        session_id=session_id,
        reset_id=f"reset-{reason}",
        dropped_after_sequence=50,
        resume_from_sequence=100,
        reason=reason,
    )
    window = AudioSequenceWindow(expected_sequence=51)

    window.reset(command.resume_from_sequence)

    assert not window.accepts(51)
    assert not window.accepts(99)
    assert window.accepts(100)
    window.commit(100)
    assert not window.accepts(100)
    assert window.accepts(101)


def test_sleep_wake_reset_discards_unacknowledged_pre_sleep_window() -> None:
    window = AudioSequenceWindow()
    window.start_epoch()
    for sequence in range(30):
        assert window.accepts(sequence)
        window.commit(sequence)
    pre_sleep_unacknowledged = tuple(range(30, 40))

    window.reset(200)

    assert all(not window.accepts(sequence) for sequence in pre_sleep_unacknowledged)
    assert window.accepts(200)


def test_duplicate_reset_id_is_idempotent_and_conflicting_stale_id_is_rejected() -> None:
    session_id = _session(1)
    command = ResetAudioStreamCommand(
        protocol_version=1,
        type="reset_audio_stream",
        session_id=session_id,
        reset_id="reset-stable",
        dropped_after_sequence=20,
        resume_from_sequence=30,
        reason="device_change",
    )
    ledger = AudioResetLedger()

    assert ledger.prepare(command) is None
    acknowledgement = ledger.commit(command)
    assert ledger.prepare(command) == acknowledgement

    conflict = command.model_copy(update={"resume_from_sequence": 31})
    with pytest.raises(RuntimeConfigurationError) as raised:
        ledger.prepare(conflict)
    assert raised.value.code == "audio_reset_id_conflict"


def test_checkpoint_claim_ahead_of_persisted_generation_is_rejected() -> None:
    session_id = _session(1)
    command = ResumeCheckpointCommand(
        protocol_version=1,
        type="resume_checkpoint",
        meeting_id="meeting-1",
        ledger_generation=5,
        last_audio_ack=SequenceCursor(session_id=session_id, sequence=10),
        latest_silence=None,
        last_context_final=None,
        last_suggestion=None,
    )
    persisted = cast(
        RecoveredMeeting,
        SimpleNamespace(
            meeting_id="meeting-1",
            ledger_generation=4,
            last_final_revision_cursor=None,
            completed_suggestion_cursor=None,
        ),
    )

    with pytest.raises(RuntimeConfigurationError) as raised:
        restore_checkpoint_state(command, persisted)

    assert raised.value.code == "checkpoint_generation_ahead"
