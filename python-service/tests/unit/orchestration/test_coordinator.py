from __future__ import annotations

import asyncio

import pytest

from copilot_service.domain.models import AudioChannel
from copilot_service.speech.pipeline import ProcessedTranscript
from copilot_service.speech.echo import EchoClassification
from tests.factories import me_final, remote_final, remote_partial
from tests.fakes.clock import FakeClock
from tests.unit.orchestration.coordinator_fakes import (
    ControlledGenerator,
    ImmediateGenerator,
    RecordingRetriever,
    coordinator_with,
)
from tests.unit.orchestration.fakes import FakeEmbeddingProvider


class CountingEmbedding(FakeEmbeddingProvider):
    def __init__(self) -> None:
        self.queries: list[str] = []

    async def embed_query(self, text: str):
        self.queries.append(text)
        return await super().embed_query(text)


@pytest.mark.asyncio
async def test_new_remote_speech_invalidates_old_stream() -> None:
    generator = ControlledGenerator()
    coordinator, sink, _retriever = coordinator_with(generator)
    await coordinator.on_transcript(remote_final(utterance_id="remote:1:10", text="First question"))
    await generator.wait_until_streaming("remote:1:10")
    await coordinator.on_transcript(remote_partial(utterance_id="remote:20:25", text="Second"))
    await generator.emit_late_delta("remote:1:10", "stale")
    assert "stale" not in sink.visible_text
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_stable_partial_prefetches_without_generating() -> None:
    clock = FakeClock()
    retriever = RecordingRetriever()
    coordinator, sink, _ = coordinator_with(
        ImmediateGenerator(), clock=clock, retriever=retriever
    )
    await coordinator.on_transcript(
        remote_partial(utterance_id="remote:1:5", text="German deadline")
    )
    clock.advance_ms(300)
    await coordinator.tick()
    assert retriever.queries == ["German deadline"]
    assert sink.suggestions == []
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_final_reuses_close_partial_and_encodes_query_exactly_once() -> None:
    clock = FakeClock()
    embedding = CountingEmbedding()
    coordinator, _sink, _retriever = coordinator_with(
        ImmediateGenerator(), clock=clock, embedding=embedding
    )
    await coordinator.on_transcript(
        remote_partial(utterance_id="remote:1:5", text="German deadline Thursday")
    )
    clock.advance_ms(300)
    await coordinator.tick()
    await coordinator.on_transcript(
        remote_final(
            utterance_id="remote:1:10",
            revision=2,
            text="German deadline is Thursday",
            end_sequence=10,
        )
    )
    await asyncio.sleep(0)
    assert embedding.queries == ["German deadline Thursday"]
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_number_change_repairs_prefetch_with_second_encoding() -> None:
    clock = FakeClock()
    embedding = CountingEmbedding()
    coordinator, _sink, _retriever = coordinator_with(
        ImmediateGenerator(), clock=clock, embedding=embedding
    )
    await coordinator.on_transcript(
        remote_partial(utterance_id="remote:1:5", text="Ship on 17 July")
    )
    clock.advance_ms(300)
    await coordinator.tick()
    await coordinator.on_transcript(
        remote_final(
            utterance_id="remote:1:10",
            revision=2,
            text="Ship on 18 July",
            end_sequence=10,
        )
    )
    await asyncio.sleep(0)
    assert embedding.queries == ["Ship on 17 July", "Ship on 18 July"]
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_microphone_final_updates_context_but_never_generates() -> None:
    generator = ImmediateGenerator()
    coordinator, sink, _retriever = coordinator_with(generator)
    processed = ProcessedTranscript(
        event=me_final(text="My context"),
        should_generate=False,
        context_eligible=True,
        echo=EchoClassification.INDEPENDENT,
    )
    await coordinator.on_transcript(processed)
    await asyncio.sleep(0)
    assert processed.event.channel is AudioChannel.ME
    assert sink.suggestions == []
    assert generator.requests == []
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_force_generate_uses_current_stable_partial() -> None:
    generator = ImmediateGenerator()
    coordinator, sink, _retriever = coordinator_with(generator)
    partial = remote_partial(utterance_id="remote:1:5", text="Current partial")
    await coordinator.on_transcript(partial)
    request_id = coordinator.force_generate()
    assert request_id == "request-1"
    for _ in range(10):
        if sink.suggestions:
            break
        await asyncio.sleep(0)
    assert sink.suggestions[-1].utterance_id == partial.utterance_id
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_adaptive_quality_uses_a_distinct_generator() -> None:
    fast = ImmediateGenerator("FAST_DISABLED")
    quality = ImmediateGenerator("QUALITY_PROVIDER_DEFAULT")
    coordinator, sink, _retriever = coordinator_with(
        fast,
        quality_generator=quality,
        adaptive_quality_enabled=True,
    )

    await coordinator.on_transcript(remote_final(text="When does it ship?"))
    for _ in range(100):
        if fast.requests and quality.requests:
            break
        await asyncio.sleep(0)

    assert len(fast.requests) == 1
    assert len(quality.requests) == 1
    assert sink.suggestions[0].text == "FAST_DISABLED"
    assert sink.suggestions[-1].text == "QUALITY_PROVIDER_DEFAULT"
    await coordinator.aclose()
