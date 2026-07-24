from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator, Sequence
from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from copilot_service import runtime_factory
from copilot_service.clock import SystemClock
from copilot_service.config import (
    AsrRuntimeProfile,
    EmbeddingRuntimeProfile,
    LLMRuntimeSettings,
    QualityCalibration,
    RuntimeConfiguration,
    RuntimeConfigurationError,
    RuntimeProfile,
    StageBaselineIds,
    StageHashes,
    VectorStoreRuntimeProfile,
)
from copilot_service.domain.cancellation import CancellationToken
from copilot_service.domain.models import (
    AudioChannel,
    CheckpointEvent,
    EndSessionCommand,
    ForceGenerateCommand,
    PauseSessionCommand,
    RetrievalStatusEvent,
    SetLanguageCommand,
    StartSessionCommand,
    SuggestionEvent,
    TranscriptEvent,
)
from copilot_service.generation.models import GenerationDelta, GenerationRequest
from copilot_service.ipc.audio_frame import AudioFrameFlag, AudioFrameHeader
from copilot_service.ipc.credential_pipe import CredentialVault
from copilot_service.ipc.gateway import IngressAudioFrame
from copilot_service.knowledge.exclusions import ExclusionRules
from copilot_service.knowledge.indexer import PrioritizedEmbeddingQueue
from copilot_service.knowledge.root_identity import (
    KnowledgeRootIdentityV1,
    canonical_path_sha256,
)
from copilot_service.metrics.logger import MetricsLogger
from copilot_service.orchestration.coordinator import CoordinatorStatus, LoadSnapshot
from copilot_service.providers.protocols import EmbeddedQuery
from copilot_service.retrieval.hybrid import RetrievalDiagnostic
from copilot_service.runtime import RuntimeComponents, RuntimeManager, _RuntimeLoadProbe
from copilot_service.speech.echo import EchoClassification
from copilot_service.speech.pipeline import ProcessedTranscript
from copilot_service.vector.models import SourceRef
from tests.fakes.clock import FakeClock


@pytest.mark.asyncio
async def test_runtime_load_probe_combines_live_ingress_and_asr_pending() -> None:
    speech = ScriptedSpeech()
    speech.current_queue_depth = 2
    probe = _RuntimeLoadProbe(lambda: 1, speech)

    assert await probe.snapshot() == LoadSnapshot(ingress_pending=1, asr_pending=2)

    unknown = _RuntimeLoadProbe(lambda: None, object())
    assert await unknown.snapshot() == LoadSnapshot(
        ingress_pending=None,
        asr_pending=None,
    )


@pytest.mark.asyncio
async def test_selected_runtime_gives_initial_cloud_generation_full_background_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configuration = runtime_configuration(tmp_path)
    configuration = replace(
        configuration,
        llm=replace(
            configuration.llm,
            connect_timeout_ms=300,
            total_timeout_ms=5_000,
        ),
    )

    class Closeable:
        async def aclose(self) -> None:
            return None

    class Indexer(Closeable):
        index_version = "runtime-deadline-test"
        embedding_queue = FakeEmbedding()

        def meeting_started(self) -> None:
            return None

        def meeting_ended(self) -> None:
            return None

        async def scan(self) -> object:
            return object()

        async def apply_path(self, _path: Path) -> object:
            return object()

    generator_arguments: list[dict[str, object]] = []

    def record_generator(_provider: object, **kwargs: object) -> object:
        generator_arguments.append(kwargs)
        return object()

    monkeypatch.setattr(runtime_factory, "_embedding_provider", lambda *_: FakeEmbedding())
    monkeypatch.setattr(runtime_factory, "_asr_provider", lambda *_: object())
    monkeypatch.setattr(runtime_factory, "SpeechPipeline", lambda _: ScriptedSpeech())
    monkeypatch.setattr(runtime_factory, "IndexState", lambda *_, **__: object())
    monkeypatch.setattr(runtime_factory, "SparseCorpus", lambda *_, **__: object())
    monkeypatch.setattr(runtime_factory, "SparseEncoder", lambda _: object())
    monkeypatch.setattr(runtime_factory, "QdrantLocalStore", lambda _: Closeable())
    monkeypatch.setattr(runtime_factory, "VersionedVectorStore", lambda **_: Closeable())
    monkeypatch.setattr(runtime_factory, "KnowledgeIndexer", lambda **_: Indexer())
    monkeypatch.setattr(runtime_factory, "HybridRetriever", lambda **_: object())
    monkeypatch.setattr(
        runtime_factory,
        "OpenAICompatibleProvider",
        lambda *_: Closeable(),
    )
    monkeypatch.setattr(runtime_factory, "AnswerGenerator", record_generator)
    credentials = CredentialVault()
    credentials.install("fake", "test-key")
    components = await runtime_factory.SelectedRuntimeComponentFactory(
        artifact_loader=lambda _: (object(), object()),  # type: ignore[arg-type]
        require_release_runtime_roles=False,
    ).create(
        configuration,
        credentials,
        object(),  # type: ignore[arg-type]
    )
    try:
        assert generator_arguments == [
            {
                "first_sentence_deadline_seconds": 3.0,
                "total_deadline_seconds": 5.0,
                "maximum_first_sentence_attempts": 2,
            }
        ]
    finally:
        await runtime_factory._close_reverse(components.closeables)


