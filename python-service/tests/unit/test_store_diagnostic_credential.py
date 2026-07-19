from __future__ import annotations

import importlib.util
import io
import os
from pathlib import Path
import stat
from types import ModuleType

import pytest


SCRIPT = (
    Path(__file__).resolve().parents[3]
    / "scripts"
    / "dev"
    / "store-diagnostic-credential.py"
)


def load_provisioner() -> ModuleType:
    spec = importlib.util.spec_from_file_location("store_diagnostic_credential", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_store_credential_writes_private_atomic_file(tmp_path: Path) -> None:
    provisioner = load_provisioner()
    target = tmp_path / "Credentials" / "deepseek.key"

    provisioner.store_credential(io.BytesIO(b"sk-seeded\n"), target=target)

    assert target.read_bytes() == b"sk-seeded"
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_store_credential_clean_install_creates_both_private_directories(
    tmp_path: Path,
) -> None:
    provisioner = load_provisioner()
    container = tmp_path / "AI-Meeting-Copilot"
    target = container / "Credentials" / "deepseek.key"

    provisioner.store_credential(io.BytesIO(b"sk-seeded\r\n"), target=target)

    assert target.read_bytes() == b"sk-seeded"
    assert stat.S_IMODE(container.stat().st_mode) == 0o700
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_clean_install_forces_private_directories_under_restrictive_umask(
    tmp_path: Path,
) -> None:
    provisioner = load_provisioner()
    container = tmp_path / "AI-Meeting-Copilot"
    target = container / "Credentials" / "deepseek.key"
    previous_umask = os.umask(0o777)
    try:
        provisioner.store_credential(io.BytesIO(b"sk-seeded"), target=target)
    finally:
        os.umask(previous_umask)

    assert target.read_bytes() == b"sk-seeded"
    assert stat.S_IMODE(container.stat().st_mode) == 0o700
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"sk-first\nsk-second",
        b"sk-seeded\rinside",
        b"sk-seeded\x00inside",
        b" sk-seeded",
        b"sk-seeded ",
        b"sk-seeded\t",
        b"\xff",
        b"x" * (16 * 1024 + 1),
    ],
    ids=[
        "empty",
        "two-line",
        "carriage-return",
        "nul",
        "leading-whitespace",
        "trailing-space",
        "trailing-tab",
        "invalid-utf8",
        "oversized",
    ],
)
def test_store_credential_rejects_invalid_input(
    tmp_path: Path,
    payload: bytes,
) -> None:
    provisioner = load_provisioner()
    target = tmp_path / "Credentials" / "deepseek.key"

    with pytest.raises(
        provisioner.CredentialProvisionError,
        match="^credential_input_invalid$",
    ):
        provisioner.store_credential(io.BytesIO(payload), target=target)

    assert not target.exists()


@pytest.mark.parametrize("component", ["container", "credentials"])
def test_store_credential_rejects_symlinked_directory_component(
    tmp_path: Path,
    component: str,
) -> None:
    provisioner = load_provisioner()
    target = tmp_path / "AI-Meeting-Copilot" / "Credentials" / "deepseek.key"
    actual = tmp_path / "actual"
    actual.mkdir()
    if component == "container":
        target.parent.parent.symlink_to(actual, target_is_directory=True)
    else:
        target.parent.parent.mkdir()
        target.parent.parent.chmod(0o700)
        target.parent.symlink_to(actual, target_is_directory=True)

    with pytest.raises(
        provisioner.CredentialProvisionError,
        match="^credential_target_unsafe$",
    ):
        provisioner.store_credential(io.BytesIO(b"sk-seeded"), target=target)

    assert not (actual / "deepseek.key").exists()


@pytest.mark.parametrize("unsafe_kind", ["mode", "symlink", "directory", "hardlink"])
def test_store_credential_rejects_unsafe_existing_target(
    tmp_path: Path,
    unsafe_kind: str,
) -> None:
    provisioner = load_provisioner()
    target = tmp_path / "Credentials" / "deepseek.key"
    target.parent.mkdir()
    target.parent.chmod(0o700)
    if unsafe_kind == "directory":
        target.mkdir()
    else:
        target.write_bytes(b"existing")
        target.chmod(0o600)
        if unsafe_kind == "mode":
            target.chmod(0o644)
        elif unsafe_kind == "symlink":
            actual = tmp_path / "actual-target"
            target.replace(actual)
            target.symlink_to(actual)
        else:
            os.link(target, tmp_path / "target-hardlink")

    with pytest.raises(
        provisioner.CredentialProvisionError,
        match="^credential_target_unsafe$",
    ):
        provisioner.store_credential(io.BytesIO(b"sk-seeded"), target=target)


