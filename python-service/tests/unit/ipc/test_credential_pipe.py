import json
import os
import struct
from io import BytesIO, StringIO
from pathlib import Path
from collections.abc import Iterator
from contextlib import contextmanager
from typing import BinaryIO

import pytest

from copilot_service import bootstrap
from copilot_service.bootstrap import (
    BootstrapError,
    ServiceRuntimeSelection,
    _load_service_runtime_selection,
    _ready_line,
    main,
)
from copilot_service.config import QualityCalibration
from copilot_service.ipc.credential_pipe import (
    MAX_CREDENTIAL_ENVELOPE_BYTES,
    CredentialEnvelopeError,
    CredentialVault,
    read_credential_envelope,
)


@contextmanager
def _os_pipe(value: bytes) -> Iterator[BinaryIO]:
    read_descriptor, write_descriptor = os.pipe()
    try:
        offset = 0
        while offset < len(value):
            offset += os.write(write_descriptor, value[offset:])
    finally:
        os.close(write_descriptor)
    stream = os.fdopen(read_descriptor, "rb", buffering=0)
    try:
        yield stream
    finally:
        if not stream.closed:
            stream.close()


def _envelope(value: object) -> bytes:
    payload = json.dumps(value, separators=(",", ":")).encode()
    return struct.pack(">I", len(payload)) + payload


def _raw_envelope(payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + payload


def test_reads_one_exact_envelope_into_redacted_memory_vault(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seeded_secret = "sk-seeded-secret-never-print"
    vault = CredentialVault()

    with _os_pipe(_envelope({"provider_id": "deepseek", "api_key": seeded_secret})) as pipe:
        assert read_credential_envelope(pipe, vault) is True
        assert pipe.closed

    assert vault.provider_ids == ("deepseek",)
    assert vault.get("deepseek") == seeded_secret
    assert seeded_secret not in repr(vault)
    captured = capsys.readouterr()
    assert seeded_secret not in captured.out
    assert seeded_secret not in captured.err


def test_zero_length_envelope_clears_vault_and_closes_pipe() -> None:
    vault = CredentialVault()
    vault.install("deepseek", "previous")

    with _os_pipe(struct.pack(">I", 0)) as pipe:
        assert read_credential_envelope(pipe, vault) is False
        assert pipe.closed

    assert vault.provider_ids == ()


@pytest.mark.parametrize(
    "wire",
    [
        b"\x00\x00",
        struct.pack(">I", 10) + b"{}",
        struct.pack(">I", MAX_CREDENTIAL_ENVELOPE_BYTES + 1),
        _envelope({"provider_id": "deepseek", "api_key": "secret", "extra": True}),
        _raw_envelope(
            b'{"provider_id":"deepseek","api_key":"first","api_key":"second"}'
        ),
        _envelope({"provider_id": "deep seek", "api_key": "secret"}),
        struct.pack(">I", 2) + b"\xff\xff",
    ],
    ids=[
        "partial-length",
        "partial-payload",
        "oversized",
        "extra-field",
        "duplicate-field",
        "provider",
        "utf8",
    ],
)
def test_invalid_envelopes_fail_closed_without_echoing_bytes(
    wire: bytes,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seeded_secret = "sk-seeded-secret-never-print"
    vault = CredentialVault()
    vault.install("deepseek", seeded_secret)

    with _os_pipe(wire) as pipe, pytest.raises(CredentialEnvelopeError):
        read_credential_envelope(pipe, vault)

    assert vault.provider_ids == ()
    captured = capsys.readouterr()
    assert seeded_secret not in captured.out
    assert seeded_secret not in captured.err


def test_startup_failure_after_credential_read_never_echoes_secret(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seeded_secret = "sk-seeded-secret-never-print"
    monkeypatch.setenv("AI_MEETING_COPILOT_SESSION_TOKEN", "ephemeral-token")
    stdin = BytesIO(
        _envelope({"provider_id": "deepseek", "api_key": seeded_secret})
    )
    stdout = StringIO()
    metrics = tmp_path / "metrics.jsonl"

    result = main(
        [
            "--credential-stdin",
            "--runtime-profile",
            str(tmp_path / "missing-profile.json"),
        ],
        stdin=stdin,
        stdout=stdout,
        metrics_path=metrics,
    )

    assert result == 2
    assert stdout.getvalue() == ""
    captured = capsys.readouterr()
    combined = stdout.getvalue() + captured.out + captured.err + metrics.read_text()
    assert seeded_secret not in combined


def test_stdout_ready_line_has_an_exact_nonsecret_field_whitelist() -> None:
    value = json.loads(_ready_line(54321, "provisional_unvalidated"))

    assert value == {
        "type": "ready",
        "port": 54321,
        "protocol_version": 1,
        "runtime_validation_status": "provisional_unvalidated",
        "service_process_id": os.getpid(),
    }


@pytest.mark.parametrize(
    ("debug_source", "expected_require_final"),
    [(object(), False), (None, True)],
    ids=["debug-provisional", "release-final"],
)
def test_application_factory_binds_calibration_status_to_runtime_mode(
    debug_source: object | None,
    expected_require_final: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calibration = QualityCalibration(
        schema_version=1,
        validation_status=(
            "provisional_unvalidated" if debug_source is not None else "final_validated"
        ),
        comparator_version="normalized_answer_cosine_v1:model@immutable-revision",
        material_change_threshold=0.91,
    )
    captured: dict[str, object] = {}

    def load_calibration(_path: Path, *, require_final: bool) -> QualityCalibration:
        captured["require_final"] = require_final
        return calibration

    def make_runtime(*args: object, **kwargs: object) -> object:
        captured["runtime_args"] = args
        captured["runtime_kwargs"] = kwargs
        return object()

    monkeypatch.setattr(bootstrap, "load_quality_calibration", load_calibration)
    monkeypatch.setattr(bootstrap, "RuntimeManager", make_runtime)
    monkeypatch.setattr(bootstrap, "SelectedRuntimeComponentFactory", lambda: object())
    monkeypatch.setattr(
        bootstrap,
        "DebugSourceRuntimeComponentFactory",
        lambda _selection: object(),
    )
    selection = ServiceRuntimeSelection(
        profile=object(),  # type: ignore[arg-type]
        validation_status=(
            "provisional_unvalidated" if debug_source is not None else "final_validated"
        ),
        debug_source=debug_source,  # type: ignore[arg-type]
    )

    bootstrap._default_application_factory(
        selection,
        CredentialVault(),
        object(),  # type: ignore[arg-type]
    )

    assert captured["require_final"] is expected_require_final
    kwargs = captured["runtime_kwargs"]
    assert isinstance(kwargs, dict)
    assert kwargs["quality_calibration"] is calibration
    assert kwargs["require_final_quality_calibration"] is expected_require_final


def test_packaged_process_rejects_debug_source_profile_before_reading_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("copilot_service.bootstrap.sys._MEIPASS", str(tmp_path), raising=False)

    with pytest.raises(BootstrapError, match="debug_source_profile_packaged"):
        _load_service_runtime_selection(
            runtime_profile_path=tmp_path / "missing-final.json",
            debug_source_profile_path=tmp_path / "missing-debug.json",
        )


def test_debug_source_profile_does_not_fallback_to_formal_profile(tmp_path: Path) -> None:
    with pytest.raises(Exception):
        _load_service_runtime_selection(
            runtime_profile_path=tmp_path / "would-have-been-final.json",
            debug_source_profile_path=tmp_path / "missing-debug.json",
        )
