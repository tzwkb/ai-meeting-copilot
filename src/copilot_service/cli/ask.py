from __future__ import annotations

import asyncio
from uuid import uuid4

from copilot_service.cli.config import build_runtime_config, load_cli_config
from copilot_service.config import load_debug_runtime_profile
from copilot_service.domain.cancellation import CancellationToken
from copilot_service.domain.models import AudioChannel, TranscriptEvent
from copilot_service.generation.models import (
    GenerationRequest,
    ProviderContextLimits,
)
from copilot_service.ipc.credential_pipe import CredentialVault
from copilot_service.metrics.logger import MetricsLogger
from copilot_service.models.paths import bundled_resource_path
from copilot_service.runtime_factory import DebugSourceRuntimeComponentFactory


async def run_ask(question: str) -> int:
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
        inner = components.indexer._indexer
        if not inner.ready:
            await inner.scan()

        embedding_queue = components.indexer.embedding_queue
        prepared = await embedding_queue.embed_query(question)
        sources = await components.retriever.query(prepared)

        if not sources:
            print("(no relevant knowledge found)")
            return 0

        request_id = f"ask-{uuid4().hex[:8]}"
        utterance = TranscriptEvent(
            protocol_version=1,
            type="transcript_final",
            session_id=uuid4(),
            utterance_id=request_id,
            revision=1,
            request_id=None,
            service_emitted_monotonic_ns=0,
            channel=AudioChannel.REMOTE,
            start_sequence=0,
            end_sequence=1,
            capture_start_monotonic_ns=0,
            capture_end_monotonic_ns=0,
            text=question,
            language="auto",
            confidence=1.0,
        )
        gen_request = GenerationRequest(
            request_id=request_id,
            current_utterance=utterance,
            recent_turns=(),
            meeting_recalls=(),
            sources=tuple(sources),
            language="auto",
            limits=ProviderContextLimits(
                context_window_tokens=config.llm.context_window_tokens,
            ),
        )

        cancellation = CancellationToken()
        async for delta in components.generator.stream(gen_request, cancellation):
            if delta.type == "delta":
                print(delta.text, flush=True)
            elif delta.type == "final":
                print(delta.text)
                if delta.knowledge_source_ids:
                    print(f"\n--- sources: {', '.join(delta.knowledge_source_ids)}")

    finally:
        credentials.clear()
        metrics.close()
        await _close_components(components)

    return 0


async def _close_components(components: object) -> None:
    for name in ("generator", "retriever", "indexer", "speech"):
        resource = getattr(components, name, None)
        if resource is not None and hasattr(resource, "aclose"):
            try:
                await resource.aclose()
            except Exception:
                pass


__all__ = ["run_ask"]
