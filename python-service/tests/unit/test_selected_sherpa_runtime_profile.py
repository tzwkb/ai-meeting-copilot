from pathlib import Path
from uuid import UUID

import pytest

from copilot_service.config import (
    LLMRuntimeSettings,
    RuntimeConfiguration,
    RuntimeProfile,
)
from copilot_service.ipc.credential_pipe import CredentialVault
from copilot_service.knowledge.exclusions import ExclusionRules
from copilot_service.knowledge.indexer import PrioritizedEmbeddingQueue
from copilot_service.knowledge.root_identity import (
    KnowledgeRootIdentityV1,
    canonical_path_sha256,
)
from copilot_service.models.manifest import (
    VerifiedArtifact,
    VerifiedArtifactSet,
    VerifiedFile,
)
from copilot_service.providers.sherpa_zipformer import SherpaZipformerProvider
from copilot_service import runtime_factory


class _Embedding:
    provider_id = "e5-onnx"
    dimension = 384

    async def aclose(self) -> None:
        return None


class _Indexer:
    index_version = "selected-sherpa-test"
    embedding_queue = _Embedding()

    def meeting_started(self) -> None:
        return None

    def meeting_ended(self) -> None:
        return None

    async def scan(self) -> object:
        return object()

    async def apply_path(self, path: Path) -> object:
        del path
        return object()

    async def aclose(self) -> None:
        return None


class _Closeable:
    async def aclose(self) -> None:
        return None


class _RecordedLLM(_Closeable):
    def __init__(self, config, _credentials, recorded: list[object]) -> None:
        recorded.append(config)


