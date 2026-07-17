from __future__ import annotations

from collections.abc import Sequence

from copilot_service.providers.protocols import EmbeddedQuery


class FakeEmbeddingProvider:
    provider_id = "fake-embedding"
    model_id = "fake-model"
    revision = "fake-revision"
    dimension = 3
    chunk_schema_id = "fake-chunk-schema"

    def count_document_tokens(self, text: str) -> int:
        return max(1, len(text.split()))

    async def embed_documents(
        self, texts: Sequence[str]
    ) -> Sequence[tuple[float, ...]]:
        return tuple(self._vector(text) for text in texts)

    async def embed_query(self, text: str) -> EmbeddedQuery:
        return EmbeddedQuery(text, self._vector(text), self.provider_id, self.dimension)

    async def aclose(self) -> None:
        pass

    @staticmethod
    def _vector(text: str) -> tuple[float, ...]:
        folded = text.casefold()
        return (
            1.0 if "orion" in folded or "deadline" in folded else 0.0,
            1.0 if "german" in folded or "德语" in folded else 0.0,
            1.0 if "owner" in folded or "负责人" in folded else 0.0,
        )