@pytest.mark.asyncio
async def test_runtime_wires_quality_comparison_to_reserved_provider(
    tmp_path: Path,
) -> None:
    configuration = replace(
        runtime_configuration(tmp_path),
        adaptive_quality_enabled=True,
    )
    metrics = MetricsLogger(tmp_path / "metrics.jsonl")
    speech = ScriptedSpeech()
    realtime_provider = TrackingQueriesEmbedding()
    realtime_queue = PrioritizedEmbeddingQueue(realtime_provider)
    quality_provider = BlockingDocumentsEmbedding()
    indexer = FakeIndexer()
    factory = AdaptiveComponentFactory(
        speech,
        realtime_queue,
        quality_provider,
        indexer,
    )
    manager = RuntimeManager(
        configuration.profile,
        CredentialVault(),
        metrics,
        component_factory=factory,
        quality_calibration=QualityCalibration(
            schema_version=1,
            validation_status="provisional_unvalidated",
            comparator_version=(
                f"normalized_answer_cosine_v1:{quality_provider.provider_id}"
            ),
            material_change_threshold=0.92,
        ),
        require_final_quality_calibration=False,
    )
    manager.attach_audio_ingress_probe(lambda: 0)

    async def publish(_event: object) -> bool:
        return True

    manager.attach_publisher(publish)  # type: ignore[arg-type]

    try:
        await manager.on_configuration(configuration)
        session_id = uuid4()
        await manager.on_command(start_command(session_id))
        await manager.on_audio(audio_frame(session_id, AudioChannel.REMOTE, 0))
        await wait_until(lambda: bool(realtime_provider.queries))
        await wait_until(
            lambda: any(
                deadline <= factory.clock.monotonic_ns() + 400_000_000
                for deadline in factory.clock.pending_sleep_deadlines_ns
            )
        )
        await factory.clock.advance_and_run(0.4)
        await wait_until(quality_provider.documents_started.is_set)

        assert not quality_provider.release_documents.is_set()
        assert realtime_provider.queries
        await manager.on_audio(audio_frame(session_id, AudioChannel.REMOTE, 1))
        await asyncio.wait_for(realtime_provider.second_query_started.wait(), timeout=1.0)

        assert realtime_provider.second_query_started.is_set()
        assert not quality_provider.release_documents.is_set()
    finally:
        quality_provider.release_documents.set()
        await manager.aclose()
        metrics.close()


