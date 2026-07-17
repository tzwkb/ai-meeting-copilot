from __future__ import annotations

import math
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from copilot_service.domain.models import AudioChannel, TranscriptEvent
from copilot_service.ipc.audio_frame import AudioFrameHeader


@runtime_checkable
class SpeechToTextProvider(Protocol):
    async def warmup(self) -> None: ...

    async def push_audio(
        self, header: AudioFrameHeader, pcm_s16le: bytes
    ) -> Sequence[TranscriptEvent]: ...

    async def flush(self, channel: AudioChannel) -> Sequence[TranscriptEvent]: ...

    async def reset(self, session_id: str, reason: str) -> None: ...

    async def aclose(self) -> None: ...


@runtime_checkable
class TokenCounter(Protocol):
    @property
    def chunk_schema_id(self) -> str: ...

    def count_document_tokens(self, text: str) -> int: ...


@dataclass(frozen=True, slots=True)
class EmbeddedQuery:
    text: str
    vector: tuple[float, ...]
    provider_id: str
    dimension: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "vector", tuple(float(value) for value in self.vector))
        if not self.provider_id:
            raise ValueError("provider ID is required")
        if self.dimension <= 0 or len(self.vector) != self.dimension:
            raise ValueError("embedded query dimension does not match its vector")
        if not all(math.isfinite(value) for value in self.vector):
            raise ValueError("embedded query vector must contain finite values")


@runtime_checkable
class EmbeddingProvider(TokenCounter, Protocol):
    @property
    def provider_id(self) -> str: ...

    @property
    def model_id(self) -> str: ...

    @property
    def revision(self) -> str: ...

    @property
    def dimension(self) -> int: ...

    @property
    def document_normalization_schema_id(self) -> str: ...

    async def embed_documents(self, texts: Sequence[str]) -> Sequence[tuple[float, ...]]: ...

    async def embed_query(self, text: str) -> EmbeddedQuery: ...

    async def aclose(self) -> None: ...


@runtime_checkable
class CancellationToken(Protocol):
    @property
    def cancelled(self) -> bool: ...


@runtime_checkable
class LLMProvider(Protocol):
    def stream_answer(
        self,
        messages: Sequence[Mapping[str, str]],
        cancellation: CancellationToken,
    ) -> AsyncIterator[str]: ...

    async def aclose(self) -> None: ...


__all__ = [
    "CancellationToken",
    "EmbeddedQuery",
    "EmbeddingProvider",
    "LLMProvider",
    "SpeechToTextProvider",
    "TokenCounter",
]
