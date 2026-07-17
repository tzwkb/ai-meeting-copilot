from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

from copilot_service.knowledge.ids import ChunkSchemaSpec
from copilot_service.providers._embedding_runtime import (
    count_tokens,
    immutable_rows,
    numpy_module,
    require_immutable_revision,
    run_hidden_state,
    tokenize_batch,
    validate_session_dimension,
    validate_tokenizer,
)
from copilot_service.providers.e5_onnx import normalize_rows
from copilot_service.providers.protocols import EmbeddedQuery


BGE_M3_MODEL_ID = "BAAI/bge-m3"
BGE_M3_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
BGE_M3_DIMENSION = 1024
MAX_INPUT_TOKENS = 512


def masked_cls_pool(hidden: Any, attention_mask: Any) -> Any:
    np = numpy_module()
    hidden_array = np.asarray(hidden, dtype=np.float32)
    mask = np.asarray(attention_mask)
    if hidden_array.ndim != 3 or mask.ndim != 2 or hidden_array.shape[:2] != mask.shape:
        raise ValueError("hidden state and attention mask shapes do not match")
    if np.any(mask.sum(axis=1) <= 0):
        raise ValueError("attention mask cannot be empty")
    first_attended = np.argmax(mask > 0, axis=1)
    return hidden_array[np.arange(hidden_array.shape[0]), first_attended]


def bge_m3_chunk_schema_spec(
    *, revision: str, tokenizer_revision: str, tokenizer_config_sha256: str
) -> ChunkSchemaSpec:
    return ChunkSchemaSpec(
        schema_version=1,
        provider_model_id=BGE_M3_MODEL_ID,
        provider_revision=revision,
        tokenizer_revision=tokenizer_revision,
        tokenizer_config_sha256=tokenizer_config_sha256,
        document_normalization_schema_id="normalized-document-v1",
        document_prefix="",
        unicode_normalization="NFC",
        chunk_algorithm="markdown-block-greedy-v1",
        target_min_tokens=250,
        target_max_tokens=380,
        overlap_tokens=60,
        hard_cap_tokens=480,
        heading_format_version="canonical-json-array-v1",
        table_rule_version="whole-row-v1",
        code_fence_rule_version="logical-block-v1",
    )


class BgeM3OnnxProvider:
    model_id = "bge-m3"
    dimension = BGE_M3_DIMENSION

    def __init__(
        self,
        tokenizer: Any,
        session: Any,
        *,
        revision: str,
        tokenizer_revision: str,
        tokenizer_config_sha256: str,
        expected_chunk_schema_id: str,
    ) -> None:
        require_immutable_revision(revision, "model")
        if revision != BGE_M3_REVISION:
            raise ValueError("BGE-M3 revision is not the pinned candidate revision")
        validate_tokenizer(
            tokenizer,
            revision=tokenizer_revision,
            config_sha256=tokenizer_config_sha256,
        )
        validate_session_dimension(session, self.dimension)
        schema = bge_m3_chunk_schema_spec(
            revision=revision,
            tokenizer_revision=tokenizer_revision,
            tokenizer_config_sha256=tokenizer_config_sha256,
        )
        if schema.chunk_schema_id != expected_chunk_schema_id:
            raise ValueError("computed chunk schema ID does not match finalized runtime profile")
        self._tokenizer = tokenizer
        self._session: Any | None = session
        self._revision = revision
        self._schema = schema

    @property
    def provider_id(self) -> str:
        return f"{self.model_id}@{self.revision}"

    @property
    def revision(self) -> str:
        return self._revision

    @property
    def chunk_schema_spec(self) -> ChunkSchemaSpec:
        return self._schema

    @property
    def document_normalization_schema_id(self) -> str:
        return self._schema.document_normalization_schema_id

    @property
    def chunk_schema_id(self) -> str:
        return self._schema.chunk_schema_id

    def count_document_tokens(self, text: str) -> int:
        return count_tokens(self._tokenizer, self._schema.document_prefix + text)

    async def embed_documents(
        self, texts: Sequence[str]
    ) -> tuple[tuple[float, ...], ...]:
        if not texts:
            return ()
        return await asyncio.to_thread(self._embed, texts)

    async def embed_query(self, text: str) -> EmbeddedQuery:
        vector = (await asyncio.to_thread(self._embed, [text]))[0]
        return EmbeddedQuery(
            text=text,
            vector=vector,
            provider_id=self.provider_id,
            dimension=self.dimension,
        )

    def _embed(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]:
        if self._session is None:
            raise RuntimeError("embedding provider is closed")
        batch = tokenize_batch(self._tokenizer, texts, MAX_INPUT_TOKENS)
        hidden = run_hidden_state(self._session, batch)
        pooled = masked_cls_pool(hidden, batch["attention_mask"])
        return immutable_rows(normalize_rows(pooled), self.dimension)

    async def aclose(self) -> None:
        self._session = None


__all__ = [
    "BGE_M3_REVISION",
    "BgeM3OnnxProvider",
    "bge_m3_chunk_schema_spec",
    "masked_cls_pool",
]