@pytest.mark.asyncio
async def test_runtime_wires_audio_suggestion_checkpoint_pause_resume_and_finalize(
    tmp_path: Path,
) -> None:
    configuration = runtime_configuration(tmp_path)
    metrics = MetricsLogger(tmp_path / "metrics.jsonl")
    speech = ScriptedSpeech()
    embedding = FakeEmbedding()
    indexer = FakeIndexer()
    factory = FakeComponentFactory(speech, embedding, indexer)
    manager = RuntimeManager(
        configuration.profile,
        CredentialVault(),
        metrics,
        component_factory=factory,
        checkpoint_interval_seconds=0.01,
        meeting_id_factory=lambda: "meeting-runtime-test",
    )
    published: list[object] = []
    suggestion_published = asyncio.Event()

    async def publish(event: object) -> bool:
        published.append(event)
        if isinstance(event, SuggestionEvent):
            suggestion_published.set()
        return True

    manager.attach_publisher(publish)  # type: ignore[arg-type]
    await manager.on_configuration(configuration)
    session_id = uuid4()
    await manager.on_command(start_command(session_id))

    remote = await manager.on_audio(audio_frame(session_id, AudioChannel.REMOTE, 0))
    assert [event.type for event in remote] == ["transcript_final"]
    await asyncio.wait_for(suggestion_published.wait(), timeout=1.0)
    suggestions_before_mic = sum(isinstance(event, SuggestionEvent) for event in published)

    microphone = await manager.on_audio(audio_frame(session_id, AudioChannel.ME, 1))
    assert [event.channel for event in microphone] == [AudioChannel.ME]
    await asyncio.sleep(0)
    assert sum(isinstance(event, SuggestionEvent) for event in published) == (
        suggestions_before_mic
    )

    pause_events = await manager.on_command(pause_command(session_id, "pause-runtime-test"))
    pause_checkpoint = next(event for event in pause_events if isinstance(event, CheckpointEvent))
    assert pause_checkpoint.operation_id == "pause-runtime-test"
    inprogress = tuple(configuration.meeting_output_root.rglob("*.inprogress.md"))
    assert len(inprogress) == 1

    assert await manager.on_command(pause_command(session_id, "resume-runtime-test")) == ()
    await manager.on_command(language_command(session_id, "zh"))
    await manager.on_command(force_command(session_id, "native-force-7"))
    await wait_until(
        lambda: any(
            isinstance(event, SuggestionEvent) and event.request_id == "native-force-7"
            for event in published
        )
    )

    end_events = await manager.on_command(end_command(session_id, "end-runtime-test"))
    end_checkpoint = next(event for event in end_events if isinstance(event, CheckpointEvent))
    assert end_checkpoint.operation_id == "end-runtime-test"
    archived = tuple(configuration.meeting_output_root.rglob("*.md"))
    assert len(archived) == 1
    assert not archived[0].name.endswith(".inprogress.md")
    markdown = archived[0].read_text(encoding="utf-8")
    assert "What is the release plan?" in markdown
    assert "raw audio" not in markdown.casefold()

    await manager.aclose()
    metrics.close()
    assert speech.closed
    assert embedding.closed
    assert indexer.closed


@pytest.mark.asyncio
async def test_runtime_attaches_latest_content_free_retrieval_diagnostic_to_completion(
    tmp_path: Path,
) -> None:
    configuration = runtime_configuration(tmp_path)
    metrics = MetricsLogger(tmp_path / "metrics.jsonl")
    manager = RuntimeManager(
        configuration.profile,
        CredentialVault(),
        metrics,
        component_factory=FakeComponentFactory(
            ScriptedSpeech(),
            FakeEmbedding(),
            FakeIndexer(),
        ),
    )
    published: list[object] = []

    async def publish(event: object) -> bool:
        published.append(event)
        return True

    manager.attach_publisher(publish)  # type: ignore[arg-type]
    await manager.on_configuration(configuration)
    components = manager._require_components()
    diagnostic = RetrievalDiagnostic(
        sequence=1,
        query_sha256="a" * 64,
        snapshot_sha256="b" * 64,
        dense_top_score=0.81,
        sparse_top_score=1.2,
        gate_passed=True,
    )
    manager._components = replace(
        components,
        retriever=DiagnosticRetriever(diagnostic),
    )

    try:
        await manager._publish_coordinator(CoordinatorStatus("started", "request-1"))
        await manager._publish_coordinator(
            CoordinatorStatus(
                "complete",
                "request-1",
                retrieval_diagnostic=diagnostic,
            )
        )
    finally:
        await manager.aclose()
        metrics.close()

    events = [event for event in published if isinstance(event, RetrievalStatusEvent)]
    assert len(events) == 2
    assert events[0].query_sha256 is None
    assert events[1].query_sha256 == "a" * 64
    assert events[1].snapshot_sha256 == "b" * 64
    assert events[1].dense_top_score == pytest.approx(0.81)
    assert events[1].sparse_top_score == pytest.approx(1.2)
    assert events[1].gate_passed is True