def test_store_credential_rejects_existing_target_owned_by_another_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provisioner = load_provisioner()
    target = tmp_path / "Credentials" / "deepseek.key"
    target.parent.mkdir()
    target.parent.chmod(0o700)
    target.write_bytes(b"existing")
    target.chmod(0o600)
    original_lstat = provisioner.os.lstat

    def lstat_with_wrong_target_owner(path: os.PathLike[str] | str) -> os.stat_result:
        metadata = original_lstat(path)
        if Path(path) == target:
            values = list(metadata)
            values[4] = os.geteuid() + 1
            return os.stat_result(values)
        return metadata

    monkeypatch.setattr(provisioner.os, "lstat", lstat_with_wrong_target_owner)

    with pytest.raises(
        provisioner.CredentialProvisionError,
        match="^credential_target_unsafe$",
    ):
        provisioner.store_credential(io.BytesIO(b"sk-seeded"), target=target)


def test_store_credential_rejects_blind_recursive_parent_creation(tmp_path: Path) -> None:
    provisioner = load_provisioner()
    target = tmp_path / "missing" / "nested" / "Credentials" / "deepseek.key"

    with pytest.raises(
        provisioner.CredentialProvisionError,
        match="^credential_target_unsafe$",
    ):
        provisioner.store_credential(io.BytesIO(b"sk-seeded"), target=target)

    assert not (tmp_path / "missing").exists()


def test_atomic_write_retries_interrupted_and_short_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provisioner = load_provisioner()
    target = tmp_path / "Credentials" / "deepseek.key"
    real_write = provisioner.os.write
    interrupted = True

    def interrupted_short_write(descriptor: int, data: bytes) -> int:
        nonlocal interrupted
        if interrupted:
            interrupted = False
            raise InterruptedError
        return real_write(descriptor, data[:2])

    monkeypatch.setattr(provisioner.os, "write", interrupted_short_write)

    provisioner.store_credential(io.BytesIO(b"sk-seeded"), target=target)

    assert target.read_bytes() == b"sk-seeded"


def test_atomic_write_forces_exact_private_mode_under_restrictive_umask(
    tmp_path: Path,
) -> None:
    provisioner = load_provisioner()
    target = tmp_path / "Credentials" / "deepseek.key"
    target.parent.mkdir()
    target.parent.chmod(0o700)
    previous_umask = os.umask(0o777)
    try:
        provisioner.store_credential(io.BytesIO(b"sk-seeded"), target=target)
    finally:
        os.umask(previous_umask)

    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_atomic_write_removes_unfinished_temporary_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provisioner = load_provisioner()
    target = tmp_path / "Credentials" / "deepseek.key"
    monkeypatch.setattr(
        provisioner.os,
        "replace",
        lambda *args: (_ for _ in ()).throw(OSError("replace failed")),
    )

    with pytest.raises(provisioner.CredentialProvisionError):
        provisioner.store_credential(io.BytesIO(b"sk-seeded"), target=target)

    assert list(target.parent.iterdir()) == []


class _BinaryStdin:
    def __init__(self, value: bytes) -> None:
        self.buffer = io.BytesIO(value)


def test_main_reads_only_stdin_and_prints_fixed_status_and_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    provisioner = load_provisioner()
    target = tmp_path / "Credentials" / "deepseek.key"
    monkeypatch.setattr(provisioner, "DEFAULT_PATH", target)
    monkeypatch.setattr(provisioner.sys, "stdin", _BinaryStdin(b"sk-do-not-echo\n"))

    assert provisioner.main() == 0

    captured = capsys.readouterr()
    assert captured.out == f"credential_saved\n{target}\n"
    assert captured.err == ""
    assert "sk-do-not-echo" not in captured.out
    assert not hasattr(provisioner, "_parser")


def test_main_failure_output_never_contains_credential(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    provisioner = load_provisioner()
    target = tmp_path / "Credentials" / "deepseek.key"
    secret = b"sk-do-not-echo\x00"
    monkeypatch.setattr(provisioner, "DEFAULT_PATH", target)
    monkeypatch.setattr(provisioner.sys, "stdin", _BinaryStdin(secret))

    assert provisioner.main() == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "credential_store_failed\n"
    assert secret.decode("utf-8", errors="ignore") not in captured.out + captured.err
