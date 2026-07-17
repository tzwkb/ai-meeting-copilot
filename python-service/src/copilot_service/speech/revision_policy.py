from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from copilot_service.domain.models import TranscriptEvent


@dataclass(slots=True)
class _RevisionState:
    revision: int
    finalized: bool


class RevisionPolicy:
    def __init__(self) -> None:
        self._states: dict[tuple[UUID, str], _RevisionState] = {}

    def accept(self, event: TranscriptEvent) -> bool:
        key = (event.session_id, event.utterance_id)
        current = self._states.get(key)
        if current is not None and (current.finalized or event.revision <= current.revision):
            return False
        self._states[key] = _RevisionState(
            revision=event.revision,
            finalized=event.type == "transcript_final",
        )
        return True

    def clear(self) -> None:
        self._states.clear()

    def clear_session(self, session_id: UUID) -> None:
        self._states = {
            key: state for key, state in self._states.items() if key[0] != session_id
        }


__all__ = ["RevisionPolicy"]
