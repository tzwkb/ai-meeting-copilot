from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import yaml

from copilot_service.clock import SystemClock
from copilot_service.config import (
    QualityCalibration,
    RuntimeConfiguration,
    RuntimeConfigurator,
)
from copilot_service.domain.cancellation import CancellationToken
from copilot_service.domain.models import AudioChannel, EvidenceStatus, SuggestionEvent
from copilot_service.generation.models import GenerationDelta, GenerationRequest
from copilot_service.ipc.audio_frame import AudioFrameFlag, AudioFrameHeader
from copilot_service.ipc.credential_pipe import CredentialVault
from copilot_service.ipc.gateway import IPCGateway
from copilot_service.metrics.logger import MetricsLogger
from copilot_service.providers.protocols import EmbeddedQuery
from copilot_service.runtime import RuntimeComponents, RuntimeManager
from copilot_service.speech.echo import EchoClassification
from copilot_service.speech.pipeline import ProcessedTranscript
from tests.integration.ipc.test_gateway import (
    SESSION_ID,
    _configure_payload,
    _connect,
    _hello,
    _receive,
)
from tests.integration.knowledge.test_indexer import IndexerStack, build_stack
from tests.integration.knowledge.test_indexer import FakeEmbedding
from tests.unit.test_config import _runtime_profile


def test_evidence_detail_fixture_matches_request_scoped_retrieval_and_suggestions() -> None:
    root = (
        Path(__file__).resolve().parents[3]
        / "contracts"
        / "fixtures"
        / "control-v1"
    )
    evidence = json.loads((root / "evidence-detail.json").read_text(encoding="utf-8"))
    retrieval = json.loads((root / "retrieval-status.json").read_text(encoding="utf-8"))
    suggestions = [
        json.loads((root / name).read_text(encoding="utf-8"))
        for name in ("suggestion-delta.json", "suggestion-final.json")
    ]

    details = evidence["sources"]
    assert evidence["request_id"] == retrieval["request_id"]
    assert all(item["request_id"] == evidence["request_id"] for item in suggestions)
    required = {"source_id", "relative_path", "title", "heading_path", "content"}
    assert all(isinstance(item, dict) and required <= set(item) for item in details)
    evidence_ids = {item["source_id"] for item in details}
    assert evidence_ids == set(retrieval["knowledge_source_ids"])
    assert all(set(item["knowledge_source_ids"]) <= evidence_ids for item in suggestions)


def test_native_fake_manifest_is_content_free_and_matches_e2e_identity() -> None:
    root = Path(__file__).resolve().parents[3]
    config = yaml.safe_load(
        (root / "benchmarks" / "config" / "e2e.yaml").read_text(encoding="utf-8")
    )
    manifest_path = root / config["fixture_manifest"]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    assert set(manifest) == {
        "schema_version",
        "fixture_kind",
        "provider_ids",
        "model_ids",
    }
    assert manifest["schema_version"] == 1
    assert manifest["fixture_kind"] == "native_full_stack_fake_v1"
    assert manifest["provider_ids"] == config["provider_ids"]
    assert manifest["model_ids"] == config["model_ids"]
    serialized = json.dumps(manifest, ensure_ascii=True).casefold()
    assert not any(
        forbidden in serialized
        for forbidden in ("transcript", "suggestion_text", "secret", "credential", "private/")
    )


