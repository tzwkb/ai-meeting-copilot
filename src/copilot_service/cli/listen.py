from __future__ import annotations

import asyncio
import sys
import time
from uuid import uuid4

from copilot_service.audio.capture import capture_audio_frames, find_blackhole_device
from copilot_service.cli.config import build_runtime_config, load_cli_config
from copilot_service.config import load_debug_runtime_profile
from copilot_service.domain.cancellation import CancellationToken
from copilot_service.domain.models import AudioChannel, TranscriptEvent
from copilot_service.generation.models import (
    GenerationRequest,
    LanguageMode,
    ProviderContextLimits,
    RecentTurn,
)
from copilot_service.ipc.audio_frame import AudioFrameHeader
from copilot_service.ipc.credential_pipe import CredentialVault
from copilot_service.metrics.logger import MetricsLogger
from copilot_service.models.paths import bundled_resource_path
from copilot_service.runtime import RuntimeComponents
from copilot_service.runtime_factory import DebugSourceRuntimeComponentFactory
from copilot_service.speech.pipeline import ProcessedTranscript


async def run_listen(
    *,
    device_id: int | None = None,
    language: LanguageMode = "auto",
) -> int:
    cli = load_cli_config()
    config = build_runtime_config(cli)

    debug_path = bundled_resource_path("debug-runtime-profile.json")
    selection = load_debug_runtime_profile(debug_path)

    credentials = CredentialVault()
    credentials.install(config.llm.credential_reference_id, cli.api_key)

    metrics = MetricsLogger(cli.output_root / "metrics.jsonl")
    factory = DebugSourceRuntimeComponentFactory(selection)
    components = await factory.create(config, credentials, metrics)

    try:
        print("warming up ASR ...", file=sys.stderr, flush=True)
        await components.speech.warmup()
        print("ASR ready", file=sys.stderr, flush=True)

        if not components.indexer.ready:
            print("indexing knowledge base ...", file=sys.stderr, flush=True)
            await components.indexer.scan()
            print("index ready", file=sys.stderr, flush=True)

        device = device_id if device_id is not None else find_blackhole_device()
        if device is None:
            print("no audio input device found", file=sys.stderr)
            return 1

        print("listening (Ctrl+C to stop) ...", file=sys.stderr, flush=True)

        session_id = uuid4()
        await components.speech.reset_audio_stream(session_id, "session_start")
        sequence = 0
        recent: list[RecentTurn] = []
        # Whisper only finalizes a transcript on a silence endpoint or an
        # explicit flush. A continuous speaker (or audio with no silence gaps)
        # would otherwise never yield a transcript, so flush periodically.
        last_flush_ns = time.monotonic_ns()
        flush_interval_ns = 5_000_000_000

        async for frame_bytes in capture_audio_frames(device_id=device):
            now_ns = time.monotonic_ns()
            header = AudioFrameHeader(
                channel=AudioChannel.REMOTE,
                flags=0,
                sequence=sequence,
                capture_monotonic_ns=now_ns,
                sample_count=320,
                payload_bytes=len(frame_bytes),
            )
            sequence += 1

            processed = await components.speech.push_audio(header, frame_bytes)
            for item in processed:
                await _handle_transcript(item, components, config, recent, language)

            if now_ns - last_flush_ns >= flush_interval_ns:
                last_flush_ns = now_ns
                for item in await components.speech.flush(AudioChannel.REMOTE):
                    await _handle_transcript(item, components, config, recent, language)

    except KeyboardInterrupt:
        print("\nstopped", file=sys.stderr)
    finally:
        credentials.clear()
        metrics.close()
        await _close_components(components)

    return 0


async def _handle_transcript(
    item: ProcessedTranscript,
    components: RuntimeComponents,
    config: object,
    recent: list[RecentTurn],
    language: LanguageMode,
) -> None:
    event = item.event
    if event.type != "transcript_final":
        return

    print(f"\n[heard] {event.text}", flush=True)

    if not item.should_generate:
        return

    prepared = await components.indexer.embedding_queue.embed_query(event.text)
    sources = await components.retriever.query(prepared)

    if not sources:
        print("  (no relevant knowledge)")
        return

    request_id = f"live-{uuid4().hex[:8]}"
    gen_request = GenerationRequest(
        request_id=request_id,
        current_utterance=event,
        recent_turns=tuple(recent[-3:]),
        meeting_recalls=(),
        sources=tuple(sources),
        language=language,
        limits=ProviderContextLimits(context_window_tokens=65536),
    )

    cancellation = CancellationToken()
    async for delta in components.generator.stream(gen_request, cancellation):
        if delta.type == "delta":
            print(f"  {delta.text}", flush=True)
        elif delta.type == "final" and delta.knowledge_source_ids:
            print(f"  (sources: {', '.join(delta.knowledge_source_ids)})")

    recent.append(RecentTurn(
        session_id=event.session_id,
        utterance_id=event.utterance_id,
        capture_end_monotonic_ns=event.capture_end_monotonic_ns,
        channel=event.channel,
        text=event.text,
    ))


async def _close_components(components: object) -> None:
    for name in ("generator", "retriever", "indexer", "speech", "embedding_provider"):
        resource = getattr(components, name, None)
        if resource is not None and hasattr(resource, "aclose"):
            try:
                await resource.aclose()
            except Exception:
                pass


__all__ = ["run_listen"]
