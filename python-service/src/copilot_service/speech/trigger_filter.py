from __future__ import annotations

import re
import unicodedata

from copilot_service.domain.models import AudioChannel, TranscriptEvent


_ONLY_PUNCTUATION = re.compile(r"[^\w\u3400-\u9fff]+", re.UNICODE)
_NOISE = frozenset({"", "ah", "er", "erm", "hmm", "uh", "um", "you", "啊", "呃", "嗯"})
_GREETINGS = frozenset(
    {
        "hello",
        "hello there",
        "hey",
        "hi",
        "good morning",
        "good afternoon",
        "good evening",
        "morning",
        "你好",
        "大家好",
        "早上好",
        "下午好",
        "晚上好",
    }
)


def normalize_trigger_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold().strip()
    normalized = _ONLY_PUNCTUATION.sub(" ", normalized)
    return " ".join(normalized.split())


class TriggerFilter:
    def __init__(
        self,
        *,
        minimum_confidence: float = 0.25,
        minimum_duration_ns: int = 100_000_000,
    ) -> None:
        if not 0 <= minimum_confidence <= 1 or minimum_duration_ns < 0:
            raise ValueError("trigger thresholds are invalid")
        self._minimum_confidence = minimum_confidence
        self._minimum_duration_ns = minimum_duration_ns

    def should_generate(self, event: TranscriptEvent, *, no_trigger: bool = False) -> bool:
        if (
            no_trigger
            or event.type != "transcript_final"
            or event.channel is not AudioChannel.REMOTE
            or event.confidence < self._minimum_confidence
            or event.capture_end_monotonic_ns - event.capture_start_monotonic_ns
            < self._minimum_duration_ns
        ):
            return False
        normalized = normalize_trigger_text(event.text)
        return normalized not in _NOISE and normalized not in _GREETINGS


__all__ = ["TriggerFilter", "normalize_trigger_text"]