@pytest.mark.asyncio
async def test_manual_force_reuses_auto_context_retrieval_diagnostic(
    tmp_path: Path,
) -> None:
    configuration = runtime_configuration(tmp_path)
    metrics = MetricsLogger(tmp_path / "metrics.jsonl")
    manager = RuntimeManager(
        configuration.profile,
        CredentialVault(),
        metrics,
        component_factory=FakeComponentFactory(
            ScriptedSpeech(),
            FakeEmbedding(),
            FakeIndexer(),
        ),
    )
    published: list[object] = []

    async def publish(event: object) -> bool:
        published.append(event)
        return True

    manager.attach_publisher(publish)  # type: ignore[arg-type]
    await manager.on_configuration(configuration)
    components = manager._require_components()
    manager._components = replace(
        components,
        retriever=DiagnosticRetriever(
            RetrievalDiagnostic(
                sequence=1,
                query_sha256="a" * 64,
                snapshot_sha256="b" * 64,
                dense_top_score=0.81,
                sparse_top_score=1.2,
                gate_passed=True,
            )
        ),
    )

    try:
        diagnostic = manager._require_components().retriever.latest_diagnostic
        await manager._publish_coordinator(CoordinatorStatus("started", "request-auto"))
        await manager._publish_coordinator(
            CoordinatorStatus(
                "complete",
                "request-auto",
                retrieval_diagnostic=diagnostic,
            )
        )
        await manager._publish_coordinator(CoordinatorStatus("started", "request-manual"))
        await manager._publish_coordinator(
            CoordinatorStatus(
                "complete",
                "request-manual",
                retrieval_diagnostic=diagnostic,
            )
        )
    finally:
        await manager.aclose()
        metrics.close()

    completed = [
        event
        for event in published
        if isinstance(event, RetrievalStatusEvent) and event.status == "complete"
    ]
    assert [event.request_id for event in completed] == ["request-auto", "request-manual"]
    assert [event.query_sha256 for event in completed] == ["a" * 64, "a" * 64]
    assert [event.snapshot_sha256 for event in completed] == ["b" * 64, "b" * 64]


@pytest.mark.asyncio
async def test_unavailable_retrieval_does_not_reuse_previous_request_diagnostic(
    tmp_path: Path,
) -> None:
    configuration = runtime_configuration(tmp_path)
    metrics = MetricsLogger(tmp_path / "metrics.jsonl")
    manager = RuntimeManager(
        configuration.profile,
        CredentialVault(),
        metrics,
        component_factory=FakeComponentFactory(
            ScriptedSpeech(),
            FakeEmbedding(),
            FakeIndexer(),
        ),
    )
    published: list[object] = []

    async def publish(event: object) -> bool:
        published.append(event)
        return True

    manager.attach_publisher(publish)  # type: ignore[arg-type]
    await manager.on_configuration(configuration)
    components = manager._require_components()
    manager._components = replace(
        components,
        retriever=DiagnosticRetriever(
            RetrievalDiagnostic(
                sequence=1,
                query_sha256="a" * 64,
                snapshot_sha256="b" * 64,
                dense_top_score=0.81,
                sparse_top_score=1.2,
                gate_passed=True,
            )
        ),
    )

    try:
        diagnostic = manager._require_components().retriever.latest_diagnostic
        await manager._publish_coordinator(CoordinatorStatus("started", "request-old"))
        await manager._publish_coordinator(
            CoordinatorStatus(
                "complete",
                "request-old",
                retrieval_diagnostic=diagnostic,
            )
        )
        await manager._publish_coordinator(CoordinatorStatus("started", "request-new"))
        await manager._publish_coordinator(CoordinatorStatus("unavailable", "request-new"))
    finally:
        await manager.aclose()
        metrics.close()

    unavailable = next(
        event
        for event in published
        if isinstance(event, RetrievalStatusEvent)
        and event.request_id == "request-new"
        and event.status == "unavailable"
    )
    assert unavailable.query_sha256 is None
    assert unavailable.snapshot_sha256 is None
    assert unavailable.dense_top_score is None
    assert unavailable.sparse_top_score is None
    assert unavailable.gate_passed is None


