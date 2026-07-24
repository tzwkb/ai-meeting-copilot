from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from enum import StrEnum

from copilot_service.domain.models import AudioChannel, TranscriptEvent
from copilot_service.speech.trigger_filter import normalize_trigger_text


class EchoClassification(StrEnum):
    DUPLICATE = "echo_duplicate"
    UNCERTAIN = "echo_uncertain"
    INDEPENDENT = "independent"


@dataclass(frozen=True, slots=True)
class EnvelopeMatch:
    correlation: float
    pair_count: int
    coverage: float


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


def timed_envelope_correlation(
    left: Sequence[tuple[int, float]],
    right: Sequence[tuple[int, float]],
    *,
    frame_ns: int = 20_000_000,
    maximum_lag_ns: int = 300_000_000,
    match_tolerance_ns: int = 12_000_000,
    minimum_pairs: int = 8,
) -> EnvelopeMatch:
    if (
        frame_ns <= 0
        or maximum_lag_ns < 0
        or match_tolerance_ns < 0
        or minimum_pairs < 3
    ):
        raise ValueError("timed envelope thresholds are invalid")
    if len(left) < minimum_pairs or len(right) < minimum_pairs:
        return EnvelopeMatch(0.0, 0, 0.0)
    left_values = tuple(sorted((int(stamp), float(rms)) for stamp, rms in left))
    right_values = tuple(sorted((int(stamp), float(rms)) for stamp, rms in right))
    maximum_lag_frames = maximum_lag_ns // frame_ns
    best = EnvelopeMatch(0.0, 0, 0.0)
    for lag_frames in range(-maximum_lag_frames, maximum_lag_frames + 1):
        lag_ns = lag_frames * frame_ns
        aligned_left: list[float] = []
        aligned_right: list[float] = []
        right_index = 0
        for left_stamp, left_rms in left_values:
            target = left_stamp + lag_ns
            while (
                right_index + 1 < len(right_values)
                and abs(right_values[right_index + 1][0] - target)
                <= abs(right_values[right_index][0] - target)
            ):
                right_index += 1
            right_stamp, right_rms = right_values[right_index]
            if abs(right_stamp - target) <= match_tolerance_ns:
                aligned_left.append(left_rms)
                aligned_right.append(right_rms)
        pair_count = len(aligned_left)
        if pair_count < minimum_pairs:
            continue
        correlation = envelope_correlation(aligned_left, aligned_right)
        coverage = pair_count / min(len(left_values), len(right_values))
        candidate = EnvelopeMatch(correlation, pair_count, coverage)
        if (
            candidate.correlation,
            candidate.coverage,
            candidate.pair_count,
        ) > (
            best.correlation,
            best.coverage,
            best.pair_count,
        ):
            best = candidate
    return best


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

    def classify_live(
        self,
        *,
        remote_envelope: Sequence[tuple[int, float]],
        microphone_envelope: Sequence[tuple[int, float]],
        minimum_rms: float = 0.002,
        duplicate_threshold: float = 0.96,
        uncertain_threshold: float = 0.88,
    ) -> EchoClassification:
        if (
            minimum_rms < 0
            or not 0 <= uncertain_threshold <= duplicate_threshold <= 1
        ):
            raise ValueError("live echo thresholds are invalid")
        if (
            not remote_envelope
            or not microphone_envelope
            or max(value for _, value in remote_envelope) < minimum_rms
            or max(value for _, value in microphone_envelope) < minimum_rms
        ):
            return EchoClassification.INDEPENDENT
        match = timed_envelope_correlation(remote_envelope, microphone_envelope)
        if match.coverage >= 0.65 and match.correlation >= duplicate_threshold:
            return EchoClassification.DUPLICATE
        if match.coverage >= 0.55 and match.correlation >= uncertain_threshold:
            return EchoClassification.UNCERTAIN
        return EchoClassification.INDEPENDENT


__all__ = [
    "EchoClassification",
    "EchoClassifier",
    "EnvelopeMatch",
    "envelope_correlation",
    "timed_envelope_correlation",
]
