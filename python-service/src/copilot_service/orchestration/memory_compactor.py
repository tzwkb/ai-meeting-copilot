from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from typing import Protocol

from copilot_service.domain.cancellation import CancellationToken
from copilot_service.domain.meeting_memory import (
    MeetingMemorySnapshotV1,
    MemoryAnchorV1,
    MemoryItemKind,
    MemoryItemV1,
)
from copilot_service.domain.models import TranscriptEvent


_RULES: tuple[tuple[MemoryItemKind, re.Pattern[str]], ...] = (
    (
        MemoryItemKind.DECISION,
        re.compile(r"\b(decid(?:e|ed)|agreed?|approved?)\b|决定|确认|同意", re.IGNORECASE),
    ),
    (
        MemoryItemKind.ACTION,
        re.compile(r"\b(action|owner|follow[- ]?up|will|todo)\b|待办|负责|跟进|行动项", re.IGNORECASE),
    ),
    (
        MemoryItemKind.OPEN_QUESTION,
        re.compile(r"[?？]|\b(open question|unknown|need to confirm)\b|待确认|未知", re.IGNORECASE),
    ),
    (
        MemoryItemKind.ENTITY,
        re.compile(r"\b[A-Z][A-Z0-9_-]{2,}\b|[\u3400-\u9fff]{2,}(?:项目|版本|客户)"),
    ),
)


class MemoryCompactor(Protocol):
    async def compact(
        self,
        previous: MeetingMemorySnapshotV1 | None,
        new_finals: Sequence[TranscriptEvent],
        cancellation: CancellationToken,
    ) -> MeetingMemorySnapshotV1: ...


class ExtractiveMemoryCompactor:
    async def compact(
        self,
        previous: MeetingMemorySnapshotV1 | None,
        new_finals: Sequence[TranscriptEvent],
        cancellation: CancellationToken,
    ) -> MeetingMemorySnapshotV1:
        generation = (previous.ledger_generation if previous is not None else 0) + len(
            new_finals
        )
        items = list(previous.items if previous is not None else ())
        existing = {
            (
                item.kind,
                anchor.session_id,
                anchor.utterance_id,
                anchor.start_char,
                anchor.end_char,
                anchor.span_sha256,
            )
            for item in items
            for anchor in item.anchors
        }
        for event in new_finals:
            cancellation.raise_if_cancelled()
            if event.type != "transcript_final":
                continue
            kind = next((kind for kind, rule in _RULES if rule.search(event.text)), None)
            if kind is None:
                continue
            anchor = MemoryAnchorV1(
                session_id=event.session_id,
                utterance_id=event.utterance_id,
                start_char=0,
                end_char=len(event.text),
                span_sha256=hashlib.sha256(event.text.encode("utf-8")).hexdigest(),
            )
            identity = (
                kind,
                anchor.session_id,
                anchor.utterance_id,
                anchor.start_char,
                anchor.end_char,
                anchor.span_sha256,
            )
            if identity not in existing:
                items.append(MemoryItemV1(kind=kind, anchors=(anchor,)))
                existing.add(identity)
        return MeetingMemorySnapshotV1(
            ledger_generation=generation,
            items=tuple(items[-128:]),
        )


__all__ = ["ExtractiveMemoryCompactor", "MemoryCompactor"]