@pytest.mark.asyncio
async def test_start_session_is_rejected_until_knowledge_index_is_ready(
    tmp_path: Path,
) -> None:
    configuration = runtime_configuration(tmp_path)
    metrics = MetricsLogger(tmp_path / "metrics.jsonl")
    indexer = FakeIndexer()
    indexer.ready = False
    manager = RuntimeManager(
        configuration.profile,
        CredentialVault(),
        metrics,
        component_factory=FakeComponentFactory(
            ScriptedSpeech(),
            FakeEmbedding(),
            indexer,
        ),
    )
    await manager.on_configuration(configuration)

    with pytest.raises(
        RuntimeConfigurationError,
        match="knowledge_index_not_ready",
    ):
        await manager.on_command(start_command(uuid4()))

    assert not indexer.meeting_active
    assert tuple(configuration.meeting_output_root.iterdir()) == ()
    await manager.aclose()
    metrics.close()


class FakeComponentFactory:
    def __init__(
        self,
        speech: ScriptedSpeech,
        embedding: FakeEmbedding,
        indexer: FakeIndexer,
    ) -> None:
        self.speech = speech
        self.embedding = embedding
        self.indexer = indexer

    async def create(
        self,
        configuration: RuntimeConfiguration,
        credentials: CredentialVault,
        metrics: MetricsLogger,
    ) -> RuntimeComponents:
        del configuration, credentials, metrics
        return RuntimeComponents(
            speech=self.speech,
            embedding_provider=self.embedding,
            retriever=FakeRetriever(),
            generator=FakeGenerator(),
            indexer=self.indexer,
            clock=SystemClock(),
            closeables=(self.speech, self.embedding, self.indexer),
        )


class ScriptedSpeech:
    def __init__(self) -> None:
        self.session_id = UUID(int=0)
        self.closed = False
        self.current_queue_depth = 0

    async def warmup(self) -> None:
        return None

    async def reset_audio_stream(self, session_id: UUID | str, reason: str) -> None:
        assert reason
        self.session_id = UUID(str(session_id))

    async def push_audio(
        self, header: AudioFrameHeader, pcm_s16le: bytes
    ) -> Sequence[ProcessedTranscript]:
        assert len(pcm_s16le) == 640
        text = (
            "What is the release plan?"
            if header.channel is AudioChannel.REMOTE
            else "I will cover it."
        )
        event = TranscriptEvent(
            protocol_version=1,
            type="transcript_final",
            session_id=self.session_id,
            utterance_id=f"{header.channel.value}:{header.sequence}",
            revision=1,
            request_id=None,
            service_emitted_monotonic_ns=header.capture_monotonic_ns + 1,
            channel=header.channel,
            start_sequence=header.sequence,
            end_sequence=header.sequence,
            capture_start_monotonic_ns=header.capture_monotonic_ns,
            capture_end_monotonic_ns=header.capture_monotonic_ns,
            text=text,
            language="mixed",
            confidence=1.0,
        )
        return (
            ProcessedTranscript(
                event=event,
                should_generate=header.channel is AudioChannel.REMOTE,
                context_eligible=True,
                echo=EchoClassification.INDEPENDENT,
            ),
        )

    async def flush(self, channel: AudioChannel) -> Sequence[ProcessedTranscript]:
        del channel
        return ()

    async def aclose(self) -> None:
        self.closed = True


class FakeEmbedding:
    model_id = "fake-embedding"
    revision = "immutable-fake-revision"
    dimension = 2
    chunk_schema_id = "fake-chunk-schema"
    document_normalization_schema_id = "normalized-document-v1"
    closed = False

    @property
    def provider_id(self) -> str:
        return f"{self.model_id}@{self.revision}"

    def count_document_tokens(self, text: str) -> int:
        return len(text.split())

    async def embed_documents(self, texts: Sequence[str]) -> Sequence[tuple[float, ...]]:
        return tuple((1.0, 0.0) for _ in texts)

    async def embed_query(self, text: str) -> EmbeddedQuery:
        return EmbeddedQuery(text, (1.0, 0.0), self.provider_id, self.dimension)

    async def aclose(self) -> None:
        self.closed = True


