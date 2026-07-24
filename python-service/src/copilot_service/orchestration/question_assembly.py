from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import StrEnum
from uuid import UUID, uuid4

from copilot_service.domain.meeting_memory import normalize_final_text
from copilot_service.domain.models import AudioChannel, TranscriptEvent


class AssemblyState(StrEnum):
    COLLECTING = "collecting"
    GENERATING = "generating"
    SEALED = "sealed"


class AssemblyAction(StrEnum):
    STARTED = "started"
    APPENDED = "appended"
    DUPLICATE = "duplicate"


class SealReason(StrEnum):
    CONTINUATION_TIMEOUT = "continuation_timeout"
    ME_BOUNDARY = "me_boundary"
    SESSION_CHANGED = "session_changed"
    EXPLICIT_NEW_TOPIC = "explicit_new_topic"
    MAX_SEGMENTS = "max_segments"
    MAX_SPAN = "max_span"
    MAX_TOKENS = "max_tokens"
    FORCE_GENERATE = "force_generate"
    CHECKPOINT = "checkpoint"
    RESET = "reset"
    CLOSED = "closed"


@dataclass(frozen=True, slots=True)
class QuestionAssemblyConfig:
    initial_grace_ms: int = 400
    strong_merge_gap_ms: int = 700
    continuation_window_ms: int = 1_800
    max_segments: int = 4
    max_span_ms: int = 30_000
    max_question_tokens: int = 256

    def __post_init__(self) -> None:
        if not 0 <= self.initial_grace_ms <= 800:
            raise ValueError("question assembly grace must be between zero and 800 ms")
        if not 100 <= self.strong_merge_gap_ms <= 1_000:
            raise ValueError("strong merge gap must be between 100 and 1000 ms")
        if not self.strong_merge_gap_ms <= self.continuation_window_ms <= 2_500:
            raise ValueError("continuation window must include the strong merge gap")
        if not 2 <= self.max_segments <= 8:
            raise ValueError("question assembly segment bound must be between 2 and 8")
        if not self.continuation_window_ms <= self.max_span_ms <= 30_000:
            raise ValueError("question assembly span bound is invalid")
        if not 64 <= self.max_question_tokens <= 512:
            raise ValueError("question assembly token bound must be between 64 and 512")


@dataclass(frozen=True, slots=True)
class AssembledQuestion:
    assembly_id: str
    revision: int
    session_id: UUID
    segments: tuple[TranscriptEvent, ...]
    text: str
    state: AssemblyState
    opened_service_monotonic_ns: int
    last_observed_service_monotonic_ns: int
    seal_reason: SealReason | None = None

    def __post_init__(self) -> None:
        if not self.assembly_id or self.revision <= 0 or not self.segments or not self.text:
            raise ValueError("assembled question provenance is incomplete")
        if any(
            event.type != "transcript_final"
            or event.channel is not AudioChannel.REMOTE
            or event.session_id != self.session_id
            for event in self.segments
        ):
            raise ValueError("assembled question requires remote final segments from one session")
        if self.revision != len(self.segments):
            raise ValueError("assembly revision must equal its accepted segment count")
        if self.opened_service_monotonic_ns < 0:
            raise ValueError("assembly open time must be non-negative")
        if self.last_observed_service_monotonic_ns < self.opened_service_monotonic_ns:
            raise ValueError("assembly observation time cannot precede its open time")
        if (self.state is AssemblyState.SEALED) != (self.seal_reason is not None):
            raise ValueError("only sealed questions may have a seal reason")

    @property
    def trigger(self) -> TranscriptEvent:
        return self.segments[-1]

    @property
    def segment_identities(self) -> frozenset[tuple[UUID, str, int]]:
        return frozenset(
            (segment.session_id, segment.utterance_id, segment.revision)
            for segment in self.segments
        )


@dataclass(frozen=True, slots=True)
class AssemblyUpdate:
    action: AssemblyAction
    reason_code: str
    question: AssembledQuestion
    sealed_previous: AssembledQuestion | None = None


_TOKEN = re.compile(r"[A-Za-z0-9_]+(?:[-./][A-Za-z0-9_]+)*|[\u3400-\u9fff]")
_CONTINUATION_PREFIX = re.compile(
    r"^(?:"
    r"以及|还有|然后|另外|具体来说|比如|例如|也就是说|那如果|那么|其中|包括|"
    r"为什么|怎么判断|如何判断|最后|并且|同时|或者|以及为什么|"
    r"and\b|also\b|then\b|specifically\b|for example\b|in that case\b|"
    r"what about\b|how (?:do|would|can)\b|why\b|including\b|finally\b"
    r")",
    re.IGNORECASE,
)
_EXPLICIT_NEW_TOPIC = re.compile(
    r"^(?:换个问题|换一个问题|下一个问题|另一个问题|接下来问|"
    r"next question\b|another question\b|moving on\b|new topic\b)",
    re.IGNORECASE,
)
_INCOMPLETE_SUFFIX = re.compile(
    r"(?:[,，、:：;；/\-—]|以及|还有|然后|包括|比如|例如|and|or|including)\s*$",
    re.IGNORECASE,
)


