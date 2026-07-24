from __future__ import annotations

import re
import unicodedata

from copilot_service.domain.models import AudioChannel, TranscriptEvent


_ONLY_PUNCTUATION = re.compile(r"[^\w\u3400-\u9fff]+", re.UNICODE)
_LEXICAL_TOKEN = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]|[^\W_]+", re.UNICODE)
_STRETCHED_FILLER = re.compile(
    r"(?:a+h+|a+w+|e+h+|e+r+|h+m+|m+h+m+|m+|o+h+|sh+|u+h+|u+m+)"
)
_FILLER_TOKENS = frozenset(
    {
        "ah",
        "aw",
        "aww",
        "eh",
        "er",
        "erm",
        "hm",
        "hmm",
        "huh",
        "like",
        "mhm",
        "mm",
        "mmhmm",
        "mmm",
        "oh",
        "ooh",
        "right",
        "sh",
        "shh",
        "uh",
        "uhhuh",
        "uhm",
        "um",
        "well",
        "yeah",
        "yep",
        "you",
        "yup",
        "啊",
        "吧",
        "的",
        "呃",
        "额",
        "诶",
        "欸",
        "哈",
        "呵",
        "嘿",
        "哼",
        "咳",
        "了",
        "嘛",
        "吗",
        "呢",
        "哦",
        "噢",
        "唉",
        "哎",
        "唔",
        "嘘",
        "呀",
        "哇",
        "嗯",
        "着",
        "过",
    }
)
_FILLER_PHRASES = (
    "basically",
    "good afternoon",
    "good evening",
    "good morning",
    "hello",
    "hello there",
    "hi",
    "how to say",
    "i mean",
    "i think",
    "kind of",
    "let me see",
    "sort of",
    "you know",
    "一般来说",
    "你知道",
    "其实",
    "基本上",
    "就是说",
    "就是",
    "我觉得",
    "所以",
    "然后",
    "那个",
    "这个",
    "怎么讲",
    "怎么说",
    "这么说",
)
_ACKNOWLEDGMENTS = (
    "got it",
    "i see",
    "ok",
    "okay",
    "thank you",
    "thanks",
    "thanks a lot",
    "yes",
    "可以",
    "感谢",
    "谢谢",
    "谢谢你",
    "好的",
    "好",
    "对",
    "懂了",
    "收到了",
    "收到",
    "明白了",
    "明白",
    "是",
    "没错",
    "知道了",
    "行",
)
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
_MEANINGFUL_SHORT_QUESTIONS = frozenset({"可以吗", "好吗", "对吗", "是吗", "行吗"})


def normalize_trigger_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold().strip()
    normalized = _ONLY_PUNCTUATION.sub(" ", normalized)
    return " ".join(normalized.split())


def _tokens(value: str) -> tuple[str, ...]:
    return tuple(match.group(0) for match in _LEXICAL_TOKEN.finditer(value))


_FILLER_SEQUENCES = tuple(
    sorted(
        {
            _tokens(normalize_trigger_text(phrase))
            for phrase in (*_FILLER_PHRASES, *_ACKNOWLEDGMENTS, *_GREETINGS)
        },
        key=len,
        reverse=True,
    )
)
_ACKNOWLEDGMENT_SEQUENCES = frozenset(
    _tokens(normalize_trigger_text(phrase)) for phrase in _ACKNOWLEDGMENTS
)


def _filler_count(tokens: tuple[str, ...]) -> int:
    count = 0
    index = 0
    while index < len(tokens):
        matched = next(
            (
                len(sequence)
                for sequence in _FILLER_SEQUENCES
                if tokens[index : index + len(sequence)] == sequence
            ),
            0,
        )
        if matched:
            count += matched
            index += matched
            continue
        token = tokens[index]
        if token in _FILLER_TOKENS or _STRETCHED_FILLER.fullmatch(token):
            count += 1
            index += 1
            continue
        index += 1
    return count


class TriggerFilter:
    def __init__(
        self,
        *,
        minimum_confidence: float = 0.25,
        minimum_duration_ns: int = 100_000_000,
        filler_ratio_threshold: float = 0.8,
    ) -> None:
        if (
            not 0 <= minimum_confidence <= 1
            or minimum_duration_ns < 0
            or not 0 < filler_ratio_threshold <= 1
        ):
            raise ValueError("trigger thresholds are invalid")
        self._minimum_confidence = minimum_confidence
        self._minimum_duration_ns = minimum_duration_ns
        self._filler_ratio_threshold = filler_ratio_threshold

    def is_meaningful(self, event: TranscriptEvent) -> bool:
        if (
            event.confidence < self._minimum_confidence
            or event.capture_end_monotonic_ns - event.capture_start_monotonic_ns
            < self._minimum_duration_ns
        ):
            return False
        normalized = normalize_trigger_text(event.text)
        if normalized in _MEANINGFUL_SHORT_QUESTIONS:
            return True
        tokens = _tokens(normalized)
        if not tokens or normalized in _GREETINGS or tokens in _ACKNOWLEDGMENT_SEQUENCES:
            return False
        filler_count = _filler_count(tokens)
        return (
            filler_count < len(tokens)
            and filler_count / len(tokens) < self._filler_ratio_threshold
        )

    def should_interrupt(self, event: TranscriptEvent, *, no_trigger: bool = False) -> bool:
        return (
            not no_trigger
            and event.channel is AudioChannel.REMOTE
            and self.is_meaningful(event)
        )

    def should_generate(self, event: TranscriptEvent, *, no_trigger: bool = False) -> bool:
        return event.type == "transcript_final" and self.should_interrupt(
            event,
            no_trigger=no_trigger,
        )


__all__ = ["TriggerFilter", "normalize_trigger_text"]
