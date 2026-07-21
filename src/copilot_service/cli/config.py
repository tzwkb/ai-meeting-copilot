from __future__ import annotations

import hashlib
import os
import uuid
from dataclasses import dataclass
from pathlib import Path

from copilot_service.config import (
    ExclusionRules,
    LLMRuntimeSettings,
    RuntimeComponentProfile,
    RuntimeConfiguration,
    RuntimeConfigurationError,
    load_debug_runtime_profile,
)
from copilot_service.knowledge.root_identity import KnowledgeRootIdentityV1, canonical_path_sha256
from copilot_service.models.paths import application_support_root


@dataclass(frozen=True, slots=True)
class CLIConfig:
    knowledge_root: Path
    output_root: Path
    api_key: str
    llm_provider_id: str
    llm_base_url: str
    llm_model_id: str
    model_root: Path


def load_cli_config(
    *,
    knowledge_root: Path | None = None,
    output_root: Path | None = None,
    api_key: str | None = None,
    llm_provider_id: str | None = None,
    llm_base_url: str | None = None,
    llm_model_id: str | None = None,
    model_root: Path | None = None,
) -> CLIConfig:
    knowledge = Path(os.environ.get(
        "COPILOT_KNOWLEDGE_ROOT",
        str(knowledge_root) if knowledge_root else "",
    )).resolve()
    if not knowledge.is_dir():
        raise RuntimeConfigurationError("knowledge_root_not_found")

    output = Path(os.environ.get(
        "COPILOT_OUTPUT_ROOT",
        str(output_root) if output_root else "",
    )).resolve()
    output.mkdir(parents=True, exist_ok=True)

    key = api_key or os.environ.get("COPILOT_API_KEY", "")
    if not key:
        raise RuntimeConfigurationError("credential_unavailable")

    return CLIConfig(
        knowledge_root=knowledge,
        output_root=output,
        api_key=key,
        llm_provider_id=llm_provider_id or os.environ.get("COPILOT_LLM_PROVIDER", "deepseek"),
        llm_base_url=llm_base_url or os.environ.get("COPILOT_LLM_BASE_URL", "https://api.deepseek.com/v1"),
        llm_model_id=llm_model_id or os.environ.get("COPILOT_LLM_MODEL", "deepseek-v4-flash"),
        model_root=model_root or _default_model_root(),
    )


def build_runtime_config(cli: CLIConfig) -> RuntimeConfiguration:
    from copilot_service.models.paths import bundled_resource_path

    debug_path = bundled_resource_path("debug-runtime-profile.json")
    selection = load_debug_runtime_profile(debug_path)
    profile = selection.profile

    root_hash = canonical_path_sha256(cli.knowledge_root)
    root_uuid = uuid.UUID(hex=hashlib.sha256(str(cli.knowledge_root.resolve()).encode()).hexdigest()[:32])
    identity = KnowledgeRootIdentityV1(
        schema_version=1,
        root_uuid=root_uuid,
        volume_uuid=None,
        identity_kind="launch_fallback",
        identity_proof_sha256=root_hash,
        canonical_path_sha256=root_hash,
    )
    return RuntimeConfiguration(
        revision=1,
        profile=profile,
        knowledge_root=cli.knowledge_root,
        knowledge_root_identity=identity,
        meeting_output_root=cli.output_root,
        model_root=cli.model_root,
        llm=LLMRuntimeSettings(
            provider_id=cli.llm_provider_id,
            base_url=cli.llm_base_url,
            model_id=cli.llm_model_id,
            context_window_tokens=65536,
            connect_timeout_ms=10_000,
            total_timeout_ms=15_000,
            credential_reference_id="default",
        ),
        adaptive_quality_enabled=False,
        index_exclusions=ExclusionRules(),
    )


def _default_model_root() -> Path:
    root = application_support_root() / "models"
    root.mkdir(parents=True, exist_ok=True)
    return root


__all__ = ["CLIConfig", "build_runtime_config", "load_cli_config"]
