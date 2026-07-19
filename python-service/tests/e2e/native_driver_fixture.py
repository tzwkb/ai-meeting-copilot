from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import tempfile
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from uuid import UUID

from copilot_service.clock import SystemClock
from copilot_service.config import RuntimeConfiguration, RuntimeConfigurator, RuntimeProfile
from copilot_service.domain.cancellation import CancellationToken
from copilot_service.domain.models import AudioChannel, TranscriptEvent
from copilot_service.generation.models import GenerationDelta, GenerationRequest
from copilot_service.ipc.audio_frame import AudioFrameHeader
from copilot_service.ipc.auth import take_session_token_from_environment
from copilot_service.ipc.credential_pipe import CredentialVault, read_credential_envelope
from copilot_service.ipc.gateway import IPCGateway
from copilot_service.knowledge.indexer import PrioritizedEmbeddingQueue
from copilot_service.metrics.logger import MetricsLogger
from copilot_service.providers.protocols import EmbeddedQuery
from copilot_service.runtime import RuntimeComponents, RuntimeManager
from copilot_service.speech.echo import EchoClassification
from copilot_service.speech.pipeline import ProcessedTranscript
from copilot_service.vector.models import SourceRef


class FixtureSpeech:
    def __init__(self) -> None:
        self._session_id = UUID(int=0)

    @property
    def current_queue_depth(self) -> int:
        return 0

    async def warmup(self) -> None:
        return None

    async def push_audio(
        self, header: AudioFrameHeader, pcm_s16le: bytes
    ) -> Sequence[ProcessedTranscript]:
        if len(pcm_s16le) != header.payload_bytes:
            raise ValueError("fixture_audio_size_mismatch")
        event = TranscriptEvent(
            protocol_version=1,
            type="transcript_final",
            session_id=self._session_id,
            utterance_id=f"{header.channel.value}:{header.sequence}:{header.sequence}",
            revision=1,
            request_id=None,
            service_emitted_monotonic_ns=SystemClock().monotonic_ns(),
            channel=header.channel,
            start_sequence=header.sequence,
            end_sequence=header.sequence,
            capture_start_monotonic_ns=header.capture_monotonic_ns,
            capture_end_monotonic_ns=header.capture_monotonic_ns,
            text=(
                "Fixture remote question."
                if header.channel is AudioChannel.REMOTE
                else "Fixture microphone context."
            ),
            language="en",
            confidence=1.0,
        )
        return (
            ProcessedTranscript(
                event=event,
                should_generate=False,
                context_eligible=True,
                echo=EchoClassification.INDEPENDENT,
            ),
        )

    async def flush(self, channel: AudioChannel) -> Sequence[ProcessedTranscript]:
        del channel
        return ()

    async def reset_audio_stream(self, session_id: UUID | str, reason: str) -> None:
        if not reason:
            raise ValueError("fixture_reset_reason_missing")
        self._session_id = UUID(str(session_id))

    async def aclose(self) -> None:
        return None


class FixtureEmbeddingProvider:
    provider_id = "fake-selected-embedding"
    model_id = "fake-selected-bilingual-model"
    revision = "b" * 40
    dimension = 3
    document_normalization_schema_id = "normalized-document-v1"
    chunk_schema_id = "chunk-v1"

    def count_document_tokens(self, text: str) -> int:
        return max(1, len(text.split()))

    async def embed_documents(
        self, texts: Sequence[str]
    ) -> Sequence[tuple[float, ...]]:
        return tuple((1.0, 0.0, 0.0) for _ in texts)

    async def embed_query(self, text: str) -> EmbeddedQuery:
        return EmbeddedQuery(text, (1.0, 0.0, 0.0), self.provider_id, 3)

    async def aclose(self) -> None:
        return None


class FixtureRetriever:
    async def query(self, prepared: EmbeddedQuery) -> Sequence[SourceRef]:
        del prepared
        content = "Fixture source confirms the planned response."
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        return (
            SourceRef(
                source_id="S1",
                chunk_id=hashlib.sha256(b"native-full-stack-fixture").hexdigest(),
                document_id="fixture-document",
                document_revision="fixture-revision-v1",
                relative_path="fixture/source.md",
                title="Fixture Source",
                heading_path=("Fixture",),
                source_start_char=0,
                source_end_char=len(content),
                content=content,
                content_hash=content_hash,
                modified_at="2026-01-01T00:00:00Z",
                score=1.0,
            ),
        )


