from __future__ import annotations

import asyncio
import importlib.util
import json
import subprocess
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID

import pytest

from copilot_service.config import RuntimeConfigurator
from copilot_service.domain.models import AudioChannel, ClientCommand, ServerEvent
from copilot_service.generation.generator import AnswerGenerator
from copilot_service.ipc.audio_frame import AudioFrameFlag, AudioFrameHeader
from copilot_service.ipc.gateway import IPCGateway, IngressAudioFrame
from copilot_service.storage.meeting_markdown import RecoveredMeeting
from tests.factories import remote_final, source_ref, suggestion_final
from tests.integration.ipc.test_gateway import (
    SESSION_ID,
    _audio,
    _configure,
    _connect,
    _hello,
    _receive,
    _start_gateway,
    _start_session,
)
from tests.unit.generation.helpers import make_request
from tests.unit.orchestration.coordinator_fakes import ImmediateGenerator, coordinator_with
from tests.unit.storage.helpers import fixed_clock, make_store
from tests.unit.test_config import _runtime_profile


class Cancellation:
    cancelled = False


class FailingCloud:
    def __init__(self, code: str) -> None:
        self.code = code

    async def stream_answer(
        self,
        messages: Sequence[Mapping[str, str]],
        cancellation: Cancellation,
    ) -> AsyncIterator[str]:
        del messages, cancellation
        raise RuntimeError(self.code)
        yield ""


class HalfStreamCloud:
    async def stream_answer(
        self,
        messages: Sequence[Mapping[str, str]],
        cancellation: Cancellation,
    ) -> AsyncIterator[str]:
        del messages, cancellation
        yield "unfinished response without sentence boundary"
        raise RuntimeError("half_sse")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["http_429", "invalid_sse", "network_error"])
async def test_cloud_stream_failures_use_trusted_fallback_without_false_citation(
    failure: str,
) -> None:
    generator = AnswerGenerator(FailingCloud(failure))

    result = await generator.generate(make_request("Ship Thursday."), Cancellation())

    assert result is not None
    assert result.degraded is True
    assert result.status == "cloud_unavailable"
    assert result.text == "Ship Thursday. [S1]"
    assert result.knowledge_source_ids == ("S1",)


@pytest.mark.asyncio
async def test_half_sse_preserves_safe_prefix_without_unverified_citation() -> None:
    generator = AnswerGenerator(HalfStreamCloud())

    result = await generator.generate(make_request("Ship Thursday."), Cancellation())

    assert result is not None
    assert result.degraded is True
    assert result.status == "generation_interrupted"
    assert result.text == "unfinished response without sentence…"
    assert result.knowledge_source_ids == ()


class TimeoutRetriever:
    async def query(self, prepared):
        del prepared
        raise TimeoutError("qdrant_timeout")


@pytest.mark.asyncio
async def test_qdrant_timeout_degrades_to_no_external_evidence_and_does_not_crash() -> None:
    coordinator, sink, _ = coordinator_with(
        ImmediateGenerator(), retriever=TimeoutRetriever()
    )

    await coordinator.on_transcript(remote_final(text="What changed?"))
    await wait_until(lambda: bool(sink.suggestions))

    assert sink.suggestions[-1].knowledge_source_ids == ()
    assert sink.suggestions[-1].evidence_status.value == "no_knowledge_evidence"
    await coordinator.aclose()


class FailingASRApplication:
    async def on_configuration(self, configuration: Any) -> None:
        del configuration

    async def on_command(self, command: ClientCommand) -> Sequence[ServerEvent]:
        del command
        return ()

    async def on_audio(self, frame: IngressAudioFrame) -> Sequence[ServerEvent]:
        del frame
        raise RuntimeError("asr_failed")

    async def on_restore(self, recovered: RecoveredMeeting) -> None:
        del recovered

    async def reset_audio(self, session_id: UUID, reason: str) -> None:
        del session_id, reason