@pytest.mark.asyncio
async def test_real_loopback_gateway_composes_fake_selected_runtime_and_restores_before_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    stack = build_stack(tmp_path)
    (stack.root / "release-en.md").write_text(
        "# Orion Release\nShip Thursday by region.", encoding="utf-8"
    )
    (stack.root / "release-zh.md").write_text(
        "# Orion 发布\n按地区在周四发布。", encoding="utf-8"
    )
    assert (await stack.indexer.scan()).activated
    first_generator = ScriptedStreamingGenerator()
    first_speech = ScriptedSpeech()
    first_manager, _first_gateway, first_server, first_metrics = await start_runtime(
        tmp_path,
        stack,
        first_speech,
        first_generator,
    )
    checkpoint: Any
    try:
        async with _connect(first_server.port) as connection:
            await _hello(connection)
            await connection.send(json.dumps(_configure_payload(tmp_path)))
            assert (await _receive(connection)).type == "config_applied"
            await connection.send(
                json.dumps({
                    "protocol_version": 1,
                    "type": "start_session",
                    "session_id": str(SESSION_ID),
                    "meeting_title": "Orion Review",
                    "language": "auto",
                })
            )

            await connection.send(audio(0, AudioChannel.REMOTE))
            first = await receive_type(connection, "suggestion_final")
            assert isinstance(first, SuggestionEvent)
            assert first.knowledge_source_ids
            assert first.evidence_status is EvidenceStatus.GROUNDED
            first_source_refs = first_generator.requests[-1].sources

            await connection.send(audio(1, AudioChannel.ME))
            microphone = await receive_type(connection, "transcript_final")
            assert microphone.channel is AudioChannel.ME
            await asyncio.sleep(0)
            assert len(first_generator.requests) == 1

            await connection.send(
                json.dumps({
                    "protocol_version": 1,
                    "type": "set_language",
                    "session_id": str(SESSION_ID),
                    "language": "zh",
                })
            )
            switched = await receive_type(connection, "suggestion_final")
            assert isinstance(switched, SuggestionEvent)
            assert first_generator.requests[-1].language == "zh"
            assert first_generator.requests[-1].sources == first_source_refs

            await connection.send(audio(2, AudioChannel.REMOTE))
            memory_only = await receive_type(connection, "suggestion_final")
            assert isinstance(memory_only, SuggestionEvent)
            assert memory_only.knowledge_source_ids == ()
            assert memory_only.evidence_status is EvidenceStatus.NO_KNOWLEDGE_EVIDENCE
            assert memory_only.text == "知识库暂未找到匹配证据；先核对问题范围。"
            assert memory_only.meeting_refs == ()
            assert memory_only.degraded is False
            assert "Earlier context confirms the owner" not in memory_only.text

            await connection.send(
                json.dumps({
                    "protocol_version": 1,
                    "type": "pause_session",
                    "session_id": str(SESSION_ID),
                    "operation_id": "pause-full-stack",
                })
            )
            checkpoint = await receive_type(connection, "checkpoint")
            assert checkpoint.operation_id == "pause-full-stack"
    finally:
        first_server.close()
        await first_server.wait_closed()
        await first_manager.aclose()
        first_metrics.close()

    restart_root = tmp_path / "restart-index"
    restart_root.mkdir()
    restarted_stack = build_stack(restart_root)
    (restarted_stack.root / "release-en.md").write_text(
        "# Orion Release\nShip Thursday by region.", encoding="utf-8"
    )
    assert (await restarted_stack.indexer.scan()).activated
    restarted_speech = ScriptedSpeech()
    restarted_generator = ScriptedStreamingGenerator()
    restarted_manager, _gateway, restarted_server, restarted_metrics = await start_runtime(
        tmp_path,
        restarted_stack,
        restarted_speech,
        restarted_generator,
    )
    try:
        async with _connect(restarted_server.port) as connection:
            await _hello(connection)
            await connection.send(json.dumps(_configure_payload(tmp_path)))
            assert (await _receive(connection)).type == "config_applied"
            await connection.send(
                json.dumps({
                    "protocol_version": 1,
                    "type": "resume_checkpoint",
                    "meeting_id": checkpoint.meeting_id,
                    "ledger_generation": checkpoint.ledger_generation,
                    "last_audio_ack": {
                        "session_id": str(SESSION_ID),
                        "sequence": 1,
                    },
                    "latest_silence": None,
                    "last_context_final": (
                        checkpoint.last_context_final.model_dump(mode="json")
                        if checkpoint.last_context_final is not None
                        else None
                    ),
                    "last_suggestion": (
                        checkpoint.last_suggestion.model_dump(mode="json")
                        if checkpoint.last_suggestion is not None
                        else None
                    ),
                })
            )
            await connection.send(
                audio(2, AudioChannel.REMOTE, flags=int(AudioFrameFlag.REPLAY))
            )
            assert (await _receive(connection)).type == "checkpoint_restored"
            assert (await _receive(connection)).type == "audio_ack"
            replayed = await receive_type(connection, "transcript_final")
            assert replayed.utterance_id == "remote:2"
            assert restarted_generator.requests == []

            await connection.send(
                json.dumps({
                    "protocol_version": 1,
                    "type": "end_session",
                    "session_id": str(SESSION_ID),
                    "operation_id": "end-full-stack",
                })
            )
            ended = await receive_type(connection, "checkpoint")
            assert ended.operation_id == "end-full-stack"
    finally:
        restarted_server.close()
        await restarted_server.wait_closed()
        await restarted_manager.aclose()
        restarted_metrics.close()

    meetings = tuple((tmp_path / "meeting-output").rglob("*.md"))
    assert len(meetings) == 1
    markdown = meetings[0].read_text(encoding="utf-8")
    assert "## Transcript State" in markdown
    assert "## Suggestions State" in markdown
    assert "Orion" in markdown
    assert first_source_refs[0].content in markdown
    assert "audio_path" not in markdown
    assert ".pcm" not in markdown


