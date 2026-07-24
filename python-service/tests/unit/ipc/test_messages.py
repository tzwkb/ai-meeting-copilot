import json
import hashlib
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest
from pydantic import ValidationError

from copilot_service.domain.models import SuggestionEvent, TranscriptEvent
from copilot_service.ipc.messages import CLIENT_COMMAND_ADAPTER, SERVER_EVENT_ADAPTER
from tests.factories import me_final, remote_final, suggestion_final

FIXTURE_ROOT = Path("../contracts/fixtures/control-v1")
CLIENT_FIXTURES = {
    "hello.json",
    "configure-runtime.json",
    "start-session.json",
    "resume-checkpoint.json",
    "list-recoverable-meetings.json",
    "resume-recovered-meeting.json",
    "archive-recovered-meeting.json",
    "pause-session.json",
    "end-session.json",
    "set-language.json",
    "force-generate.json",
    "reset-audio-stream.json",
    "heartbeat.json",
    "resource-snapshot.json",
}


def test_transcript_fixture_rejects_unknown_fields() -> None:
    payload = json.loads(Path("../contracts/fixtures/transcript-final-v1.json").read_text())
    event = TranscriptEvent.model_validate(payload)
    assert event.end_sequence == 420
    payload["unexpected"] = True
    try:
        TranscriptEvent.model_validate(payload)
    except ValueError:
        return
    raise AssertionError("unknown fields must be rejected")


@pytest.mark.parametrize("path", sorted(FIXTURE_ROOT.glob("*.json")), ids=lambda p: p.name)
def test_control_fixture_round_trips(path: Path) -> None:
    payload = json.loads(path.read_text())
    adapter = CLIENT_COMMAND_ADAPTER if path.name in CLIENT_FIXTURES else SERVER_EVENT_ADAPTER
    decoded = adapter.validate_python(payload)
    assert adapter.dump_python(decoded, mode="json") == payload


@pytest.mark.parametrize("adapter", [CLIENT_COMMAND_ADAPTER, SERVER_EVENT_ADAPTER])
def test_control_union_rejects_unknown_type(adapter: Any) -> None:
    with pytest.raises(ValidationError):
        adapter.validate_python({"protocol_version": 1, "type": "future_type"})


def test_nested_cursor_rejects_extra_key() -> None:
    payload = _fixture("resume-checkpoint.json")
    payload["last_audio_ack"]["bare_sequence"] = 420
    with pytest.raises(ValidationError):
        CLIENT_COMMAND_ADAPTER.validate_python(payload)


@pytest.mark.parametrize("name", ["pause-session.json", "end-session.json"])
def test_lifecycle_command_requires_bounded_operation_id(name: str) -> None:
    payload = _fixture(name)
    del payload["operation_id"]
    with pytest.raises(ValidationError):
        CLIENT_COMMAND_ADAPTER.validate_python(payload)

    payload = _fixture(name)
    payload["operation_id"] = "x" * 65
    with pytest.raises(ValidationError):
        CLIENT_COMMAND_ADAPTER.validate_python(payload)


def test_checkpoint_operation_id_is_not_valid_on_restore_event() -> None:
    lifecycle = _fixture("checkpoint.json")
    decoded = SERVER_EVENT_ADAPTER.validate_python(lifecycle)
    assert decoded.operation_id == lifecycle["operation_id"]

    del lifecycle["operation_id"]
    assert SERVER_EVENT_ADAPTER.validate_python(lifecycle).operation_id is None

    restored = _fixture("checkpoint-restored.json")
    restored["operation_id"] = "pause-1"
    with pytest.raises(ValidationError):
        SERVER_EVENT_ADAPTER.validate_python(restored)


@pytest.mark.parametrize("name", ["transcript-final.json", "suggestion-final.json"])
def test_events_require_session_scoped_identity(name: str) -> None:
    payload = _fixture(name)
    del payload["session_id"]
    with pytest.raises(ValidationError):
        SERVER_EVENT_ADAPTER.validate_python(payload)


@pytest.mark.parametrize("request_id", [None, ""])
def test_suggestion_requires_nonempty_request_id(request_id: object) -> None:
    payload = _fixture("suggestion-final.json")
    payload["request_id"] = request_id
    with pytest.raises(ValidationError):
        SERVER_EVENT_ADAPTER.validate_python(payload)


def test_suggestion_rejects_missing_request_id() -> None:
    payload = _fixture("suggestion-final.json")
    del payload["request_id"]
    with pytest.raises(ValidationError):
        SERVER_EVENT_ADAPTER.validate_python(payload)


def test_transcript_requires_explicit_nullable_request_id() -> None:
    payload = _fixture("transcript-final.json")
    assert TranscriptEvent.model_validate(payload).request_id is None
    del payload["request_id"]
    with pytest.raises(ValidationError):
        TranscriptEvent.model_validate(payload)