def estimate_question_tokens(value: str) -> int:
    normalized = unicodedata.normalize("NFKC", value)
    return len(_TOKEN.findall(normalized))


def normalize_question_segment(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split())


class RemoteQuestionAssembler:
    def __init__(
        self,
        config: QuestionAssemblyConfig | None = None,
        *,
        id_factory: Callable[[], str] | None = None,
        token_counter: Callable[[str], int] = estimate_question_tokens,
    ) -> None:
        self.config = config or QuestionAssemblyConfig()
        self._id_factory = id_factory or (lambda: f"assembly-{uuid4()}")
        self._token_counter = token_counter
        self._current: AssembledQuestion | None = None
        self._seen: dict[
            tuple[UUID, str, int],
            tuple[tuple[object, ...], AssembledQuestion],
        ] = {}

    @property
    def current(self) -> AssembledQuestion | None:
        return self._current

    @property
    def open_question(self) -> AssembledQuestion | None:
        current = self._current
        return current if current is not None and current.state is not AssemblyState.SEALED else None

    def observe_remote_final(
        self,
        event: TranscriptEvent,
        *,
        observed_service_monotonic_ns: int,
    ) -> AssemblyUpdate:
        self._validate_event(event)
        if observed_service_monotonic_ns < 0:
            raise ValueError("assembly observation time must be non-negative")
        identity = (event.session_id, event.utterance_id, event.revision)
        fingerprint = self._fingerprint(event)
        seen = self._seen.get(identity)
        if seen is not None:
            if seen[0] != fingerprint:
                raise ValueError("conflicting remote final replay")
            return AssemblyUpdate(
                AssemblyAction.DUPLICATE,
                "duplicate_final",
                seen[1],
            )

        current = self.open_question
        if current is None:
            update = self._start(event, observed_service_monotonic_ns, "no_open_question")
            self._remember(identity, fingerprint, update.question)
            return update

        seal_reason = self._hard_boundary(current, event)
        if seal_reason is not None:
            sealed = self._seal(seal_reason)
            update = self._start(
                event,
                observed_service_monotonic_ns,
                seal_reason.value,
                sealed_previous=sealed,
            )
            self._remember(identity, fingerprint, update.question)
            return update

        reason = self._append_reason(current, event)
        question = self._append(current, event, observed_service_monotonic_ns)
        self._current = question
        self._remember(identity, fingerprint, question)
        self._rebind_seen(question)
        return AssemblyUpdate(AssemblyAction.APPENDED, reason, question)

    def mark_generating(self, assembly_id: str, revision: int) -> AssembledQuestion | None:
        current = self.open_question
        if (
            current is None
            or current.assembly_id != assembly_id
            or current.revision != revision
        ):
            return None
        if current.state is AssemblyState.GENERATING:
            return current
        current = replace(current, state=AssemblyState.GENERATING)
        self._current = current
        self._rebind_seen(current)
        return current

    def seal(self, reason: SealReason) -> AssembledQuestion | None:
        if self.open_question is None:
            return None
        return self._seal(reason)

    def seal_if_current(
        self,
        assembly_id: str,
        revision: int,
        reason: SealReason,
    ) -> AssembledQuestion | None:
        current = self.open_question
        if (
            current is None
            or current.assembly_id != assembly_id
            or current.revision != revision
        ):
            return None
        return self._seal(reason)

    def restore_single(
        self,
        event: TranscriptEvent,
        *,
        observed_service_monotonic_ns: int,
        sealed: bool,
    ) -> AssembledQuestion:
        self._validate_event(event)
        update = self._start(event, observed_service_monotonic_ns, "restore")
        question = update.question
        self._remember(
            (event.session_id, event.utterance_id, event.revision),
            self._fingerprint(event),
            question,
        )
        if sealed:
            question = self._seal(SealReason.CHECKPOINT)
        return question

    def continuation_deadline_ns(self, question: AssembledQuestion) -> int:
        return (
            question.last_observed_service_monotonic_ns
            + self.config.continuation_window_ms * 1_000_000
        )

    def _start(
        self,
        event: TranscriptEvent,
        observed_ns: int,
        reason: str,
        *,
        sealed_previous: AssembledQuestion | None = None,
    ) -> AssemblyUpdate:
        assembly_id = self._id_factory()
        if not assembly_id:
            raise ValueError("assembly ID factory returned an empty value")
        text = normalize_question_segment(event.text)
        if not text:
            raise ValueError("assembled question segment must not be empty")
        question = AssembledQuestion(
            assembly_id=assembly_id,
            revision=1,
            session_id=event.session_id,
            segments=(event,),
            text=text,
            state=AssemblyState.COLLECTING,
            opened_service_monotonic_ns=observed_ns,
            last_observed_service_monotonic_ns=observed_ns,
        )
        self._current = question
        return AssemblyUpdate(
            AssemblyAction.STARTED,
            reason,
            question,
            sealed_previous,
        )

    def _append(
        self,
        current: AssembledQuestion,
        event: TranscriptEvent,
        observed_ns: int,
    ) -> AssembledQuestion:
        text = "\n".join(
            normalize_question_segment(item.text) for item in current.segments
        )
        next_text = normalize_question_segment(event.text)
        text = f"{text}\n{next_text}"
        return AssembledQuestion(
            assembly_id=current.assembly_id,
            revision=current.revision + 1,
            session_id=current.session_id,
            segments=(*current.segments, event),
            text=text,
            state=AssemblyState.COLLECTING,
            opened_service_monotonic_ns=current.opened_service_monotonic_ns,
            last_observed_service_monotonic_ns=observed_ns,
        )

    def _hard_boundary(
        self,
        current: AssembledQuestion,
        event: TranscriptEvent,
    ) -> SealReason | None:
        if event.session_id != current.session_id:
            return SealReason.SESSION_CHANGED
        previous = current.trigger
        gap_ms = max(
            0,
            event.capture_start_monotonic_ns - previous.capture_end_monotonic_ns,
        ) / 1_000_000
        if gap_ms > self.config.continuation_window_ms:
            return SealReason.CONTINUATION_TIMEOUT
        if (
            gap_ms > self.config.strong_merge_gap_ms
            and _EXPLICIT_NEW_TOPIC.match(normalize_question_segment(event.text))
        ):
            return SealReason.EXPLICIT_NEW_TOPIC
        if len(current.segments) >= self.config.max_segments:
            return SealReason.MAX_SEGMENTS
        span_ms = max(
            0,
            event.capture_end_monotonic_ns
            - current.segments[0].capture_start_monotonic_ns,
        ) / 1_000_000
        if span_ms > self.config.max_span_ms:
            return SealReason.MAX_SPAN
        candidate = f"{current.text}\n{normalize_question_segment(event.text)}"
        if self._token_counter(candidate) > self.config.max_question_tokens:
            return SealReason.MAX_TOKENS
        return None

    def _append_reason(
        self,
        current: AssembledQuestion,
        event: TranscriptEvent,
    ) -> str:
        previous = current.trigger
        gap_ms = max(
            0,
            event.capture_start_monotonic_ns - previous.capture_end_monotonic_ns,
        ) / 1_000_000
        if gap_ms <= self.config.strong_merge_gap_ms:
            return "strong_gap"
        if _INCOMPLETE_SUFFIX.search(normalize_question_segment(previous.text)):
            return "previous_incomplete"
        if _CONTINUATION_PREFIX.match(normalize_question_segment(event.text)):
            return "continuation_prefix"
        return "same_interviewer_batch"

    def _seal(self, reason: SealReason) -> AssembledQuestion:
        current = self.open_question
        if current is None:
            raise RuntimeError("no open question to seal")
        sealed = replace(
            current,
            state=AssemblyState.SEALED,
            seal_reason=reason,
        )
        self._current = sealed
        self._rebind_seen(sealed)
        return sealed

    def _remember(
        self,
        identity: tuple[UUID, str, int],
        fingerprint: tuple[object, ...],
        question: AssembledQuestion,
    ) -> None:
        self._seen[identity] = (fingerprint, question)

    def _rebind_seen(self, question: AssembledQuestion) -> None:
        for segment in question.segments:
            identity = (segment.session_id, segment.utterance_id, segment.revision)
            seen = self._seen.get(identity)
            if seen is not None:
                self._seen[identity] = (seen[0], question)

    @staticmethod
    def _validate_event(event: TranscriptEvent) -> None:
        if event.type != "transcript_final" or event.channel is not AudioChannel.REMOTE:
            raise ValueError("question assembler accepts only remote final transcripts")
        if not normalize_question_segment(event.text):
            raise ValueError("question assembler rejects empty transcript text")

    @staticmethod
    def _fingerprint(event: TranscriptEvent) -> tuple[object, ...]:
        return (
            event.session_id,
            event.utterance_id,
            event.revision,
            event.start_sequence,
            event.end_sequence,
            event.capture_start_monotonic_ns,
            event.capture_end_monotonic_ns,
            normalize_final_text(event.text),
        )


__all__ = [
    "AssembledQuestion",
    "AssemblyAction",
    "AssemblyState",
    "AssemblyUpdate",
    "QuestionAssemblyConfig",
    "RemoteQuestionAssembler",
    "SealReason",
    "estimate_question_tokens",
    "normalize_question_segment",
]