class SelectedComponentFactory:
    def __init__(
        self,
        stack: IndexerStack,
        speech: ScriptedSpeech,
        generator: ScriptedStreamingGenerator,
    ) -> None:
        self.stack = stack
        self.speech = speech
        self.generator = generator
        self.quality_embedding = FakeEmbedding()

    async def create(
        self,
        configuration: RuntimeConfiguration,
        credentials: CredentialVault,
        metrics: MetricsLogger,
    ) -> RuntimeComponents:
        del configuration, credentials, metrics
        return RuntimeComponents(
            speech=self.speech,
            embedding_provider=self.stack.embedding,
            retriever=MemoryAwareRetriever(self.stack),
            generator=self.generator,
            indexer=self.stack.indexer,
            clock=SystemClock(),
            closeables=(self.speech, self.quality_embedding, self.stack.indexer),
            quality_embedding_provider=self.quality_embedding,
        )


class MemoryAwareRetriever:
    def __init__(self, stack: IndexerStack) -> None:
        self.stack = stack

    async def query(self, prepared: EmbeddedQuery):
        if "memory-only" in prepared.text.casefold():
            return ()
        return await self.stack.retriever.query(prepared)


class ScriptedSpeech:
    def __init__(self) -> None:
        self.session_id = UUID(int=0)

    async def warmup(self) -> None:
        return None

    async def reset_audio_stream(self, session_id: UUID | str, reason: str) -> None:
        assert reason
        self.session_id = UUID(str(session_id))

    async def push_audio(
        self, header: AudioFrameHeader, pcm_s16le: bytes
    ) -> Sequence[ProcessedTranscript]:
        assert len(pcm_s16le) == 640
        text = {
            (AudioChannel.REMOTE, 0): "What is the Orion release plan?",
            (AudioChannel.ME, 1): "I own the rollout.",
            (AudioChannel.REMOTE, 2): "Orion memory-only recap?",
        }[(header.channel, header.sequence)]
        capture = 1_000_000_000 if header.sequence < 2 else 200_000_000_000
        from copilot_service.domain.models import TranscriptEvent

        event = TranscriptEvent(
            protocol_version=1,
            type="transcript_final",
            session_id=self.session_id,
            utterance_id=f"{header.channel.value}:{header.sequence}",
            revision=1,
            request_id=None,
            service_emitted_monotonic_ns=capture + 1,
            channel=header.channel,
            start_sequence=header.sequence,
            end_sequence=header.sequence,
            capture_start_monotonic_ns=capture,
            capture_end_monotonic_ns=capture,
            text=text,
            language="mixed",
            confidence=1.0,
        )
        no_trigger = bool(header.flags & AudioFrameFlag.NO_TRIGGER)
        return (
            ProcessedTranscript(
                event=event,
                should_generate=header.channel is AudioChannel.REMOTE and not no_trigger,
                context_eligible=True,
                echo=EchoClassification.INDEPENDENT,
            ),
        )

    async def flush(self, channel: AudioChannel) -> Sequence[ProcessedTranscript]:
        del channel
        return ()

    async def aclose(self) -> None:
        return None


