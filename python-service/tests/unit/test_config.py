import json
from pathlib import Path
from uuid import UUID

import pytest

from copilot_service.bench.profile import finalize_profile
from copilot_service.config import (
    RecoveryCatalog,
    RuntimeConfigurationError,
    RuntimeConfigurator,
    RuntimeProfile,
    RuntimeProfileError,
    load_runtime_profile,
)
from copilot_service.domain.models import (
    ConfigureRuntimeCommand,
    KnowledgeRootIdentity,
    LLMConfiguration,
)
from copilot_service.knowledge.root_identity import canonical_path_sha256
from tests.unit.bench.test_profile import build_promoted_decisions


def _runtime_profile() -> RuntimeProfile:
    return RuntimeProfile.model_validate(
        {
            "schema_version": 1,
            "protocol_version": 1,
            "asr": {
                "provider": "whisper-cpp",
                "model_id": "tiny",
                "revision": "a" * 40,
                "runtime_variant": "metal",
                "first_usable_partial_p95_ms": 90.0,
                "endpoint_silence_ms": 500,
                "minimum_speech_ms": 200,
                "confidence_threshold": 0.7,
                "reset_policy": "discard_pending",
            },
            "embedding": {
                "provider": "e5-onnx",
                "model_id": "multilingual-e5-small",
                "revision": "b" * 40,
                "dense_dimension": 384,
                "tokenizer_revision": "c" * 40,
                "document_normalization_schema_id": "normalized-document-v1",
                "chunk_schema_id": "chunk-v1",
                "sparse_encoder": "bm25",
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


def _command(
    knowledge_root: Path,
    output_root: Path,
    model_root: Path,
    *,
    base_url: str = "https://api.deepseek.com",
    context_window_tokens: int = 8192,
) -> ConfigureRuntimeCommand:
    identity = KnowledgeRootIdentity(
        schema_version=1,
        root_uuid=UUID("11111111-1111-4111-8111-111111111111"),
        volume_uuid=UUID("22222222-2222-4222-8222-222222222222"),
        identity_kind="document_identifier",
        identity_proof_sha256="a" * 64,
        canonical_path_sha256=canonical_path_sha256(knowledge_root),
    )
    llm = LLMConfiguration.model_construct(
        provider_id="deepseek",
        base_url=base_url,
        model_id="deepseek-v4-flash",
        context_window_tokens=context_window_tokens,
        connect_timeout_ms=300,
        total_timeout_ms=1500,
        credential_reference_id="keychain-deepseek",
    )
    return ConfigureRuntimeCommand.model_construct(
        protocol_version=1,
        type="configure_runtime",
        knowledge_root=str(knowledge_root),
        knowledge_root_identity=identity,
        meeting_output_root=str(output_root),
        model_root=str(model_root),
        llm=llm,
        adaptive_quality_enabled=True,
    )


def test_loads_only_profile_bound_to_selected_verified_baselines(tmp_path: Path) -> None:
    decisions, _ = build_promoted_decisions(tmp_path)
    output = tmp_path / "config/runtime-profile.json"
    finalize_profile(decisions, output)

    profile = load_runtime_profile(output, project_root=tmp_path)

    assert profile.protocol_version == 1
    assert profile.vector_store.provider == "qdrant-client-local"
    assert len(profile.identity_sha256) == 64


@pytest.mark.parametrize("mutation", ["blocked", "profile-hash", "baseline-hash"])
def test_runtime_rejects_staged_blocked_or_hash_mismatched_profiles(
    tmp_path: Path,
    mutation: str,
) -> None:
    decisions, baselines = build_promoted_decisions(tmp_path)
    output = tmp_path / "config/runtime-profile.json"
    finalize_profile(decisions, output)
    if mutation == "blocked":
        decision_path = decisions / "asr.json"
        decision = json.loads(decision_path.read_text())
        decision.update(status="blocked_local_asr", winner=None, reasons=["stage_unavailable"])
        decision["selected_configuration"] = {}
        decision_path.write_text(json.dumps(decision))
    elif mutation == "profile-hash":
        profile = json.loads(output.read_text())
        profile["selected_artifact_sha256"]["asr"] = "0" * 64
        output.write_text(json.dumps(profile))
    else:
        decision = json.loads((decisions / "asr.json").read_text())
        baseline = baselines / decision["baseline_id"]
        (baseline / "gate.json").write_text("{}")

    with pytest.raises(RuntimeProfileError):
        load_runtime_profile(output, project_root=tmp_path)


def test_runtime_configuration_canonicalizes_roots_and_excludes_meeting_output(
    tmp_path: Path,
) -> None:
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    output = knowledge / "generated-meetings"
    models = tmp_path / "models"
    models.mkdir()
    configurator = RuntimeConfigurator(_runtime_profile())

    configured = configurator.apply(_command(knowledge, output, models))

    assert configured.knowledge_root == knowledge.resolve()
    assert configured.meeting_output_root == output.resolve()
    assert configured.llm.context_window_tokens == 8192
    assert configured.index_exclusions.is_excluded(
        output / "meetings" / "sample.md",
        root=knowledge,
    )
    assert not hasattr(configured.llm, "api_key")


@pytest.mark.parametrize(
    ("base_url", "context_window_tokens", "code"),
    [
        ("http://api.example.com", 8192, "llm_endpoint_insecure"),
        ("https://api.example.com", 1024, "llm_context_window_too_small"),
    ],
)
def test_runtime_rejects_insecure_cloud_or_too_small_context(
    tmp_path: Path,
    base_url: str,
    context_window_tokens: int,
    code: str,
) -> None:
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    models = tmp_path / "models"
    models.mkdir()

    with pytest.raises(RuntimeConfigurationError) as raised:
        RuntimeConfigurator(_runtime_profile()).apply(
            _command(
                knowledge,
                tmp_path / "meetings",
                models,
                base_url=base_url,
                context_window_tokens=context_window_tokens,
            )
        )

    assert raised.value.code == code


def test_recovery_catalog_never_interprets_recovery_id_as_path(tmp_path: Path) -> None:
    catalog = RecoveryCatalog(tmp_path)

    for unsafe in ("../outside", "/tmp/outside", "..\\outside", "line\nbreak"):
        with pytest.raises(RuntimeConfigurationError):
            catalog.restore(unsafe)