@pytest.mark.asyncio
async def test_asr_failure_keeps_gateway_alive_and_emits_exact_visible_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    gateway = IPCGateway(
        expected_token="test-session-token",
        configurator=RuntimeConfigurator(_runtime_profile()),
        application=FailingASRApplication(),
    )
    server = await gateway.serve()
    try:
        async with _connect(server.port) as connection:
            await _hello(connection)
            await _configure(connection, tmp_path)
            await _start_session(connection)
            await connection.send(_audio(0))
            assert (await _receive(connection)).type == "audio_ack"
            error = await _receive(connection)
            assert error.type == "error"
            assert error.code == "audio_processing_failed"
            assert error.retryable is True
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [OSError(28, "disk full"), PermissionError("denied")])
async def test_disk_or_permission_loss_retains_last_checkpoint_and_reports_failure(
    tmp_path: Path,
    failure: OSError,
) -> None:
    store = make_store(tmp_path, fixed_clock())
    await store.start("Storage Fault")
    await store.append_transcript(remote_final(text="first durable final"))
    assert await store.checkpoint(force=True) is True
    durable = next(tmp_path.rglob("*.inprogress.md")).read_text(encoding="utf-8")

    async def failing_writer(path: Path, data: str) -> None:
        del path, data
        raise failure

    store.atomic_writer = failing_writer
    await store.append_transcript(
        remote_final(
            utterance_id="remote:421:500",
            revision=1,
            text="not durable",
            end_sequence=500,
        )
    )

    assert await store.checkpoint(force=True) is False
    assert store.autosave.last_error_code == "storage_write_failed"
    assert next(tmp_path.rglob("*.inprogress.md")).read_text(encoding="utf-8") == durable
    await store.stop(final_checkpoint=False)


@pytest.mark.asyncio
async def test_crash_after_markdown_replace_recovers_checkpoint_before_replay_without_duplicate(
    tmp_path: Path,
) -> None:
    first = make_store(tmp_path, fixed_clock())
    transcript = remote_final(text="durable final")
    suggestion = suggestion_final(text="durable answer")
    await first.start("Crash Boundary")
    assert await first.append_transcript(transcript) is True
    assert await first.append_suggestion(suggestion, source_refs=(source_ref(),)) is True
    assert await first.checkpoint(force=True) is True
    await first.stop(final_checkpoint=False)

    recovered = await first.restore(first.meeting_id)
    restarted = make_store(tmp_path, fixed_clock())
    await restarted.resume(recovered)

    assert await restarted.append_transcript(transcript) is False
    assert (
        await restarted.append_suggestion(suggestion, source_refs=(source_ref(),))
        is False
    )
    assert len(restarted.ledger.entries) == 1
    assert restarted.ledger.completed_suggestion_cursor is not None
    await restarted.stop(final_checkpoint=False)


@pytest.mark.asyncio
async def test_port_collision_fails_second_bind_without_displacing_live_gateway() -> None:
    first = IPCGateway(
        expected_token="first-token",
        configurator=RuntimeConfigurator(_runtime_profile()),
    )
    second = IPCGateway(
        expected_token="second-token",
        configurator=RuntimeConfigurator(_runtime_profile()),
    )
    server = await first.serve()
    try:
        with pytest.raises(OSError):
            await second.serve(port=server.port)
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_invalid_ipc_frame_is_rejected_and_connection_remains_usable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    running = await _start_gateway()
    try:
        async with _connect(running.port) as connection:
            await _hello(connection)
            await _configure(connection, tmp_path)
            await _start_session(connection)
            await running.application.command_types.get()
            await connection.send(b"invalid")
            invalid = await _receive(connection)
            assert invalid.type == "error"
            assert invalid.code == "audio_frame_invalid"
            await connection.send(
                json.dumps(
                    {
                        "protocol_version": 1,
                        "type": "heartbeat",
                        "heartbeat_id": "after-invalid",
                        "client_monotonic_ns": 1,
                    }
                )
            )
            assert (await _receive(connection)).type == "heartbeat_ack"
    finally:
        await running.close()


@pytest.mark.asyncio
async def test_two_second_ack_backlog_keeps_ingress_bounded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    running = await _start_gateway(audio_capacity=1)
    running.application.audio_gate.clear()
    try:
        async with _connect(running.port) as connection:
            await _hello(connection)
            await _configure(connection, tmp_path)
            await _start_session(connection)
            await running.application.command_types.get()
            await connection.send(_audio(0))
            assert (await _receive(connection)).acknowledged.sequence == 0
            await running.application.audio_frames.get()
            await connection.send(_audio(1))
            assert (await _receive(connection)).acknowledged.sequence == 1
            await connection.send(_audio(2))
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(connection.recv(), timeout=2.0)
            assert running.gateway._connection is not None
            assert running.gateway._connection.audio_queue.qsize() <= 1
            running.application.audio_gate.set()
            assert (await _receive(connection)).acknowledged.sequence == 2
    finally:
        await running.close()


