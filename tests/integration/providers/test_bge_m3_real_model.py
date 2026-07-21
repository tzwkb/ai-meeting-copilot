import json
import os
from pathlib import Path
from uuid import UUID

import numpy as np
import pytest

from copilot_service.providers.bge_m3_onnx import BgeM3OnnxProvider
from copilot_service.knowledge.chunker import chunk_document
from copilot_service.knowledge.markdown_loader import MarkdownLoader
from copilot_service.knowledge.root_identity import (
    KnowledgeRootIdentityV1,
    canonical_path_sha256,
)


ROOT = os.environ.get("COPILOT_BGE_M3_ARTIFACT_ROOT")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_models,
    pytest.mark.skipif(ROOT is None, reason="BGE-M3 model artifact is not installed"),
]


@pytest.mark.asyncio
async def test_real_bge_m3_multilingual_dense_vectors_and_counting(tmp_path: Path) -> None:
    from onnxruntime import InferenceSession
    from tokenizers import Tokenizer

    root = Path(ROOT or "")
    manifest = json.loads((root / "artifact-manifest.json").read_text(encoding="utf-8"))
    files = root / "files"
    provider = BgeM3OnnxProvider(
        Tokenizer.from_file(str(files / manifest["tokenizer_path"])),
        InferenceSession(
            str(files / manifest["onnx_path"]),
            providers=["CPUExecutionProvider"],
        ),
        revision=manifest["source_revision"],
        tokenizer_revision=manifest["tokenizer_revision"],
        tokenizer_config_sha256=manifest["tokenizer_config_sha256"],
        expected_chunk_schema_id=manifest["chunk_schema_id"],
    )
    vectors = await provider.embed_documents(
        [
            "周四交付本地化版本。",
            "The localized build ships Thursday.",
            "DE-42 周四 ships.",
        ]
    )
    matrix = np.asarray(vectors)
    assert matrix.shape == (3, 1024)
    assert np.isfinite(matrix).all()
    np.testing.assert_allclose(np.linalg.norm(matrix, axis=1), 1.0, atol=1e-5)
    text = " ".join(f"token-{index}" for index in range(800))
    assert provider.count_document_tokens(text) > 480
    source = tmp_path / "long.md"
    source.write_text(f"# Delivery\n\n{text}\n", encoding="utf-8")
    identity = KnowledgeRootIdentityV1(
        schema_version=1,
        root_uuid=UUID("11111111-1111-1111-1111-111111111111"),
        volume_uuid="integration-volume",
        identity_kind="document_identifier",
        identity_proof_sha256="a" * 64,
        canonical_path_sha256=canonical_path_sha256(tmp_path),
    )
    document = MarkdownLoader().load(source, root=tmp_path, root_identity=identity)
    chunks = chunk_document(document, provider)
    assert chunks
    assert all(provider.count_document_tokens(chunk.embedding_text) <= 480 for chunk in chunks)
    await provider.aclose()