def test_transcript_only_serializes_nondefault_interruption_marker() -> None:
    default_payload = SERVER_EVENT_ADAPTER.dump_python(remote_final(), mode="json")
    filtered = remote_final().model_copy(update={"interrupts_current_request": False})
    filtered_payload = SERVER_EVENT_ADAPTER.dump_python(filtered, mode="json")

    assert "interrupts_current_request" not in default_payload
    assert filtered_payload["interrupts_current_request"] is False


def test_configure_runtime_rejects_noncanonical_and_secret_fields() -> None:
    payload = _fixture("configure-runtime.json")
    payload["knowledge_root"] += "/../Knowledge"
    payload["llm"]["api_key"] = "must-not-cross-ipc"
    with pytest.raises(ValidationError):
        CLIENT_COMMAND_ADAPTER.validate_python(payload)


def test_model_root_must_be_under_application_support() -> None:
    payload = _fixture("configure-runtime.json")
    payload["model_root"] = "/tmp/models"
    with pytest.raises(ValidationError):
        CLIENT_COMMAND_ADAPTER.validate_python(payload)


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    [("knowledge_source_ids", ["M1"]), ("meeting_refs", [{
        "ref_id": "S1",
        "session_id": "11111111-1111-1111-1111-111111111111",
        "utterance_id": "me:80:90",
        "capture_end_monotonic_ns": 90_000_000,
        "channel": "me",
    }])],
)
def test_suggestion_keeps_knowledge_and_meeting_refs_separate(
    field: str, invalid_value: object
) -> None:
    payload = _fixture("suggestion-final.json")
    payload[field] = invalid_value
    with pytest.raises(ValidationError):
        SuggestionEvent.model_validate(payload)


def test_grounded_suggestion_requires_knowledge_source() -> None:
    payload = _fixture("suggestion-final.json")
    payload["knowledge_source_ids"] = []
    payload["meeting_refs"] = [
        {
            "ref_id": "M1",
            "session_id": "11111111-1111-1111-1111-111111111111",
            "utterance_id": "me:80:90",
            "capture_end_monotonic_ns": 90_000_000,
            "channel": "me",
        }
    ]
    with pytest.raises(ValidationError):
        SuggestionEvent.model_validate(payload)


def test_suggestion_requires_strict_content_free_generation_attestation() -> None:
    payload = _fixture("suggestion-final.json")
    payload.update({
        "generation_pass": "initial",
        "generation_origin": "cloud_grounded",
        "llm_attempted": True,
        "llm_succeeded": True,
    })

    event = SuggestionEvent.model_validate(payload)
    assert event.generation_pass == "initial"
    assert event.generation_origin == "cloud_grounded"
    assert event.llm_attempted is True
    assert event.llm_succeeded is True

    for field in (
        "generation_pass",
        "generation_origin",
        "llm_attempted",
        "llm_succeeded",
    ):
        invalid = dict(payload)
        invalid.pop(field)
        with pytest.raises(ValidationError):
            SuggestionEvent.model_validate(invalid)


def test_cloud_streaming_attestation_is_limited_to_content_free_delta() -> None:
    payload = _fixture("suggestion-final.json")
    payload.update({
        "type": "suggestion_delta",
        "text": "Ship Friday after review…",
        "evidence_status": "no_knowledge_evidence",
        "knowledge_source_ids": [],
        "meeting_refs": [],
        "degraded": False,
        "generation_pass": "initial",
        "generation_origin": "cloud_streaming",
        "llm_attempted": True,
        "llm_succeeded": False,
    })

    event = SuggestionEvent.model_validate(payload)
    assert event.type == "suggestion_delta"
    assert event.generation_origin == "cloud_streaming"
    assert event.llm_attempted is True
    assert event.llm_succeeded is False

    invalid_updates = (
        {"type": "suggestion_final"},
        {"knowledge_source_ids": ["S1"], "evidence_status": "grounded"},
        {"llm_succeeded": True},
        {"llm_attempted": False},
        {"degraded": True},
    )
    for update in invalid_updates:
        invalid = dict(payload)
        invalid.update(update)
        with pytest.raises(ValidationError):
            SuggestionEvent.model_validate(invalid)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("generation_pass", "retry"),
        ("generation_origin", "remote_unknown"),
        ("llm_attempted", 1),
        ("llm_succeeded", 1),
    ],
)
def test_suggestion_rejects_invalid_generation_attestation(
    field: str, value: object
) -> None:
    payload = _fixture("suggestion-final.json")
    payload.update({
        "generation_pass": "initial",
        "generation_origin": "cloud_grounded",
        "llm_attempted": True,
        "llm_succeeded": True,
    })
    payload[field] = value

    with pytest.raises(ValidationError):
        SuggestionEvent.model_validate(payload)