@pytest.mark.asyncio
async def test_device_and_sleep_clock_resets_acknowledge_before_discontinuity_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    running = await _start_gateway(audio_capacity=1)
    try:
        async with _connect(running.port) as connection:
            await _hello(connection)
            await _configure(connection, tmp_path)
            await _start_session(connection)
            await running.application.command_types.get()
            for index, reason in enumerate(("device_change", "clock_discontinuity")):
                resume = 10 + index * 10
                await connection.send(
                    json.dumps(
                        {
                            "protocol_version": 1,
                            "type": "reset_audio_stream",
                            "session_id": str(SESSION_ID),
                            "reset_id": f"reset-{reason}",
                            "dropped_after_sequence": resume - 2,
                            "resume_from_sequence": resume,
                            "reason": reason,
                        }
                    )
                )
                reset = await _receive(connection)
                assert reset.type == "audio_reset_ack"
                await connection.send(
                    discontinuity_audio(
                        resume,
                        capture_monotonic_ns=(
                            1_000_000_000
                            if reason == "device_change"
                            else 1_000_000_000 + 3 * 60 * 60 * 1_000_000_000
                        ),
                    )
                )
                acknowledgement = await _receive(connection)
                assert acknowledgement.type == "audio_ack"
                assert acknowledgement.acknowledged.sequence == resume
                released = await running.application.audio_frames.get()
                if reason == "clock_discontinuity":
                    assert released.header.capture_monotonic_ns > 3 * 60 * 60 * 1_000_000_000
    finally:
        await running.close()


def test_seeded_sensitive_artifact_scanner_detects_leaks_and_allows_authorized_stores() -> None:
    scanner = load_scanner()
    assert scanner.run_self_test() is True


def test_sensitive_artifact_scanner_rejects_failed_live_process_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scanner = load_scanner()
    monkeypatch.setattr(
        scanner.subprocess,
        "run",
        lambda *args, **kwargs: scanner.subprocess.CompletedProcess(
            args[0], 9, stdout="partial output\n", stderr="permission denied"
        ),
    )

    with pytest.raises(
        scanner.SensitiveArtifactError, match="process_snapshot_unavailable"
    ):
        scanner.current_app_process_arguments()


def test_sensitive_artifact_scanner_uses_absolute_ps_and_rejects_empty_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scanner = load_scanner()
    commands: list[list[str]] = []

    def empty_success(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(scanner.subprocess, "run", empty_success)

    with pytest.raises(
        scanner.SensitiveArtifactError, match="process_snapshot_unavailable"
    ):
        scanner.current_app_process_arguments()

    assert commands == [["/bin/ps", "-axo", "command="]]


def test_sensitive_artifact_scanner_matches_real_service_and_native_argv() -> None:
    scanner = load_scanner()
    secret = "sk-abcdefgh"

    findings = scanner.scan_process_snapshot(
        [
            f"/opt/python3 -m copilot_service --api-key={secret}",
            (
                "/work/repository/python-service/.venv/bin/python "
                f"-m copilot_service --secret={secret}"
            ),
            (
                "/work/repository/native/App/MeetingCopilot "
                f"--password={secret}"
            ),
            (
                "/work/repository/native/.build/debug/NativeIntegrationDriver "
                f"--credential={secret}"
            ),
        ]
    )

    assert findings == ["sensitive_process_argument"] * 4


def test_sensitive_artifact_scanner_cli_exits_two_when_live_process_snapshot_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scanner = load_scanner()
    monkeypatch.setattr(
        scanner.subprocess,
        "run",
        lambda *args, **kwargs: scanner.subprocess.CompletedProcess(
            args[0], 9, stdout="", stderr="permission denied"
        ),
    )
    monkeypatch.setattr(
        "sys.argv", ["scan-sensitive-artifacts.py", "--root", str(tmp_path)]
    )

    assert scanner.main() == 2


def load_scanner() -> ModuleType:
    script = (
        Path(__file__).resolve().parents[3]
        / "scripts"
        / "validation"
        / "scan-sensitive-artifacts.py"
    )
    spec = importlib.util.spec_from_file_location("scan_sensitive_artifacts_cli", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def discontinuity_audio(sequence: int, *, capture_monotonic_ns: int) -> bytes:
    header = AudioFrameHeader(
        channel=AudioChannel.REMOTE,
        flags=int(AudioFrameFlag.DISCONTINUITY),
        sequence=sequence,
        capture_monotonic_ns=capture_monotonic_ns,
        sample_count=320,
        payload_bytes=640,
    )
    return header.encode() + bytes(640)


async def wait_until(predicate: Any) -> None:
    for _ in range(100):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition did not become true")