class TrackingQueriesEmbedding(FakeEmbedding):
    def __init__(self) -> None:
        self.queries: list[str] = []
        self.second_query_started = asyncio.Event()

    async def embed_query(self, text: str) -> EmbeddedQuery:
        self.queries.append(text)
        if len(self.queries) >= 2:
            self.second_query_started.set()
        return await super().embed_query(text)


class BlockingDocumentsEmbedding(TrackingQueriesEmbedding):
    def __init__(self) -> None:
        super().__init__()
        self.documents_started = asyncio.Event()
        self.release_documents = asyncio.Event()

    async def embed_documents(self, texts: Sequence[str]) -> Sequence[tuple[float, ...]]:
        self.documents_started.set()
        await asyncio.shield(self.release_documents.wait())
        return tuple((1.0, 0.0) for _ in texts)

class FakeRetriever:
    async def query(self, prepared: EmbeddedQuery) -> Sequence[SourceRef]:
        return (
            SourceRef(
                source_id="S1",
                chunk_id="a" * 64,
                document_id="document-1",
                document_revision="revision-1",
                relative_path="release/plan.md",
                title="Release",
                heading_path=("Plan",),
                source_start_char=0,
                source_end_char=18,
                content="Ship by region.",
                content_hash=hashlib.sha256(b"Ship by region.").hexdigest(),
                modified_at="2026-07-17T00:00:00Z",
                score=1.0,
            ),
        )


class DiagnosticRetriever(FakeRetriever):
    def __init__(self, diagnostic: RetrievalDiagnostic) -> None:
        self.latest_diagnostic = diagnostic


class FakeGenerator:
    async def stream(
        self, request: GenerationRequest, cancellation: CancellationToken
    ) -> AsyncIterator[GenerationDelta]:
        if cancellation.cancelled:
            return
        source_ids = ("S1",) if request.sources else ()
        yield GenerationDelta(
            type="final",
            request_id=request.request_id,
            text="Ship by region [S1]." if source_ids else "Confirm the owner.",
            knowledge_source_ids=source_ids,
            meeting_ref_ids=(),
            degraded=False,
            status="ok",
            generation_origin="cloud_grounded",
            llm_attempted=True,
            llm_succeeded=True,
        )


class FakeIndexer:
    index_version = "knowledge-test-v1"

    def __init__(self) -> None:
        self.closed = False
        self.meeting_active = False
        self.ready = True

    def meeting_started(self) -> None:
        self.meeting_active = True

    def meeting_ended(self) -> None:
        self.meeting_active = False

    async def scan(self) -> object:
        return {"activated": True}

    async def aclose(self) -> None:
        self.closed = True


class AdaptiveComponentFactory:
    def __init__(
        self,
        speech: ScriptedSpeech,
        realtime_embedding: PrioritizedEmbeddingQueue,
        quality_embedding: BlockingDocumentsEmbedding,
        indexer: FakeIndexer,
    ) -> None:
        self.speech = speech
        self.realtime_embedding = realtime_embedding
        self.quality_embedding = quality_embedding
        self.indexer = indexer
        self.clock = FakeClock(start_monotonic_ns=1_100_000_000)

    async def create(
        self,
        configuration: RuntimeConfiguration,
        credentials: CredentialVault,
        metrics: MetricsLogger,
    ) -> RuntimeComponents:
        del configuration, credentials, metrics
        return RuntimeComponents(
            speech=self.speech,
            embedding_provider=self.realtime_embedding,
            quality_embedding_provider=self.quality_embedding,
            retriever=FakeRetriever(),
            generator=FakeGenerator(),
            quality_generator=FakeGenerator(),
            indexer=self.indexer,
            clock=self.clock,
            closeables=(
                self.speech,
                self.realtime_embedding,
                self.quality_embedding,
                self.indexer,
            ),
        )


