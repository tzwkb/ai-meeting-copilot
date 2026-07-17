from __future__ import annotations

from collections import deque
from collections.abc import Callable
from uuid import UUID

from copilot_service.domain.models import TranscriptEvent
from copilot_service.generation.models import RecentTurn


class ConversationWindow:
    def __init__(self, *, maximum_age_ns: int = 90_000_000_000, token_budget: int = 1500) -> None:
        if maximum_age_ns <= 0 or token_budget <= 0:
            raise ValueError("conversation window bounds must be positive")
        self._maximum_age_ns = maximum_age_ns
        self._token_budget = token_budget
        self._events: deque[TranscriptEvent] = deque()

    def append(self, event: TranscriptEvent) -> None:
        if event.type != "transcript_final":
            raise ValueError("conversation window accepts final transcripts only")
        self._events.append(event)
        cutoff = event.capture_end_monotonic_ns - self._maximum_age_ns
        while self._events and self._events[0].capture_end_monotonic_ns < cutoff:
            self._events.popleft()

    def turns(self, token_counter: Callable[[str], int]) -> tuple[RecentTurn, ...]:
        selected: list[RecentTurn] = []
        consumed = 0
        for event in reversed(self._events):
            cost = int(token_counter(event.text))
            if cost < 0:
                raise ValueError("conversation token count must be non-negative")
            if consumed + cost > self._token_budget:
                break
            consumed += cost
            selected.append(
                RecentTurn(
                    session_id=event.session_id,
                    utterance_id=event.utterance_id,
                    capture_end_monotonic_ns=event.capture_end_monotonic_ns,
                    channel=event.channel,
                    text=event.text,
                )
            )
        return tuple(reversed(selected))

    @property
    def identities(self) -> frozenset[tuple[UUID, str]]:
        return frozenset((event.session_id, event.utterance_id) for event in self._events)

    def clear(self) -> None:
        self._events.clear()


__all__ = ["ConversationWindow"]
