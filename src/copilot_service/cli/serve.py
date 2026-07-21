from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from copilot_service.cli.config import build_runtime_config, load_cli_config
from copilot_service.config import load_debug_runtime_profile
from copilot_service.ipc.credential_pipe import CredentialVault
from copilot_service.metrics.logger import MetricsLogger
from copilot_service.models.paths import bundled_resource_path
from copilot_service.runtime_factory import DebugSourceRuntimeComponentFactory


async def run_serve(knowledge_root: Path, output_root: Path) -> int:
    cli = load_cli_config(knowledge_root=knowledge_root, output_root=output_root)
    config = build_runtime_config(cli)

    debug_path = bundled_resource_path("debug-runtime-profile.json")
    selection = load_debug_runtime_profile(debug_path)

    credentials = CredentialVault()
    credentials.install(config.llm.credential_reference_id, cli.api_key)

    metrics = MetricsLogger(cli.output_root / "metrics.jsonl")
    factory = DebugSourceRuntimeComponentFactory(selection)
    components = await factory.create(config, credentials, metrics)

    try:
        print(f"indexing {knowledge_root} ...", flush=True)
        inner = components.indexer._indexer
        result = await inner.scan()
        print(
            f"index ready: {result.indexed_files} indexed, "
            f"{result.deleted_files} deleted, "
            f"{result.failed_files} failed",
            flush=True,
        )
        if not result.activated:
            print("index activation failed", file=sys.stderr, flush=True)
            return 1

        print("watching for changes ...", flush=True)

        from copilot_service.knowledge.watcher import KnowledgeWatcher
        watcher = KnowledgeWatcher(knowledge_root)
        try:
            await asyncio.wait_for(watcher.wait_ready(), timeout=5.0)
        except asyncio.TimeoutError:
            print("watcher not ready after 5s, exiting", flush=True)
            return 0

        async for event in watcher.events():
            print(f"[changed] {event.path}", flush=True)
            apply_result = await inner.apply_path(event.path)
            print(f"  -> {apply_result.action} {apply_result.relative_path}")

    except KeyboardInterrupt:
        print("\nstopped", flush=True)
    finally:
        credentials.clear()
        metrics.close()
        for name in ("indexer", "embedding_provider"):
            resource = getattr(components, name, None)
            if resource is not None and hasattr(resource, "aclose"):
                try:
                    await resource.aclose()
                except Exception:
                    pass
    return 0


__all__ = ["run_serve"]