@pytest.mark.asyncio
async def test_benchmark_selected_sherpa_profile_serializes_and_reaches_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    selected_configuration = {
        "provider": "sherpa-onnx",
        "model_id": "zipformer-bilingual-zh-en-2023-02-20",
        "revision": "a" * 40,
        "runtime_variant": "fp32",
        "first_usable_partial_p95_ms": 90.0,
        "endpoint_silence_ms": 275,
        "minimum_speech_ms": 200,
        "confidence_threshold": 0.7,
        "reset_policy": "discard_pending",
    }
    profile = RuntimeProfile.model_validate(
        {
            "schema_version": 1,
            "protocol_version": 1,
            "asr": selected_configuration,
            "embedding": {
                "provider": "e5-onnx",
                "model_id": "multilingual-e5-small",
                "revision": "b" * 40,
                "dense_dimension": 384,
                "tokenizer_revision": "b" * 40,
                "document_normalization_schema_id": "normalized-document-v1",
                "chunk_schema_id": "chunk-v1",
                "sparse_encoder": "none",
                "sparse_schema_version": 1,
                "evidence_threshold": 0.75,
            },
            "vector_store": {
                "provider": "qdrant-client-local",
                "index_schema_version": 1,
            },
            "baseline_ids": {
                "asr": "1" * 12,
                "retrieval": "2" * 12,
                "vector-store": "3" * 12,
            },
            "selected_artifact_sha256": {
                "asr": "1" * 64,
                "retrieval": "2" * 64,
                "vector-store": "3" * 64,
            },
            "trusted_inventory_sha256": {
                "asr": "4" * 64,
                "retrieval": "5" * 64,
                "vector-store": "6" * 64,
            },
        }
    )
    serialized = profile.model_dump_json(by_alias=True)
    restored = RuntimeProfile.model_validate_json(serialized)
    assert restored.asr.provider == "sherpa-onnx"
    assert restored.asr.model_dump() == selected_configuration

    knowledge_root = tmp_path / "knowledge"
    output_root = tmp_path / "output"
    model_root = tmp_path / "models"
    for path in (knowledge_root, output_root, model_root):
        path.mkdir()
    files = []
    for name in (
        "encoder-fp32.onnx",
        "decoder-fp32.onnx",
        "joiner-fp32.onnx",
        "tokens.txt",
    ):
        path = model_root / name
        path.touch()
        files.append(VerifiedFile(path, 0, "a" * 64, ()))
    models = VerifiedArtifactSet(
        "a" * 64,
        model_root,
        (VerifiedArtifact("sherpa-model", ("asr_model",), model_root, tuple(files)),),
    )
    runtime_root = model_root / "runtime"
    runtime_package = runtime_root / "sherpa_onnx"
    runtime_package.mkdir(parents=True)
    runtime_initializer = runtime_package / "__init__.py"
    runtime_initializer.touch()
    runtime_file = VerifiedFile(
        runtime_initializer,
        0,
        "b" * 64,
        ("asr_runtime_file",),
    )
    runtime = VerifiedArtifactSet(
        "a" * 64,
        runtime_root,
        (
            VerifiedArtifact(
                "asr-runtime",
                ("asr_runtime",),
                runtime_root,
                (runtime_file,),
            ),
            VerifiedArtifact(
                "embedding-runtime",
                ("embedding_runtime",),
                runtime_root,
                (),
            ),
            VerifiedArtifact(
                "vector-runtime",
                ("vector_runtime",),
                runtime_root,
                (),
            ),
        ),
    )
    configuration = RuntimeConfiguration(
        revision=1,
        profile=restored,
        knowledge_root=knowledge_root,
        knowledge_root_identity=KnowledgeRootIdentityV1(
            schema_version=1,
            root_uuid=UUID("11111111-1111-4111-8111-111111111111"),
            volume_uuid="test-volume",
            identity_kind="document_identifier",
            identity_proof_sha256="a" * 64,
            canonical_path_sha256=canonical_path_sha256(knowledge_root),
        ),
        meeting_output_root=output_root,
        model_root=model_root,
        llm=LLMRuntimeSettings(
            provider_id="deepseek",
            base_url="https://api.deepseek.com",
            model_id="deepseek-v4-flash",
            context_window_tokens=8192,
            connect_timeout_ms=300,
            total_timeout_ms=1500,
            credential_reference_id="deepseek",
        ),
        adaptive_quality_enabled=True,
        index_exclusions=ExclusionRules(meeting_output_directory=output_root),
    )
    monkeypatch.setattr(
        runtime_factory, "_verified_artifacts", lambda _: (models, runtime)
    )
    monkeypatch.setattr(runtime_factory, "_embedding_provider", lambda *_: _Embedding())
    monkeypatch.setattr(runtime_factory, "QdrantLocalStore", lambda _: _Closeable())
    monkeypatch.setattr(runtime_factory, "VersionedVectorStore", lambda **_: _Closeable())
    monkeypatch.setattr(runtime_factory, "KnowledgeIndexer", lambda **_: _Indexer())
    monkeypatch.setattr(runtime_factory, "HybridRetriever", lambda **_: object())
    llm_configs: list[object] = []
    monkeypatch.setattr(
        runtime_factory,
        "OpenAICompatibleProvider",
        lambda config, credentials: _RecordedLLM(config, credentials, llm_configs),
    )
    monkeypatch.setattr(runtime_factory, "AnswerGenerator", lambda *_, **__: object())
    credentials = CredentialVault()
    credentials.install("deepseek", "test-key")

    components = await runtime_factory.SelectedRuntimeComponentFactory().create(
        configuration, credentials, object()  # type: ignore[arg-type]
    )
    try:
        assert isinstance(components.speech._provider, SherpaZipformerProvider)
        assert components.speech._provider.runtime_variant == "fp32"
        assert [config.thinking_mode for config in llm_configs] == [
            "disabled",
            "provider_default",
        ]
        assert components.quality_generator is not None
        assert isinstance(
            components.quality_embedding_provider,
            PrioritizedEmbeddingQueue,
        )
        assert isinstance(components.quality_embedding_provider.provider, _Embedding)
        assert components.quality_embedding_provider.depth == 0
        assert components.quality_embedding_provider is not components.embedding_provider
    finally:
        await runtime_factory._close_reverse(components.closeables)
