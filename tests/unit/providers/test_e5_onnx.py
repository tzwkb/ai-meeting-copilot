import hashlib
from dataclasses import replace
from typing import Any

import numpy as np
import pytest

from copilot_service.providers.e5_onnx import (
    E5_MODEL_ID,
    E5OnnxProvider,
    e5_chunk_schema_spec,
    mean_pool,
    normalize_rows,
    prefixed,
)


MODEL_REVISION = "1" * 40
TOKENIZER_REVISION = "2" * 40
TOKENIZER_CONFIG = "fake-tokenizer-config"
TOKENIZER_HASH = hashlib.sha256(TOKENIZER_CONFIG.encode()).hexdigest()


class Encoding:
    def __init__(self, ids: list[int]) -> None:
        self.ids = ids
        self.attention_mask = [1] * len(ids)
        self.type_ids = [0] * len(ids)


class FakeTokenizer:
    revision = TOKENIZER_REVISION

    def __init__(self) -> None:
        self.seen: list[str] = []

    def to_str(self) -> str:
        return TOKENIZER_CONFIG

    def encode(self, text: str, add_special_tokens: bool = True) -> Encoding:
        self.seen.append(text)
        count = len(text.split()) + (2 if add_special_tokens else 0)
        return Encoding(list(range(1, count + 1)))

    def encode_batch(
        self, texts: list[str], add_special_tokens: bool = True
    ) -> list[Encoding]:
        return [self.encode(text, add_special_tokens) for text in texts]


class SessionValue:
    def __init__(self, name: str, shape: list[Any]) -> None:
        self.name = name
        self.shape = shape


class FakeSession:
    def __init__(self, dimension: int = 384) -> None:
        self.dimension = dimension
        self.last_inputs: dict[str, np.ndarray[Any, Any]] | None = None

    def get_inputs(self) -> list[SessionValue]:
        return [
            SessionValue("input_ids", [None, None]),
            SessionValue("attention_mask", [None, None]),
            SessionValue("token_type_ids", [None, None]),
        ]

    def get_outputs(self) -> list[SessionValue]:
        return [SessionValue("last_hidden_state", [None, None, self.dimension])]

    def run(
        self, _outputs: None, inputs: dict[str, np.ndarray[Any, Any]]
    ) -> list[np.ndarray[Any, Any]]:
        self.last_inputs = inputs
        batch, sequence = inputs["input_ids"].shape
        hidden = np.ones((batch, sequence, self.dimension), dtype=np.float32)
        hidden *= np.arange(1, sequence + 1, dtype=np.float32)[None, :, None]
        return [hidden]


def expected_schema_id() -> str:
    return e5_chunk_schema_spec(
        revision=MODEL_REVISION,
        tokenizer_revision=TOKENIZER_REVISION,
        tokenizer_config_sha256=TOKENIZER_HASH,
    ).chunk_schema_id


def provider(
    tokenizer: FakeTokenizer | None = None, session: FakeSession | None = None
) -> E5OnnxProvider:
    return E5OnnxProvider(
        tokenizer or FakeTokenizer(),
        session or FakeSession(),
        revision=MODEL_REVISION,
        tokenizer_revision=TOKENIZER_REVISION,
        tokenizer_config_sha256=TOKENIZER_HASH,
        expected_chunk_schema_id=expected_schema_id(),
    )


def test_masked_mean_pool_ignores_padding() -> None:
    hidden = np.array([[[1.0, 0.0], [3.0, 2.0], [99.0, 99.0]]], dtype=np.float32)
    mask = np.array([[1, 1, 0]], dtype=np.int64)
    np.testing.assert_allclose(mean_pool(hidden, mask), [[2.0, 1.0]])


def test_normalization_and_prefixes() -> None:
    rows = normalize_rows(np.array([[3.0, 4.0]], dtype=np.float32))
    np.testing.assert_allclose(rows, [[0.6, 0.8]])
    assert prefixed(["alpha"], query=True) == ["query: alpha"]
    assert prefixed(["alpha"], query=False) == ["passage: alpha"]
    with pytest.raises(ValueError, match="zero|finite"):
        normalize_rows(np.array([[0.0, 0.0]], dtype=np.float32))


async def test_provider_prefixes_truncates_normalizes_and_returns_immutable_query() -> None:
    tokenizer = FakeTokenizer()
    session = FakeSession()
    adapter = provider(tokenizer, session)
    documents = await adapter.embed_documents(["alpha beta"])
    await adapter.embed_documents(["word " * 700])
    assert session.last_inputs is not None
    assert session.last_inputs["input_ids"].shape[1] == 512
    query = await adapter.embed_query("alpha")
    assert tokenizer.seen[0] == "passage: alpha beta"
    assert tokenizer.seen[2] == "query: alpha"
    assert session.last_inputs is not None
    assert session.last_inputs["input_ids"].shape[1] <= 512
    assert len(documents[0]) == adapter.dimension == query.dimension == 384
    assert adapter.model_id == E5_MODEL_ID
    assert query.provider_id == f"{E5_MODEL_ID}@{MODEL_REVISION}"
    assert np.isclose(np.linalg.norm(query.vector), 1.0, atol=1e-5)
    with pytest.raises((AttributeError, TypeError)):
        query.vector[0] = 0.0  # type: ignore[index]


def test_token_count_includes_document_prefix_without_inference_truncation() -> None:
    tokenizer = FakeTokenizer()
    adapter = provider(tokenizer)
    assert adapter.count_document_tokens("alpha beta") == 5
    assert tokenizer.seen[-1] == "passage: alpha beta"


def test_provider_rejects_dimension_revision_hash_and_profile_mismatches() -> None:
    with pytest.raises(ValueError, match="dimension"):
        provider(session=FakeSession(dimension=383))
    arguments = {
        "revision": MODEL_REVISION,
        "tokenizer_revision": TOKENIZER_REVISION,
        "tokenizer_config_sha256": TOKENIZER_HASH,
        "expected_chunk_schema_id": expected_schema_id(),
    }
    with pytest.raises(ValueError, match="immutable"):
        E5OnnxProvider(FakeTokenizer(), FakeSession(), **{**arguments, "revision": "main"})
    with pytest.raises(ValueError, match="tokenizer config"):
        E5OnnxProvider(
            FakeTokenizer(),
            FakeSession(),
            **{**arguments, "tokenizer_config_sha256": "f" * 64},
        )
    with pytest.raises(ValueError, match="runtime profile"):
        E5OnnxProvider(
            FakeTokenizer(),
            FakeSession(),
            **{**arguments, "expected_chunk_schema_id": "f" * 64},
        )


def test_every_chunk_identity_field_invalidates_an_old_profile() -> None:
    base = e5_chunk_schema_spec(
        revision=MODEL_REVISION,
        tokenizer_revision=TOKENIZER_REVISION,
        tokenizer_config_sha256=TOKENIZER_HASH,
    )
    for field in base.__dataclass_fields__:
        value = getattr(base, field)
        replacement: object
        if isinstance(value, int):
            replacement = value + 1
        elif field.endswith("sha256"):
            replacement = "f" * 64
        elif field.endswith("revision"):
            replacement = "3" * 40
        else:
            replacement = f"{value}-changed"
        if field == "unicode_normalization":
            replacement = "NFKC"
        changed = replace(base, **{field: replacement})
        assert changed.chunk_schema_id != base.chunk_schema_id