def runtime_configuration(tmp_path: Path) -> RuntimeConfiguration:
    knowledge = tmp_path / "knowledge"
    output = tmp_path / "output"
    models = tmp_path / "models"
    knowledge.mkdir()
    output.mkdir()
    models.mkdir()
    profile = RuntimeProfile(
        schema_version=1,
        protocol_version=1,
        asr=AsrRuntimeProfile(
            provider="fake-asr",
            model_id="fake-asr-model",
            revision="immutable-asr",
            runtime_variant="test",
            first_usable_partial_p95_ms=1.0,
            endpoint_silence_ms=200,
            minimum_speech_ms=200,
            confidence_threshold=0.0,
            reset_policy="reset",
        ),
        embedding=EmbeddingRuntimeProfile(
            provider="fake-embedding",
            model_id="fake-embedding",
            revision="immutable-fake-revision",
            dense_dimension=2,
            tokenizer_revision="immutable-tokenizer",
            document_normalization_schema_id="normalized-document-v1",
            chunk_schema_id="fake-chunk-schema",
            sparse_encoder="fake-sparse",
            sparse_schema_version=1,
            evidence_threshold=0.0,
        ),
        vector_store=VectorStoreRuntimeProfile(
            provider="qdrant-client-local",
            index_schema_version=1,
        ),
        baseline_ids=StageBaselineIds(
            asr="a" * 12,
            retrieval="b" * 12,
            **{"vector-store": "c" * 12},
        ),
        selected_artifact_sha256=StageHashes(
            asr="a" * 64,
            retrieval="b" * 64,
            **{"vector-store": "c" * 64},
        ),
        trusted_inventory_sha256=StageHashes(
            asr="d" * 64,
            retrieval="e" * 64,
            **{"vector-store": "f" * 64},
        ),
    )
    identity = KnowledgeRootIdentityV1(
        schema_version=1,
        root_uuid=uuid4(),
        volume_uuid="test-volume",
        identity_kind="document_identifier",
        identity_proof_sha256="1" * 64,
        canonical_path_sha256=canonical_path_sha256(knowledge),
    )
    return RuntimeConfiguration(
        revision=1,
        profile=profile,
        knowledge_root=knowledge,
        knowledge_root_identity=identity,
        meeting_output_root=output,
        model_root=models,
        llm=LLMRuntimeSettings(
            provider_id="fake",
            base_url="https://api.example.com",
            model_id="fake-llm",
            context_window_tokens=8192,
            connect_timeout_ms=300,
            total_timeout_ms=1500,
            credential_reference_id="fake",
        ),
        adaptive_quality_enabled=False,
        index_exclusions=ExclusionRules(meeting_output_directory=output),
    )


def start_command(session_id: UUID) -> StartSessionCommand:
    return StartSessionCommand(
        protocol_version=1,
        type="start_session",
        session_id=session_id,
        meeting_title="Runtime Test",
        language="auto",
    )


def pause_command(session_id: UUID, operation_id: str) -> PauseSessionCommand:
    return PauseSessionCommand(
        protocol_version=1,
        type="pause_session",
        session_id=session_id,
        operation_id=operation_id,
    )


def end_command(session_id: UUID, operation_id: str) -> EndSessionCommand:
    return EndSessionCommand(
        protocol_version=1,
        type="end_session",
        session_id=session_id,
        operation_id=operation_id,
    )


def language_command(session_id: UUID, language: str) -> SetLanguageCommand:
    return SetLanguageCommand(
        protocol_version=1,
        type="set_language",
        session_id=session_id,
        language=language,
    )


def force_command(session_id: UUID, request_id: str) -> ForceGenerateCommand:
    return ForceGenerateCommand(
        protocol_version=1,
        type="force_generate",
        session_id=session_id,
        request_id=request_id,
    )


def audio_frame(session_id: UUID, channel: AudioChannel, sequence: int) -> IngressAudioFrame:
    flags = int(AudioFrameFlag.NO_TRIGGER) if channel is AudioChannel.ME else 0
    return IngressAudioFrame(
        session_id=session_id,
        header=AudioFrameHeader(
            channel=channel,
            flags=flags,
            sequence=sequence,
            capture_monotonic_ns=1_000_000_000 + sequence * 20_000_000,
            sample_count=320,
            payload_bytes=640,
        ),
        pcm_s16le=bytes(640),
    )


async def wait_until(predicate: object, attempts: int = 100) -> None:
    callback = predicate
    assert callable(callback)
    for _ in range(attempts):
        if callback():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition did not become true")