class ScriptedStreamingGenerator:
    def __init__(self) -> None:
        self.requests: list[GenerationRequest] = []

    async def stream(
        self, request: GenerationRequest, cancellation: CancellationToken
    ) -> AsyncIterator[GenerationDelta]:
        self.requests.append(request)
        await asyncio.sleep(0)
        if cancellation.cancelled:
            return
        sources = tuple(source.source_id for source in request.sources[:1])
        meeting_refs = tuple(recall.ref_id for recall in request.meeting_recalls[:1])
        if "memory-only" in request.current_utterance.text.casefold():
            sources = ()
            text = "Earlier context confirms the owner. [M1]"
        else:
            meeting_refs = ()
            text = f"{request.sources[0].content} [{request.sources[0].source_id}]"
        yield GenerationDelta(
            type="delta",
            request_id=request.request_id,
            text=text[:20],
            knowledge_source_ids=sources,
            meeting_ref_ids=meeting_refs,
            degraded=False,
            status="ok",
            generation_origin="cloud_grounded",
            llm_attempted=True,
            llm_succeeded=True,
        )
        await asyncio.sleep(0)
        if cancellation.cancelled:
            return
        yield GenerationDelta(
            type="final",
            request_id=request.request_id,
            text=text,
            knowledge_source_ids=sources,
            meeting_ref_ids=meeting_refs,
            degraded=False,
            status="ok",
            generation_origin="cloud_grounded",
            llm_attempted=True,
            llm_succeeded=True,
        )


async def start_runtime(
    tmp_path: Path,
    stack: IndexerStack,
    speech: ScriptedSpeech,
    generator: ScriptedStreamingGenerator,
) -> tuple[RuntimeManager, IPCGateway, Any, MetricsLogger]:
    profile = _runtime_profile()
    metrics = MetricsLogger(tmp_path / f"metrics-{id(stack)}.jsonl")
    manager = RuntimeManager(
        profile,
        CredentialVault(),
        metrics,
        component_factory=SelectedComponentFactory(stack, speech, generator),
        checkpoint_interval_seconds=3600.0,
        meeting_id_factory=lambda: "meeting-full-stack-fake",
        quality_calibration=QualityCalibration(
            schema_version=1,
            validation_status="provisional_unvalidated",
            comparator_version=(
                "normalized_answer_cosine_v1:fake-model@" + "1" * 40
            ),
            material_change_threshold=0.92,
        ),
        require_final_quality_calibration=False,
    )
    gateway = IPCGateway(
        expected_token="test-session-token",
        configurator=RuntimeConfigurator(profile),
        application=manager,
    )
    manager.attach_publisher(gateway.publish)
    server = await gateway.serve()
    return manager, gateway, server, metrics


def audio(sequence: int, channel: AudioChannel, *, flags: int = 0) -> bytes:
    if channel is AudioChannel.ME:
        flags |= int(AudioFrameFlag.NO_TRIGGER)
    header = AudioFrameHeader(
        channel=channel,
        flags=flags,
        sequence=sequence,
        capture_monotonic_ns=(
            1_000_000_000 if sequence < 2 else 200_000_000_000
        ),
        sample_count=320,
        payload_bytes=640,
    )
    return header.encode() + bytes(640)


async def receive_type(connection: Any, expected: str) -> Any:
    for _ in range(20):
        event = await _receive(connection)
        if event.type == expected:
            return event
    raise AssertionError(f"did not receive {expected}")
