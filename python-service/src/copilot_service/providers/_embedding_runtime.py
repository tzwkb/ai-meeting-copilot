from __future__ import annotations

import hashlib
import importlib
import json
import math
import re
from collections.abc import Sequence
from typing import Any


_IMMUTABLE_REVISION = re.compile(r"[0-9a-f]{40,64}")
_SHA256 = re.compile(r"[0-9a-f]{64}")


def numpy_module() -> Any:
    try:
        return importlib.import_module("numpy")
    except ImportError as error:
        raise RuntimeError("NumPy is required for local embedding inference") from error


def require_immutable_revision(value: str, label: str) -> None:
    if _IMMUTABLE_REVISION.fullmatch(value) is None:
        raise ValueError(f"{label} revision must be a full immutable revision")


def tokenizer_fingerprint(tokenizer: Any) -> str:
    serializer = getattr(tokenizer, "to_str", None)
    if not callable(serializer):
        raise ValueError("injected tokenizer must expose deterministic to_str()")
    serialized = serializer()
    if not isinstance(serialized, str):
        raise ValueError("tokenizer serialization must be UTF-8 text")
    try:
        parsed = json.loads(serialized)
    except json.JSONDecodeError:
        canonical = serialized
    else:
        canonical = json.dumps(
            parsed, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def validate_tokenizer(
    tokenizer: Any, *, revision: str, config_sha256: str
) -> None:
    require_immutable_revision(revision, "tokenizer")
    if _SHA256.fullmatch(config_sha256) is None:
        raise ValueError("tokenizer config hash must be SHA-256")
    injected_revision = getattr(tokenizer, "revision", None)
    if injected_revision is not None and injected_revision != revision:
        raise ValueError("injected tokenizer revision does not match artifact manifest")
    if tokenizer_fingerprint(tokenizer) != config_sha256:
        raise ValueError("tokenizer config hash does not match injected tokenizer")


def validate_session_dimension(session: Any, expected: int) -> None:
    getter = getattr(session, "get_outputs", None)
    if not callable(getter):
        raise ValueError("injected ONNX session must expose output metadata")
    outputs = getter()
    if not isinstance(outputs, Sequence) or not outputs:
        raise ValueError("injected ONNX session has no outputs")
    shape = getattr(outputs[0], "shape", None)
    if isinstance(shape, Sequence) and shape:
        actual = shape[-1]
        if isinstance(actual, int) and actual != expected:
            raise ValueError(
                f"ONNX output dimension {actual} does not match expected dimension {expected}"
            )


def _encoding_ids(encoding: Any) -> tuple[list[int], list[int], list[int]]:
    ids = list(getattr(encoding, "ids", ()))
    if not ids or not all(isinstance(value, int) for value in ids):
        raise ValueError("tokenizer returned invalid token IDs")
    attention = list(getattr(encoding, "attention_mask", [1] * len(ids)))
    type_ids = list(getattr(encoding, "type_ids", [0] * len(ids)))
    if len(attention) != len(ids) or len(type_ids) != len(ids):
        raise ValueError("tokenizer returned inconsistent masks")
    return ids, attention, type_ids


def count_tokens(tokenizer: Any, text: str) -> int:
    encoder = getattr(tokenizer, "encode", None)
    if not callable(encoder):
        raise ValueError("injected tokenizer must expose encode()")
    encoding = encoder(text, add_special_tokens=True)
    ids, _, _ = _encoding_ids(encoding)
    return len(ids)


def tokenize_batch(tokenizer: Any, texts: Sequence[str], max_tokens: int) -> dict[str, Any]:
    if not texts:
        raise ValueError("embedding batch cannot be empty")
    encoder = getattr(tokenizer, "encode_batch", None)
    if not callable(encoder):
        raise ValueError("injected tokenizer must expose encode_batch()")
    encodings = encoder(list(texts), add_special_tokens=True)
    if not isinstance(encodings, Sequence) or len(encodings) != len(texts):
        raise ValueError("tokenizer returned an invalid batch")
    rows = [_encoding_ids(item) for item in encodings]
    width = min(max(len(ids) for ids, _, _ in rows), max_tokens)
    np = numpy_module()
    input_ids = np.zeros((len(rows), width), dtype=np.int64)
    attention_mask = np.zeros((len(rows), width), dtype=np.int64)
    token_type_ids = np.zeros((len(rows), width), dtype=np.int64)
    for index, (ids, attention, types) in enumerate(rows):
        length = min(len(ids), width)
        input_ids[index, :length] = ids[:length]
        attention_mask[index, :length] = attention[:length]
        token_type_ids[index, :length] = types[:length]
    return {
        "input_ids": input_ids,
        "attention_mask": attention_mask,
        "token_type_ids": token_type_ids,
    }


def session_inputs(session: Any, batch: dict[str, Any]) -> dict[str, Any]:
    getter = getattr(session, "get_inputs", None)
    if not callable(getter):
        raise ValueError("injected ONNX session must expose input metadata")
    names = {getattr(item, "name", "") for item in getter()}
    if not {"input_ids", "attention_mask"} <= names:
        raise ValueError("ONNX session is missing required transformer inputs")
    return {name: value for name, value in batch.items() if name in names}


def run_hidden_state(session: Any, batch: dict[str, Any]) -> Any:
    runner = getattr(session, "run", None)
    if not callable(runner):
        raise ValueError("injected ONNX session must expose run()")
    outputs = runner(None, session_inputs(session, batch))
    if not isinstance(outputs, Sequence) or not outputs:
        raise ValueError("ONNX session returned no hidden state")
    return outputs[0]


def immutable_rows(value: Any, expected_dimension: int) -> tuple[tuple[float, ...], ...]:
    np = numpy_module()
    rows = np.asarray(value, dtype=np.float32)
    if rows.ndim != 2 or rows.shape[1] != expected_dimension:
        raise ValueError("embedding output dimension mismatch")
    if not np.isfinite(rows).all():
        raise ValueError("embedding output must contain only finite values")
    norms = np.linalg.norm(rows, axis=1)
    if not np.allclose(norms, 1.0, atol=1e-5, rtol=0.0):
        raise ValueError("embedding output must be L2-normalized")
    result = tuple(tuple(float(item) for item in row) for row in rows)
    if any(not all(math.isfinite(item) for item in row) for row in result):
        raise ValueError("embedding output must contain only finite values")
    return result
