from __future__ import annotations

import re
import unicodedata


MAX_STREAMING_PREFIX_CHARACTERS = 180

_BARE_REFERENCE = re.compile(r"(?<![A-Za-z0-9_])(?:S|M)\d+(?![A-Za-z0-9_])")
_ENGLISH_WORD = re.compile(r"[A-Za-z0-9]+(?:[-'][A-Za-z0-9]+)*")
_ENGLISH_TAIL = re.compile(r"[A-Za-z][A-Za-z0-9'-]*$")
_LEADING_MARKDOWN = re.compile(r"^\s*(?:#{1,6}\s|>\s|[-+*]\s|\d+[.)]\s)")
_INLINE_MARKDOWN = re.compile(r"(?:\*\*|__|~~|`)")
_UNSTABLE_NUMERIC_TAIL = re.compile(
    r"(?:\d(?:\s*[.,，:/%％+\-×xX*=_<>≤≥])?|[+\-×xX*/=_<>≤≥])\s*$"
)


def sanitize_streaming_prefix(value: str) -> str | None:
    canonical = value.rstrip().endswith("…")
    raw = value.rstrip().removesuffix("…") if canonical else value
    raw = unicodedata.normalize("NFKC", raw)
    if canonical:
        raw = raw.rstrip()
    if raw.count("`") % 2:
        return None
    raw = _LEADING_MARKDOWN.sub("", raw, count=1)
    raw = _INLINE_MARKDOWN.sub("", raw)

    reference_index = _first_reference_index(raw)
    stable_boundary = canonical or raw.endswith(tuple(" \t\r\n,，;；:："))
    if reference_index is not None:
        raw = raw[:reference_index]
        stable_boundary = True
    if "]" in raw or "】" in raw:
        return None

    cleaned = " ".join(raw.split()).strip()
    if not cleaned:
        return None
    cleaned, bounded = _bound_at_stable_boundary(cleaned)
    stable_boundary = stable_boundary or bounded
    if not cleaned or (
        not stable_boundary and _UNSTABLE_NUMERIC_TAIL.search(cleaned)
    ):
        return None

    if not stable_boundary:
        tail = _ENGLISH_TAIL.search(cleaned)
        if tail is not None:
            cleaned = cleaned[: tail.start()].rstrip()
    if not _is_substantive(cleaned):
        return None
    return f"{cleaned.rstrip('…')}…"


def _first_reference_index(value: str) -> int | None:
    indices = [index for marker in ("[", "【") if (index := value.find(marker)) >= 0]
    bare = _BARE_REFERENCE.search(value)
    if bare is not None:
        indices.append(bare.start())
    return min(indices) if indices else None


def _bound_at_stable_boundary(value: str) -> tuple[str, bool]:
    maximum_body = MAX_STREAMING_PREFIX_CHARACTERS - 1
    if len(value) <= maximum_body:
        return value, False
    bounded = value[:maximum_body].rstrip()
    if bounded and bounded[-1].isascii() and bounded[-1].isalnum():
        boundary = bounded.rfind(" ")
        if boundary > 0:
            bounded = bounded[:boundary].rstrip()
    return bounded, True


def _is_substantive(value: str) -> bool:
    cjk_count = sum("\u3400" <= character <= "\u9fff" for character in value)
    english_words = _ENGLISH_WORD.findall(value)
    alphanumeric_count = sum(character.isalnum() for character in value)
    return cjk_count >= 8 or (len(english_words) >= 4 and alphanumeric_count >= 12)


__all__ = ["MAX_STREAMING_PREFIX_CHARACTERS", "sanitize_streaming_prefix"]
