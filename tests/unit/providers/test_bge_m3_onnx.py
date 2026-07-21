import hashlib

import numpy as np
import pytest

from copilot_service.providers.bge_m3_onnx import (
    BGE_M3_REVISION,
    BgeM3OnnxProvider,
    bge_m3_chunk_schema_spec,
    masked_cls_pool,
)
from tests.unit.providers.test_e5_onnx import (
    FakeSession,
    FakeTokenizer,
    TOKENIZER_CONFIG,
    TOKENIZER_REVISION,
)


TOKENIZER_HASH = hashlib.sha256(TOKENIZER_CONFIG.encode()).hexdigest()


def provider(session: FakeSession | None = None) -> BgeM3OnnxProvider:
    schema = bge_m3_chunk_schema_spec(
        revision=BGE_M3_REVISION,
        tokenizer_revision=TOKENIZER_REVISION,
        tokenizer_config_sha256=TOKENIZER_HASH,
    )
    return BgeM3OnnxProvider(
        FakeTokenizer(),
        session or FakeSession(dimension=1024),
        revision=BGE_M3_REVISION,
        tokenizer_revision=TOKENIZER_REVISION,
        tokenizer_config_sha256=TOKENIZER_HASH,
        expected_chunk_schema_id=schema.chunk_schema_id,
    )


def test_masked_cls_pool_uses_first_attended_token() -> None:
    hidden = np.array(
        [[[9.0, 9.0], [1.0, 2.0], [3.0, 4.0]]], dtype=np.float32
    )
    mask = np.array([[0, 1, 1]], dtype=np.int64)
    np.testing.assert_allclose(masked_cls_pool(hidden, mask), [[1.0, 2.0]])


async def test_bge_dense_dimension_normalization_and_truncation() -> None:
    session = FakeSession(dimension=1024)
    adapter = provider(session)
    documents = await adapter.embed_documents(["word " * 700])
    assert session.last_inputs is not None
    assert session.last_inputs["input_ids"].shape[1] == 512
    query = await adapter.embed_query("中英 mixed")
    assert len(documents[0]) == len(query.vector) == adapter.dimension == 1024
    assert np.isfinite(np.asarray(query.vector)).all()
    assert np.isclose(np.linalg.norm(query.vector), 1.0, atol=1e-5)


def test_bge_rejects_mutable_revision_and_wrong_dimension() -> None:
    schema = bge_m3_chunk_schema_spec(
        revision=BGE_M3_REVISION,
        tokenizer_revision=TOKENIZER_REVISION,
        tokenizer_config_sha256=TOKENIZER_HASH,
    )
    with pytest.raises(ValueError, match="immutable"):
        BgeM3OnnxProvider(
            FakeTokenizer(),
            FakeSession(dimension=1024),
            revision="latest",
            tokenizer_revision=TOKENIZER_REVISION,
            tokenizer_config_sha256=TOKENIZER_HASH,
            expected_chunk_schema_id=schema.chunk_schema_id,
        )
    with pytest.raises(ValueError, match="dimension"):
        provider(FakeSession(dimension=384))
    with pytest.raises(ValueError, match="pinned"):
        BgeM3OnnxProvider(
            FakeTokenizer(),
            FakeSession(dimension=1024),
            revision="3" * 40,
            tokenizer_revision=TOKENIZER_REVISION,
            tokenizer_config_sha256=TOKENIZER_HASH,
            expected_chunk_schema_id=schema.chunk_schema_id,
        )
    with pytest.raises(ValueError, match="runtime profile"):
        BgeM3OnnxProvider(
            FakeTokenizer(),
            FakeSession(dimension=1024),
            revision=BGE_M3_REVISION,
            tokenizer_revision=TOKENIZER_REVISION,
            tokenizer_config_sha256=TOKENIZER_HASH,
            expected_chunk_schema_id="f" * 64,
        )


def test_bge_token_count_uses_its_exact_empty_document_prefix() -> None:
    adapter = provider()
    assert adapter.chunk_schema_spec.document_prefix == ""
    assert adapter.count_document_tokens("alpha beta") == 4