@pytest.mark.parametrize(
    ("name", "status"),
    [("health.json", "future_health"), ("retrieval-status.json", "future_retrieval")],
)
def test_server_status_enums_reject_unknown_values(name: str, status: str) -> None:
    payload = _fixture(name)
    payload["status"] = status
    with pytest.raises(ValidationError):
        SERVER_EVENT_ADAPTER.validate_python(payload)


@pytest.mark.parametrize("request_id", [None, ""])
def test_retrieval_status_requires_nonempty_request_id(request_id: object) -> None:
    payload = _fixture("retrieval-status.json")
    payload["request_id"] = request_id
    with pytest.raises(ValidationError):
        SERVER_EVENT_ADAPTER.validate_python(payload)


def test_retrieval_status_rejects_missing_request_id() -> None:
    payload = _fixture("retrieval-status.json")
    del payload["request_id"]
    with pytest.raises(ValidationError):
        SERVER_EVENT_ADAPTER.validate_python(payload)


def test_retrieval_status_accepts_only_complete_content_free_diagnostic_tuple() -> None:
    payload = _fixture("retrieval-status.json")
    payload.update(
        {
            "query_sha256": "a" * 64,
            "snapshot_sha256": "b" * 64,
            "dense_top_score": 0.81,
            "sparse_top_score": 1.2,
            "gate_passed": True,
        }
    )

    event = SERVER_EVENT_ADAPTER.validate_python(payload)

    assert event.query_sha256 == "a" * 64
    assert event.snapshot_sha256 == "b" * 64
    assert event.dense_top_score == pytest.approx(0.81)
    assert event.sparse_top_score == pytest.approx(1.2)
    assert event.gate_passed is True

    for field in ("query_sha256", "snapshot_sha256", "gate_passed"):
        incomplete = dict(payload)
        incomplete.pop(field)
        with pytest.raises(ValidationError):
            SERVER_EVENT_ADAPTER.validate_python(incomplete)

    started = dict(payload)
    started["status"] = "started"
    with pytest.raises(ValidationError):
        SERVER_EVENT_ADAPTER.validate_python(started)


@pytest.mark.parametrize("name", ["retrieval-status.json", "suggestion-final.json"])
def test_assembly_provenance_is_complete_and_strict(name: str) -> None:
    payload = _fixture(name)
    payload.update(
        {
            "assembly_id": "assembly-1",
            "assembly_revision": 2,
            "assembled_question": "first fragment\nsecond fragment",
        }
    )

    event = SERVER_EVENT_ADAPTER.validate_python(payload)
    assert event.assembly_id == "assembly-1"
    assert event.assembly_revision == 2
    assert event.assembled_question == "first fragment\nsecond fragment"

    for field in ("assembly_id", "assembly_revision", "assembled_question"):
        incomplete = dict(payload)
        incomplete.pop(field)
        with pytest.raises(ValidationError):
            SERVER_EVENT_ADAPTER.validate_python(incomplete)


def test_capture_and_service_clocks_are_not_cross_compared() -> None:
    payload = _fixture("transcript-final.json")
    payload["capture_start_monotonic_ns"] = 9_000_000_000
    payload["capture_end_monotonic_ns"] = 9_100_000_000
    payload["service_emitted_monotonic_ns"] = 1
    assert TranscriptEvent.model_validate(payload).service_emitted_monotonic_ns == 1


def test_transcript_factories_are_deterministic_and_channel_scoped() -> None:
    clock_overrides = {
        "capture_start_monotonic_ns": 9_000_000_000,
        "capture_end_monotonic_ns": 9_100_000_000,
    }
    first = remote_final(**clock_overrides)
    second = remote_final(**clock_overrides)
    microphone = me_final()
    assert first == second
    assert first.channel.value == "remote"
    assert microphone.channel.value == "me"
    assert first.capture_start_monotonic_ns < first.capture_end_monotonic_ns


def test_suggestion_factory_keeps_source_namespaces_separate() -> None:
    event = suggestion_final()
    assert event.knowledge_source_ids == ("S1",)
    assert event.meeting_refs[0].ref_id == "M1"


def test_swift_fixture_mirror_matches_canonical_bytes_and_manifest() -> None:
    repository_root = Path("..").resolve()
    result = subprocess.run(
        [sys.executable, "scripts/contracts/sync-swift-fixtures.py", "--check"],
        cwd=repository_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr

    mirror = repository_root / "native/Packages/MeetingCopilotKit/Tests/CopilotIPCTests/Resources/control-v1"
    manifest_lines = (mirror / "manifest.sha256").read_text().splitlines()
    canonical_files = sorted(FIXTURE_ROOT.glob("*.json"))
    assert len(manifest_lines) == len(canonical_files)
    for source, manifest_line in zip(canonical_files, manifest_lines, strict=True):
        expected_hash = hashlib.sha256(source.read_bytes()).hexdigest()
        assert manifest_line == f"{expected_hash}  {source.name}"
        assert (mirror / source.name).read_bytes() == source.read_bytes()


def _fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURE_ROOT / name).read_text())
