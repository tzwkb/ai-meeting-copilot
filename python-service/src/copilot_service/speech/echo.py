from __future__ import annotations

import math
from collections.abc import Sequence
from difflib import SequenceMatcher
from enum import StrEnum

from copilot_service.domain.models import AudioChannel, TranscriptEvent
from copilot_service.speech.trigger_filter import normalize_trigger_text


class EchoClassification(StrEnum):
    DUPLICATE = "echo_duplicate"
    UNCERTAIN = "echo_uncertain"
    INDEPENDENT = "independent"


def envelope_correlation(left: Sequence[float], right: Sequence[float]) -> float:
    count = min(len(left), len(right))
    if count < 3:
        return 0.0
    left_values = tuple(float(value) for value in left[-count:])
    right_values = tuple(float(value) for value in right[-count:])
    left_mean = sum(left_values) / count
    right_mean = sum(right_values) / count
    numerator = sum(
        (left_value - left_mean) * (right_value - right_mean)
        for left_value, right_value in zip(left_values, right_values, strict=True)
    )
    left_energy = sum((value - left_mean) ** 2 for value in left_values)
    right_energy = sum((value - right_mean) ** 2 for value in right_values)
    denominator = math.sqrt(left_energy * right_energy)
    if denominator <= 1e-12:
        return 1.0 if left_values == right_values and any(left_values) else 0.0
    return max(-1.0, min(1.0, numerator / denominator))


class EchoClassifier:
    def __init__(
        self,
        *,
        text_threshold: float = 0.90,
        envelope_threshold: float = 0.85,
        uncertainty_margin: float = 0.10,
    ) -> None:
        if not 0 <= text_threshold <= 1 or not 0 <= envelope_threshold <= 1:
            raise ValueError("echo thresholds must be probabilities")
        if not 0 <= uncertainty_margin <= 0.5:
            raise ValueError("echo uncertainty margin is invalid")
        self._text_threshold = text_threshold
        self._envelope_threshold = envelope_threshold
        self._uncertainty_margin = uncertainty_margin

    def classify(
        self,
        remote: TranscriptEvent,
        microphone: TranscriptEvent,
        *,
        remote_envelope: Sequence[float],
        microphone_envelope: Sequence[float],
    ) -> EchoClassification:
        if remote.channel is not AudioChannel.REMOTE or microphone.channel is not AudioChannel.ME:
            raise ValueError("echo comparison requires remote and microphone events")
        overlap = (
            remote.capture_start_monotonic_ns <= microphone.capture_end_monotonic_ns
            and microphone.capture_start_monotonic_ns <= remote.capture_end_monotonic_ns
        )
        remote_text = normalize_trigger_text(remote.text)
        microphone_text = normalize_trigger_text(microphone.text)
        similarity = (
            SequenceMatcher(None, remote_text, microphone_text, autojunk=False).ratio()
            if remote_text and microphone_text
            else 0.0
        )
        correlation = envelope_correlation(remote_envelope, microphone_envelope)
        if (
            overlap
            and similarity >= self._text_threshold
            and correlation >= self._envelope_threshold
        ):
            return EchoClassification.DUPLICATE
        if overlap and (
            similarity >= self._text_threshold - self._uncertainty_margin
            and correlation >= self._envelope_threshold - self._uncertainty_margin
        ):
            return EchoClassification.UNCERTAIN
        return EchoClassification.INDEPENDENT


__all__ = ["EchoClassification", "EchoClassifier", "envelope_correlation"]
