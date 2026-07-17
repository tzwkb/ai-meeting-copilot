from __future__ import annotations

import re


_SENTENCE_END = re.compile(r".*?[。！？!?](?:[\"'”’）)\]]*)|.*?\.(?:[\"'”’）)\]]*)(?=\s|$)", re.DOTALL)


class SentenceBuffer:
    def __init__(self) -> None:
        self._buffer = ""

    @property
    def pending(self) -> str:
        return self._buffer

    def push(self, value: str) -> list[str]:
        self._buffer += value
        result: list[str] = []
        consumed = 0
        for match in _SENTENCE_END.finditer(self._buffer):
            if match.start() != consumed:
                break
            sentence = match.group(0).strip()
            consumed = match.end()
            while consumed < len(self._buffer) and self._buffer[consumed].isspace():
                consumed += 1
            if sentence:
                result.append(sentence)
        if consumed:
            self._buffer = self._buffer[consumed:]
        return result

    def clear(self) -> None:
        self._buffer = ""


__all__ = ["SentenceBuffer"]