class FixtureGenerator:
    async def stream(
        self, request: GenerationRequest, cancellation: CancellationToken
    ) -> AsyncIterator[GenerationDelta]:
        if cancellation.cancelled:
            return
        source_ids = tuple(source.source_id for source in request.sources[:1])
        text = "Fixture answer is ready. [S1]" if source_ids else "Fixture answer is ready."
        yield GenerationDelta(
            type="delta",
            request_id=request.request_id,
            text=text,
            knowledge_source_ids=source_ids,
            meeting_ref_ids=(),
            degraded=False,
            status="ok",
            generation_origin="cloud_grounded",
            llm_attempted=True,
            llm_succeeded=True,
        )
        if cancellation.cancelled:
            return
        yield GenerationDelta(
            type="final",
            request_id=request.request_id,
            text=text,
            knowledge_source_ids=source_ids,
            meeting_ref_ids=(),
            degraded=False,
            status="ok",
            generation_origin="cloud_grounded",
            llm_attempted=True,
            llm_succeeded=True,
        )


class FixtureIndexer:
    index_version = "native-full-stack-fixture-v1"
    ready = True

    def __init__(self, embedding_queue: PrioritizedEmbeddingQueue) -> None:
        self.embedding_queue = embedding_queue

    def meeting_started(self) -> None:
        return None

    def meeting_ended(self) -> None:
        return None

    async def scan(self) -> object:
        return {"status": "ready"}

    async def aclose(self) -> None:
        return None


class FixtureComponentFactory:
    async def create(
        self,
        configuration: RuntimeConfiguration,
        credentials: CredentialVault,
        metrics: MetricsLogger,
    ) -> RuntimeComponents:
        del configuration, credentials, metrics
        speech = FixtureSpeech()
        embedding = FixtureEmbeddingProvider()
        embedding_queue = PrioritizedEmbeddingQueue(embedding)
        indexer = FixtureIndexer(embedding_queue)
        return RuntimeComponents(
            speech=speech,
            embedding_provider=embedding_queue,
            retriever=FixtureRetriever(),
            generator=FixtureGenerator(),
            indexer=indexer,
            clock=SystemClock(),
            closeables=(speech, embedding, embedding_queue, indexer),
        )


def fixture_profile() -> RuntimeProfile:
    return RuntimeProfile.model_validate(
        {
            "schema_version": 1,
            "protocol_version": 1,
            "asr": {
                "provider": "fake-selected-asr",
                "model_id": "fake-selected-asr-model",
                "revision": "a" * 40,
                "runtime_variant": "fixture",
                "first_usable_partial_p95_ms": 1.0,
                "endpoint_silence_ms": 1,
                "minimum_speech_ms": 1,
                "confidence_threshold": 1.0,
                "reset_policy": "discard_pending",
            },
            "embedding": {
                "provider": "fake-selected-embedding",
                "model_id": "fake-selected-bilingual-model",
                "revision": "b" * 40,
                "dense_dimension": 3,
                "tokenizer_revision": "c" * 40,
                "document_normalization_schema_id": "normalized-document-v1",
                "chunk_schema_id": "chunk-v1",
                "sparse_encoder": "none",
                "sparse_schema_version": 1,
                "evidence_threshold": 0.0,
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


async def run_fixture(*, credential_stdin: bool) -> None:
    token = take_session_token_from_environment()
    credentials = CredentialVault()
    if credential_stdin:
        read_credential_envelope(sys.stdin.buffer, credentials)
    profile = fixture_profile()
    with tempfile.TemporaryDirectory(prefix="meeting-copilot-native-fixture-") as temporary:
        metrics = MetricsLogger(Path(temporary) / "metrics.jsonl")
        manager = RuntimeManager(
            profile,
            credentials,
            metrics,
            component_factory=FixtureComponentFactory(),
            meeting_id_factory=lambda: "native-full-stack-fixture",
        )
        gateway = IPCGateway(
            expected_token=token,
            configurator=RuntimeConfigurator(profile),
            application=manager,
            metrics=metrics,
        )
        manager.attach_publisher(gateway.publish)
        server = await gateway.serve(host="127.0.0.1", port=0)
        try:
            sys.stdout.write(
                json.dumps(
                    {
                        "type": "ready",
                        "port": server.port,
                        "protocol_version": 1,
                        "runtime_validation_status": "provisional_unvalidated",
                        "service_process_id": os.getpid(),
                    },
                    ensure_ascii=True,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                + "\n"
            )
            sys.stdout.flush()
            await server.serve_forever()
        finally:
            server.close()
            await server.wait_closed()
            await manager.aclose()
            credentials.clear()
            metrics.close()


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--credential-stdin", action="store_true")
    try:
        arguments = parser.parse_args()
        asyncio.run(run_fixture(credential_stdin=arguments.credential_stdin))
    except KeyboardInterrupt:
        return 0
    except Exception:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
