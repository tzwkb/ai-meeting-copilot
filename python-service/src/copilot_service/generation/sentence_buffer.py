from __future__ import annotations

import re
from dataclasses import dataclass

_CLOSING_PUNCTUATION = frozenset("\"'”’）)]")
_CHINESE_SENTENCE_END = frozenset("。！？")
_ABBREVIATIONS = ("e.g.", "i.e.")
_CITATION_TOKEN = re.compile(r"\[(?:S|M)\d+\]")
_MALFORMED_CITATION_TOKEN = re.compile(r"\[(?:S|M)\d+[^\]\r\n]*\]")
_URL_QUERY_PREFIX = re.compile(r"https?://\S*\?$")
_ABBREVIATION_PREFIX_FRAGMENT = re.compile(r"(?:^|[^A-Za-z])[ei]\.$", re.IGNORECASE)
_SINGLE_LETTER_NOT_EQUAL_PREFIX = re.compile(r"(?:^|[^A-Za-z])[A-Za-z]!$")


@dataclass(frozen=True)
class SentenceEvent:
    text: str


@dataclass(frozen=True)
class CitationTailEvent:
    text: str


BufferEvent = SentenceEvent | CitationTailEvent


class SentenceBuffer:
    def __init__(self) -> None:
        self._buffer = ""
        self._awaiting_citation_tail = False

    @property
    def pending(self) -> str:
        return self._buffer

    @property
    def awaiting_citation_tail(self) -> bool:
        return self._awaiting_citation_tail

    def push(self, value: str) -> list[str]:
        return [
            event.text
            for event in self.push_events(value)
            if isinstance(event, SentenceEvent)
        ]

    def push_events(self, value: str) -> list[BufferEvent]:
        self._buffer += value
        return self._drain_events(final=False)

    def finish(self) -> list[str]:
        return [
            event.text
            for event in self.finish_events()
            if isinstance(event, SentenceEvent)
        ]

    def finish_events(self) -> list[BufferEvent]:
        return self._drain_events(final=True)

    def push_citation_tail(
        self, value: str, *, final: bool = False
    ) -> tuple[list[CitationTailEvent], bool]:
        self._buffer += value
        if not self._awaiting_citation_tail:
            return [], bool(self._buffer.strip())
        tail, consumed, waiting = _consume_post_sentence_tail(
            self._buffer, final=final
        )
        if consumed:
            self._buffer = self._buffer[consumed:]
        events = [CitationTailEvent(tail)] if tail else []
        self._awaiting_citation_tail = waiting
        return events, not waiting and bool(self._buffer.strip())

    def _drain_events(self, *, final: bool) -> list[BufferEvent]:
        result: list[BufferEvent] = []
        while True:
            if self._awaiting_citation_tail:
                tail, consumed, waiting = _consume_post_sentence_tail(
                    self._buffer, final=final
                )
                if consumed:
                    self._buffer = self._buffer[consumed:]
                if tail:
                    result.append(CitationTailEvent(tail))
                self._awaiting_citation_tail = waiting
                if waiting:
                    break
            boundary = _first_sentence_boundary(self._buffer, final=final)
            if boundary is None:
                break
            sentence = self._buffer[:boundary].strip()
            self._buffer = self._buffer[boundary:]
            if sentence:
                result.append(SentenceEvent(sentence))
                self._awaiting_citation_tail = True
        return result

    def clear(self) -> None:
        self._buffer = ""
        self._awaiting_citation_tail = False


def _consume_post_sentence_tail(
    value: str, *, final: bool
) -> tuple[str, int, bool]:
    index = 0
    citations: list[str] = []
    while index < len(value):
        while index < len(value) and value[index].isspace():
            index += 1
        if index >= len(value):
            return " ".join(citations), index, not final
        token = _CITATION_TOKEN.match(value, index)
        if token is None:
            token = _MALFORMED_CITATION_TOKEN.match(value, index)
        if token is not None:
            citations.append(token.group(0))
            index = token.end()
            continue
        if _could_be_citation_prefix(value[index:]):
            if final:
                citations.append(value[index:])
                return " ".join(citations), len(value), False
            return " ".join(citations), index, True
        return " ".join(citations), index, False
    return " ".join(citations), index, not final


def _could_be_citation_prefix(value: str) -> bool:
    if not value.startswith("["):
        return False
    inner = value[1:]
    if not inner:
        return True
    if inner[0] not in "SM":
        return False
    suffix = inner[1:]
    return not suffix or suffix[0].isdigit()


def _first_sentence_boundary(value: str, *, final: bool) -> int | None:
    in_inline_code = False
    for index, character in enumerate(value):
        if character == "`":
            in_inline_code = not in_inline_code
            continue
        if in_inline_code:
            continue
        if character in _CHINESE_SENTENCE_END:
            return _after_closing_punctuation(value, index + 1)
        if character not in ".!?":
            continue
        boundary = _after_closing_punctuation(value, index + 1)
        if boundary == len(value):
            if final or _is_unambiguous_streaming_boundary(value, index, character):
                return boundary
            continue
        lookahead = value[boundary]
        if not lookahead.isspace():
            continue
        if character == ".":
            if not any(prefix.isalpha() for prefix in value[:index]):
                continue
            if _is_abbreviation(value, index):
                continue
        return boundary
    return None


def _is_unambiguous_streaming_boundary(
    value: str, index: int, character: str
) -> bool:
    if character == ".":
        if index == 0 or value[index - 1].isdigit() or value[index - 1].isspace():
            return False
        if _ABBREVIATION_PREFIX_FRAGMENT.search(value):
            return False
        if _is_abbreviation(value, index):
            return False
    if character == "!" and _SINGLE_LETTER_NOT_EQUAL_PREFIX.search(value):
        return False
    if character == "?" and _URL_QUERY_PREFIX.search(value):
        return False
    return True


def _after_closing_punctuation(value: str, index: int) -> int:
    while index < len(value) and value[index] in _CLOSING_PUNCTUATION:
        index += 1
    return index


def _is_abbreviation(value: str, period_index: int) -> bool:
    prefix = value[: period_index + 1].lower()
    return any(prefix.endswith(abbreviation) for abbreviation in _ABBREVIATIONS)


__all__ = ["BufferEvent", "CitationTailEvent", "SentenceBuffer", "SentenceEvent"]
