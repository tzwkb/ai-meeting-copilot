from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import ModuleType
from typing import Any

import pytest


REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPOSITORY_ROOT / "scripts" / "dev" / "stage-local-debug-runtime.py"
EDITABLE_PTH = "_editable_impl_ai_meeting_copilot_service.pth"
DIST_INFO = "ai_meeting_copilot_service-0.1.0.dist-info"


def load_stager() -> ModuleType:
    spec = importlib.util.spec_from_file_location("stage_local_debug_runtime", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def file_entry(root: Path, relative: str, content: bytes) -> dict[str, object]:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return {"path": relative, "size": len(content), "sha256": sha256(path)}


def make_repository(root: Path) -> None:
    python = root / "python-service/.venv/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(Path(sys.executable).resolve())

    site_packages = root / "python-service/.venv/lib/python3.12/site-packages"
    site_packages.mkdir(parents=True)
    editable = site_packages / EDITABLE_PTH
    editable.write_text(
        str((root / "python-service/src").resolve()), encoding="utf-8"
    )
    direct_url = site_packages / DIST_INFO / "direct_url.json"
    direct_url.parent.mkdir()
    direct_url.write_text(
        json.dumps(
            {
                "url": (root / "python-service").resolve().as_uri(),
                "dir_info": {"editable": True},
            }
        ),
        encoding="utf-8",
    )

    package = root / "python-service/src/copilot_service"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(
        "api_key = None\n", encoding="utf-8"
    )
    (package / "config.py").write_text(
        """from pathlib import Path
import sys


def load_debug_runtime_profile(path, *, project_root):
    root = Path(project_root)
    assert Path(sys.path[0]) == root / "python-service/src"
    assert Path(path) == root / "config/debug-runtime-profile.json"
    return {"root": root}


def load_quality_calibration(path, *, require_final):
    root = Path(path).parents[1]
    assert Path(sys.path[0]) == root / "python-service/src"
    assert Path(path) == root / "packaging/adaptive-quality-calibration.json"
    assert require_final is False
    return {"status": "provisional"}
""",
        encoding="utf-8",
    )
    (package / "debug_runtime.py").write_text(
        """from pathlib import Path
import sys


def verify_debug_source_artifacts(selection):
    root = selection["root"]
    assert Path(sys.path[0]) == root / "python-service/src"
    return (), ()
""",
        encoding="utf-8",
    )
    cache = package / "__pycache__"
    cache.mkdir()
    (cache / "config.cpython-312.pyc").write_bytes(b"compiled")
    (package / "ignored.pyc").write_bytes(b"compiled")
    (package / "ignored.pyo").write_bytes(b"optimized")
    (root / "python-service/src/not-copied.py").write_text(
        "SHOULD_NOT_COPY = True\n", encoding="utf-8"
    )

    manifest_paths = {
        "asr_model_manifest": "artifacts/asr/model/artifact-manifest.json",
        "asr_runtime_manifest": "artifacts/asr/runtime/artifact-manifest.json",
        "embedding_model_manifest": "artifacts/embedding/e5/artifact-manifest.json",
    }
    asr_model = root / "artifacts/asr/model"
    asr_model_manifest = {
        "schema_version": 1,
        "artifact": {
            "files": [
                file_entry(
                    asr_model / "extracted",
                    "whisper-model/weights.bin",
                    b"weights",
                )
            ]
        },
    }
    asr_runtime = root / "artifacts/asr/runtime"
    asr_runtime_manifest = {
        "schema_version": 1,
        "artifact": {
            "files": [
                file_entry(
                    asr_runtime / "extracted",
                    "whisper-runtime/runtime.dylib",
                    b"runtime",
                )
            ]
        },
    }
    embedding = root / "artifacts/embedding/e5"
    embedding_manifest = {
        "schema_version": 1,
        "files": [
            file_entry(embedding / "files", "model.onnx", b"embedding"),
            file_entry(embedding / "files", "tokenizer.json", b"tokenizer"),
        ],
    }
    manifests = {
        "asr_model_manifest": asr_model_manifest,
        "asr_runtime_manifest": asr_runtime_manifest,
        "embedding_model_manifest": embedding_manifest,
    }
    for key, relative in manifest_paths.items():
        manifest = root / relative
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps(manifests[key]), encoding="utf-8")

    (asr_model / "distribution.zip").write_bytes(b"do-not-copy")
    (asr_model / "extracted/unlisted.bin").write_bytes(b"do-not-copy")
    (asr_runtime / "distribution.zip").write_bytes(b"do-not-copy")
    (asr_runtime / "extracted/unlisted.dylib").write_bytes(b"do-not-copy")
    (embedding / "model-data.zip").write_bytes(b"do-not-copy")
    (embedding / "files/unlisted.txt").write_bytes(b"do-not-copy")

    profile = root / "config/debug-runtime-profile.json"
    profile.parent.mkdir(parents=True)
    profile.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "artifacts": {
                    name: {"path": path, "sha256": sha256(root / path)}
                    for name, path in manifest_paths.items()
                },
            }
        ),
        encoding="utf-8",
    )
    (root / "config/debug-runtime-profile.schema.json").write_text(
        '{"type": "object"}\n', encoding="utf-8"
    )
    (root / "config/not-copied.json").write_text("{}\n", encoding="utf-8")
    calibration = root / "packaging/adaptive-quality-calibration.json"
    calibration.parent.mkdir(parents=True)
    calibration.write_text('{"schema_version": 1}\n', encoding="utf-8")
    (root / "packaging/not-copied.json").write_text("{}\n", encoding="utf-8")
    unused = root / "artifacts/unused/secret.bin"
    unused.parent.mkdir(parents=True)
    unused.write_bytes(b"unused")
    (root / "README.md").write_text("not copied\n", encoding="utf-8")


def update_manifest_hash(repository: Path, key: str) -> None:
    profile_path = repository / "config/debug-runtime-profile.json"
    profile = json.loads(profile_path.read_text(encoding="utf-8"))
    entry = profile["artifacts"][key]
    entry["sha256"] = sha256(repository / entry["path"])
    profile_path.write_text(json.dumps(profile), encoding="utf-8")


def manifest_document(repository: Path, key: str) -> tuple[Path, dict[str, Any]]:
    profile = json.loads(
        (repository / "config/debug-runtime-profile.json").read_text(
            encoding="utf-8"
        )
    )
    path = repository / profile["artifacts"][key]["path"]
    return path, json.loads(path.read_text(encoding="utf-8"))


def replace_manifest_payload(
    repository: Path,
    key: str,
    content: bytes,
    *,
    index: int = 0,
) -> Path:
    manifest_path, manifest = manifest_document(repository, key)
    artifact = manifest if key == "embedding_model_manifest" else manifest["artifact"]
    entry = artifact["files"][index]
    payload_root = manifest_path.parent / (
        "files" if key == "embedding_model_manifest" else "extracted"
    )
    payload = payload_root / str(entry["path"])
    payload.write_bytes(content)
    entry["size"] = len(content)
    entry["sha256"] = sha256(payload)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    update_manifest_hash(repository, key)
    return payload


def run_stager(
    repository_root: Path,
    destination: Path,
    backup_root: Path,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(SCRIPT),
            "--repository-root",
            str(repository_root),
            "--destination",
            str(destination),
            "--backup-root",
            str(backup_root),
        ],
        check=False,
        capture_output=True,
        text=True,
    )


def staged_files(root: Path) -> set[str]:
    return {
        str(path.relative_to(root))
        for path in root.rglob("*")
        if path.is_file() or path.is_symlink()
    }


def noop_probe(stage: Path) -> None:
    del stage


def fake_swap(first: Path, second: Path) -> None:
    temporary = first.parent / ".test-swap"
    os.replace(first, temporary)
    os.replace(second, first)
    os.replace(temporary, second)


def test_stages_only_manifest_declared_runtime_and_rewrites_editable_metadata(
    tmp_path: Path,
) -> None:
    repository = tmp_path / "repository"
    make_repository(repository)
    destination = tmp_path / "Application Support/AI-Meeting-Copilot/DebugRuntime"
    destination.parent.mkdir(parents=True)
    backup_root = tmp_path / "backups"

    result = run_stager(repository, destination, backup_root)

    assert result.returncode == 0
    assert result.stderr == ""
    assert json.loads(result.stdout) == {
        "backup": None,
        "destination": str(destination),
    }
    assert staged_files(destination) == {
        "python-service/.venv/bin/python",
        f"python-service/.venv/lib/python3.12/site-packages/{EDITABLE_PTH}",
        (
            "python-service/.venv/lib/python3.12/site-packages/"
            f"{DIST_INFO}/direct_url.json"
        ),
        "python-service/src/copilot_service/__init__.py",
        "python-service/src/copilot_service/config.py",
        "python-service/src/copilot_service/debug_runtime.py",
        "config/debug-runtime-profile.json",
        "config/debug-runtime-profile.schema.json",
        "packaging/adaptive-quality-calibration.json",
        "artifacts/asr/model/artifact-manifest.json",
        "artifacts/asr/model/extracted/whisper-model/weights.bin",
        "artifacts/asr/runtime/artifact-manifest.json",
        "artifacts/asr/runtime/extracted/whisper-runtime/runtime.dylib",
        "artifacts/embedding/e5/artifact-manifest.json",
        "artifacts/embedding/e5/files/model.onnx",
        "artifacts/embedding/e5/files/tokenizer.json",
    }
    staged_python = destination / "python-service/.venv/bin/python"
    assert staged_python.is_symlink()
    assert os.readlink(staged_python) == str(Path(sys.executable).resolve())
    staged_pth = next(destination.rglob(EDITABLE_PTH))
    assert staged_pth.read_text(encoding="utf-8").strip() == str(
        (destination / "python-service/src").resolve()
    )
    staged_direct_url = next(destination.rglob("direct_url.json"))
    assert json.loads(staged_direct_url.read_text(encoding="utf-8")) == {
        "url": (destination / "python-service").resolve().as_uri(),
        "dir_info": {"editable": True},
    }
    repository_bytes = os.fsencode(repository.resolve())
    assert all(
        repository_bytes not in path.read_bytes()
        for path in destination.rglob("*")
        if path.is_file() and not path.is_symlink()
    )


def test_rejects_profile_manifest_hash_mismatch_before_staging(tmp_path: Path) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    profile_path = repository / "config/debug-runtime-profile.json"
    profile = json.loads(profile_path.read_text(encoding="utf-8"))
    profile["artifacts"]["asr_model_manifest"]["sha256"] = "0" * 64
    profile_path.write_text(json.dumps(profile), encoding="utf-8")
    destination = tmp_path / "delivery/DebugRuntime"
    destination.parent.mkdir()

    with pytest.raises(stager.StageError):
        stager.stage_local_debug_runtime(
            repository, destination, tmp_path / "backups", probe_runner=noop_probe
        )

    assert not destination.exists()
    assert list(destination.parent.glob(".DebugRuntime.stage-*")) == []


@pytest.mark.parametrize(
    "case",
    [
        "escape",
        "absolute",
        "backslash",
        "control",
        "size",
        "sha256",
        "symlink",
        "directory",
    ],
)
def test_rejects_unsafe_or_mismatched_manifest_payload(
    tmp_path: Path,
    case: str,
) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    manifest_path, manifest = manifest_document(repository, "asr_model_manifest")
    entry = manifest["artifact"]["files"][0]
    payload = manifest_path.parent / "extracted" / entry["path"]
    if case == "escape":
        entry["path"] = "../outside.bin"
    elif case == "absolute":
        entry["path"] = str((tmp_path / "outside.bin").resolve())
    elif case == "backslash":
        entry["path"] = "whisper-model\\weights.bin"
    elif case == "control":
        controlled = payload.with_name("weights\n.bin")
        payload.rename(controlled)
        entry["path"] = "whisper-model/weights\n.bin"
    elif case == "size":
        entry["size"] += 1
    elif case == "sha256":
        entry["sha256"] = "f" * 64
    elif case == "symlink":
        outside = tmp_path / "outside.bin"
        outside.write_bytes(payload.read_bytes())
        payload.unlink()
        payload.symlink_to(outside)
    else:
        payload.unlink()
        payload.mkdir()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    update_manifest_hash(repository, "asr_model_manifest")
    destination = tmp_path / "delivery/DebugRuntime"
    destination.parent.mkdir()

    with pytest.raises(stager.StageError):
        stager.stage_local_debug_runtime(
            repository, destination, tmp_path / "backups", probe_runner=noop_probe
        )

    assert not destination.exists()


def test_production_probe_imports_staged_source_before_environment(
    tmp_path: Path,
) -> None:
    stager = load_stager()
    stage = tmp_path / "stage"
    make_repository(stage)

    stager._run_stage_probe(stage)


def test_production_probe_discards_all_child_streams(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stager = load_stager()
    stage = tmp_path / "stage"
    make_repository(stage)
    captured: dict[str, object] = {}

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        captured["command"] = command
        captured.update(kwargs)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(stager.subprocess, "run", fake_run)

    stager._run_stage_probe(stage)

    assert captured["stdin"] is subprocess.DEVNULL
    assert captured["stdout"] is subprocess.DEVNULL
    assert captured["stderr"] is subprocess.DEVNULL
    assert captured["cwd"] == "/"
    assert captured["timeout"] == 30.0
    assert captured["env"] == {
        "LANG": "C",
        "LC_ALL": "C",
        "PATH": "/usr/bin:/bin",
        "PYTHONHASHSEED": "0",
    }
    command = captured["command"]
    assert isinstance(command, list)
    assert command[:3] == [
        str(stage / "python-service/.venv/bin/python"),
        "-I",
        "-B",
    ]


def test_failed_probe_preserves_old_runtime_and_unknown_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    destination = tmp_path / "delivery/DebugRuntime"
    destination.mkdir(parents=True)
    previous = destination / "previous-runtime.txt"
    previous.write_text("previous\n", encoding="utf-8")
    unknown_stage = destination.parent / ".DebugRuntime.stage-do-not-delete"
    unknown_stage.mkdir()
    (unknown_stage / "owner.txt").write_text("other\n", encoding="utf-8")
    swap_called = False

    def fail_probe(stage: Path) -> None:
        del stage
        raise stager.StageError

    def forbidden_swap(first: Path, second: Path) -> None:
        del first, second
        nonlocal swap_called
        swap_called = True

    monkeypatch.setattr(stager, "_atomic_swap_directories", forbidden_swap)

    with pytest.raises(stager.StageError):
        stager.stage_local_debug_runtime(
            repository,
            destination,
            tmp_path / "backups",
            probe_runner=fail_probe,
        )

    assert previous.read_text(encoding="utf-8") == "previous\n"
    assert not swap_called
    assert (unknown_stage / "owner.txt").read_text(encoding="utf-8") == "other\n"
    assert list(destination.parent.glob(".DebugRuntime.stage-*")) == [unknown_stage]


def test_probe_failure_cli_is_content_free_and_discards_probe_output(
    tmp_path: Path,
) -> None:
    repository = tmp_path / "repository"
    make_repository(repository)
    staged_python = repository / "python-service/.venv/bin/python"
    staged_python.unlink()
    staged_python.write_text(
        "#!/bin/sh\necho PROBE_PRIVATE_DATA\necho PROBE_PRIVATE_DATA >&2\nexit 7\n",
        encoding="utf-8",
    )
    staged_python.chmod(0o755)
    destination = tmp_path / "delivery/DebugRuntime"
    destination.mkdir(parents=True)
    previous = destination / "previous-runtime.txt"
    previous.write_text("previous\n", encoding="utf-8")

    result = run_stager(repository, destination, tmp_path / "backups")

    assert result.returncode == 2
    assert "user.stage-test" not in result.stdout.splitlines()
    assert result.stderr == "local_debug_runtime_stage_failed\n"
    assert previous.read_text(encoding="utf-8") == "previous\n"


def test_existing_runtime_is_swapped_then_moved_atomically_to_backup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    destination = tmp_path / "delivery/DebugRuntime"
    destination.mkdir(parents=True)
    (destination / "previous-runtime.txt").write_text("previous\n", encoding="utf-8")
    backup_root = tmp_path / "backups"
    monkeypatch.setattr(stager, "_atomic_swap_directories", fake_swap)

    installed, backup = stager.stage_local_debug_runtime(
        repository, destination, backup_root, probe_runner=noop_probe
    )

    assert installed == destination
    assert backup is not None and backup.parent == backup_root
    assert (backup / "previous-runtime.txt").read_text(encoding="utf-8") == "previous\n"
    assert not (destination / "previous-runtime.txt").exists()
    assert (destination / "config/debug-runtime-profile.json").is_file()


def test_failed_atomic_swap_leaves_existing_runtime_in_place(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    destination = tmp_path / "delivery/DebugRuntime"
    destination.mkdir(parents=True)
    previous = destination / "previous-runtime.txt"
    previous.write_text("previous\n", encoding="utf-8")
    backup_root = tmp_path / "backups"

    def fail_swap(first: Path, second: Path) -> None:
        del first, second
        raise OSError("injected swap failure")

    monkeypatch.setattr(stager, "_atomic_swap_directories", fail_swap)

    with pytest.raises(OSError, match="injected swap failure"):
        stager.stage_local_debug_runtime(
            repository, destination, backup_root, probe_runner=noop_probe
    )

    assert previous.read_text(encoding="utf-8") == "previous\n"
    recoverable = list(backup_root.iterdir())
    assert len(recoverable) == 1
    assert (recoverable[0] / "config/debug-runtime-profile.json").is_file()
    assert list(destination.parent.glob(".DebugRuntime.stage-*")) == []


def test_new_install_uses_os_replace_without_directory_swap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    destination = tmp_path / "delivery/DebugRuntime"
    destination.parent.mkdir()
    real_replace = stager.os.replace
    replacements: list[tuple[Path, Path]] = []

    def record_replace(source: os.PathLike[str], target: os.PathLike[str]) -> None:
        replacements.append((Path(source), Path(target)))
        real_replace(source, target)

    def forbidden_swap(first: Path, second: Path) -> None:
        del first, second
        raise AssertionError("new install must not swap")

    monkeypatch.setattr(stager.os, "replace", record_replace)
    monkeypatch.setattr(stager, "_atomic_swap_directories", forbidden_swap)

    stager.stage_local_debug_runtime(
        repository, destination, tmp_path / "backups", probe_runner=noop_probe
    )

    assert len(replacements) == 1
    assert replacements[0][0].name.startswith(".DebugRuntime.stage-")
    assert replacements[0][1] == destination


def test_atomic_swap_uses_macos_renamex_np_with_rename_swap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stager = load_stager()
    calls: list[tuple[bytes, bytes, int]] = []

    class RenameX:
        argtypes: object = None
        restype: object = None

        def __call__(self, first: bytes, second: bytes, flags: int) -> int:
            calls.append((first, second, flags))
            return 0

    class Library:
        renamex_np = RenameX()

    monkeypatch.setattr(stager.sys, "platform", "darwin")
    monkeypatch.setattr(stager.ctypes, "CDLL", lambda *args, **kwargs: Library())
    first = tmp_path / "first"
    second = tmp_path / "second"

    stager._atomic_swap_directories(first, second)

    assert calls == [(os.fsencode(first), os.fsencode(second), 0x00000002)]


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS renamex_np contract")
def test_atomic_swap_exchanges_two_real_macos_directories(tmp_path: Path) -> None:
    stager = load_stager()
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "first.txt").write_text("first\n", encoding="utf-8")
    (second / "second.txt").write_text("second\n", encoding="utf-8")

    stager._atomic_swap_directories(first, second)

    assert (first / "second.txt").read_text(encoding="utf-8") == "second\n"
    assert (second / "first.txt").read_text(encoding="utf-8") == "first\n"


def test_atomic_swap_fails_closed_off_macos(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stager = load_stager()
    monkeypatch.setattr(stager.sys, "platform", "linux")

    with pytest.raises(OSError):
        stager._atomic_swap_directories(tmp_path / "first", tmp_path / "second")


def test_nonblocking_lock_failure_does_not_touch_destination(
    tmp_path: Path,
) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    destination = tmp_path / "delivery/DebugRuntime"
    destination.mkdir(parents=True)
    previous = destination / "previous-runtime.txt"
    previous.write_text("previous\n", encoding="utf-8")
    lock_path = destination.parent / ".DebugRuntime.stage.lock"
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    probe_calls: list[Path] = []
    try:
        with pytest.raises(stager.StageError):
            stager.stage_local_debug_runtime(
                repository,
                destination,
                tmp_path / "backups",
                probe_runner=probe_calls.append,
            )
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)

    assert previous.read_text(encoding="utf-8") == "previous\n"
    assert probe_calls == []
    assert list(destination.parent.glob(".DebugRuntime.stage-*")) == []


def test_repository_absolute_path_bytes_abort_before_probe(tmp_path: Path) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    (repository / "python-service/src/copilot_service/leak.txt").write_text(
        str(repository.resolve()), encoding="utf-8"
    )
    destination = tmp_path / "delivery/DebugRuntime"
    destination.parent.mkdir()
    probes: list[Path] = []

    with pytest.raises(stager.StageError):
        stager.stage_local_debug_runtime(
            repository,
            destination,
            tmp_path / "backups",
            probe_runner=probes.append,
        )

    assert probes == []
    assert not destination.exists()


@pytest.mark.parametrize(
    "secret",
    [
        "sk-1234567890abcdefghijklmnopqrstuvwxyzABCD",
        "ghp_12345678901234567890",
        "glpat-12345678901234567890",
        "AKIA1234567890123456",
        "-----BEGIN PRIVATE KEY-----",
        "AMC_RAW_PCM_CANARY_BLOCKED",
        "AMC_TRANSCRIPT_CANARY_BLOCKED",
        "AMC_SUGGESTION_CANARY_BLOCKED",
        "AMC_SOURCE_CANARY_BLOCKED",
    ],
)
def test_non_model_secret_or_canary_aborts_before_probe(
    tmp_path: Path,
    secret: str,
) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    (repository / "python-service/src/copilot_service/leak.txt").write_text(
        secret, encoding="utf-8"
    )
    destination = tmp_path / "delivery/DebugRuntime"
    destination.parent.mkdir()
    probes: list[Path] = []

    with pytest.raises(stager.StageError):
        stager.stage_local_debug_runtime(
            repository,
            destination,
            tmp_path / "backups",
            probe_runner=probes.append,
        )

    assert probes == []
    assert not destination.exists()


def test_legal_api_key_field_name_is_not_treated_as_a_secret(tmp_path: Path) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    destination = tmp_path / "delivery/DebugRuntime"
    destination.parent.mkdir()

    stager.stage_local_debug_runtime(
        repository, destination, tmp_path / "backups", probe_runner=noop_probe
    )

    assert "api_key" in (
        destination / "python-service/src/copilot_service/__init__.py"
    ).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "case",
    [
        "destination_is_repository",
        "destination_inside_repository",
        "destination_contains_repository",
        "backup_is_destination",
        "backup_inside_destination",
        "backup_inside_repository",
    ],
)
def test_rejects_unsafe_repository_destination_backup_relationships(
    tmp_path: Path,
    case: str,
) -> None:
    stager = load_stager()
    repository = tmp_path / "work/repository"
    make_repository(repository)
    destination = tmp_path / "delivery/DebugRuntime"
    destination.parent.mkdir()
    backup_root = tmp_path / "backups"
    if case == "destination_is_repository":
        destination = repository
    elif case == "destination_inside_repository":
        destination = repository / "DebugRuntime"
    elif case == "destination_contains_repository":
        destination = repository.parent
    elif case == "backup_is_destination":
        destination.mkdir()
        backup_root = destination
    elif case == "backup_inside_destination":
        destination.mkdir()
        backup_root = destination / "backups"
    else:
        backup_root = repository / "backups"

    with pytest.raises(stager.StageError):
        stager.stage_local_debug_runtime(
            repository, destination, backup_root, probe_runner=noop_probe
        )

    assert (repository / "config/debug-runtime-profile.json").is_file()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS path alias semantics")
@pytest.mark.parametrize("alias_kind", ["case", "unicode"])
def test_rejects_macos_repository_alias_as_destination_parent(
    tmp_path: Path,
    alias_kind: str,
) -> None:
    stager = load_stager()
    name = "RepositoryCase" if alias_kind == "case" else "R\u00e9pository"
    alias_name = "repositorycase" if alias_kind == "case" else "Re\u0301pository"
    repository = tmp_path / name
    make_repository(repository)
    alias = tmp_path / alias_name
    if not alias.is_dir() or not os.path.samefile(repository, alias):
        pytest.skip("test volume does not expose this macOS alias")

    with pytest.raises(stager.StageError):
        stager.stage_local_debug_runtime(
            repository,
            alias / "DebugRuntime",
            tmp_path / "backups",
            probe_runner=noop_probe,
        )


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS path alias semantics")
def test_rejects_allowed_python_symlink_that_resolves_into_repo_via_case_alias(
    tmp_path: Path,
) -> None:
    stager = load_stager()
    repository = tmp_path / "RepositoryCase"
    make_repository(repository)
    alias = tmp_path / "repositorycase"
    if not alias.is_dir() or not os.path.samefile(repository, alias):
        pytest.skip("test volume is case-sensitive")
    internal_python = repository / "internal-python"
    internal_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    internal_python.chmod(0o755)
    python = repository / "python-service/.venv/bin/python"
    python.unlink()
    python.symlink_to(alias / "internal-python")
    destination = tmp_path / "delivery/DebugRuntime"
    destination.parent.mkdir()

    with pytest.raises(stager.StageError):
        stager.stage_local_debug_runtime(
            repository,
            destination,
            tmp_path / "backups",
            probe_runner=noop_probe,
        )


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS path alias semantics")
def test_rejects_python_symlink_with_repository_intermediate_hop(
    tmp_path: Path,
) -> None:
    stager = load_stager()
    repository = tmp_path / "RepositoryCase"
    make_repository(repository)
    alias = tmp_path / "repositorycase"
    if not alias.is_dir() or not os.path.samefile(repository, alias):
        pytest.skip("test volume is case-sensitive")
    external_python = tmp_path / "external-python"
    external_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    external_python.chmod(0o755)
    intermediate = repository / "interpreter-hop"
    intermediate.symlink_to(external_python)
    python = repository / "python-service/.venv/bin/python"
    python.unlink()
    python.symlink_to(alias / "interpreter-hop")
    destination = tmp_path / "delivery/DebugRuntime"
    destination.parent.mkdir()

    with pytest.raises(stager.StageError):
        stager.stage_local_debug_runtime(
            repository,
            destination,
            tmp_path / "backups",
            probe_runner=noop_probe,
        )

    assert not destination.exists()


def test_replacement_allows_relative_python_symlink_inside_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    (repository / "python-service/.venv/bin/python3").symlink_to("python")
    destination = tmp_path / "delivery/DebugRuntime"
    destination.mkdir(parents=True)
    (destination / "previous-runtime.txt").write_text("previous\n", encoding="utf-8")
    monkeypatch.setattr(stager, "_atomic_swap_directories", fake_swap)

    staged, backup = stager.stage_local_debug_runtime(
        repository,
        destination,
        tmp_path / "backups",
        probe_runner=noop_probe,
    )

    assert staged == destination
    assert backup is not None
    assert os.readlink(destination / "python-service/.venv/bin/python3") == "python"
    assert (backup / "previous-runtime.txt").is_file()


@pytest.mark.parametrize("surface", ["manifest", "asr_runtime"])
def test_scans_non_model_artifact_surfaces_for_sensitive_values(
    tmp_path: Path,
    surface: str,
) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    if surface == "asr_runtime":
        replace_manifest_payload(
            repository,
            "asr_runtime_manifest",
            b"AMC_TRANSCRIPT_CANARY_BLOCKED",
        )
    else:
        manifest_path, manifest = manifest_document(
            repository, "embedding_model_manifest"
        )
        manifest["audit_note"] = "github_pat_123456789012345678901234567890"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        update_manifest_hash(repository, "embedding_model_manifest")
    destination = tmp_path / "delivery/DebugRuntime"
    destination.parent.mkdir()

    with pytest.raises(stager.StageError):
        stager.stage_local_debug_runtime(
            repository,
            destination,
            tmp_path / "backups",
            probe_runner=noop_probe,
        )

    assert not destination.exists()


def test_model_payload_is_exempt_from_sensitive_value_scan(tmp_path: Path) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    replace_manifest_payload(
        repository,
        "asr_model_manifest",
        b"AMC_TRANSCRIPT_CANARY_MODEL_DATA",
    )
    destination = tmp_path / "delivery/DebugRuntime"
    destination.parent.mkdir()

    stager.stage_local_debug_runtime(
        repository, destination, tmp_path / "backups", probe_runner=noop_probe
    )

    assert destination.is_dir()


@pytest.mark.parametrize("mutation", ["payload", "inventory"])
def test_probe_mutation_fails_complete_tree_attestation_and_preserves_old_runtime(
    tmp_path: Path,
    mutation: str,
) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    destination = tmp_path / "delivery/DebugRuntime"
    destination.mkdir(parents=True)
    previous = destination / "previous-runtime.txt"
    previous.write_text("previous\n", encoding="utf-8")

    def mutate(stage: Path) -> None:
        if mutation == "payload":
            (
                stage
                / "artifacts/asr/runtime/extracted/whisper-runtime/runtime.dylib"
            ).write_bytes(b"tampered-after-probe")
        else:
            (stage / "artifacts/asr/runtime/distribution.zip").write_bytes(b"added")

    with pytest.raises(stager.StageError):
        stager.stage_local_debug_runtime(
            repository,
            destination,
            tmp_path / "backups",
            probe_runner=mutate,
        )

    assert previous.read_text(encoding="utf-8") == "previous\n"


@pytest.mark.parametrize("replacement", ["copy", "hardlink"])
def test_probe_same_content_inode_replacement_fails_attestation(
    tmp_path: Path,
    replacement: str,
) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    destination = tmp_path / "delivery/DebugRuntime"
    destination.mkdir(parents=True)
    previous = destination / "previous-runtime.txt"
    previous.write_text("previous\n", encoding="utf-8")

    def mutate(stage: Path) -> None:
        target = stage / "python-service/src/copilot_service/__init__.py"
        external = tmp_path / "same-content.py"
        external.write_bytes(target.read_bytes())
        external.chmod(target.stat().st_mode & 0o777)
        target.unlink()
        if replacement == "hardlink":
            os.link(external, target)
        else:
            os.replace(external, target)

    with pytest.raises(stager.StageError):
        stager.stage_local_debug_runtime(
            repository,
            destination,
            tmp_path / "backups",
            probe_runner=mutate,
        )

    assert previous.read_text(encoding="utf-8") == "previous\n"


def test_probe_cannot_remove_execute_permission_from_external_python(
    tmp_path: Path,
) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    external_python = tmp_path / "external-python"
    external_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    external_python.chmod(0o755)
    python = repository / "python-service/.venv/bin/python"
    python.unlink()
    python.symlink_to(external_python)
    destination = tmp_path / "delivery/DebugRuntime"
    destination.parent.mkdir()

    def mutate(stage: Path) -> None:
        del stage
        external_python.chmod(0o644)

    with pytest.raises(stager.StageError):
        stager.stage_local_debug_runtime(
            repository,
            destination,
            tmp_path / "backups",
            probe_runner=mutate,
        )

    assert not destination.exists()


@pytest.mark.parametrize("target_root", ["destination", "backup"])
def test_rejects_python_symlink_into_renamed_runtime_roots(
    tmp_path: Path,
    target_root: str,
) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    destination = tmp_path / "delivery/DebugRuntime"
    destination.mkdir(parents=True)
    (destination / "previous-runtime.txt").write_text("previous\n", encoding="utf-8")
    backup_root = tmp_path / "backups"
    backup_root.mkdir()
    root = destination if target_root == "destination" else backup_root
    external_python = root / "old-python"
    external_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    external_python.chmod(0o755)
    python = repository / "python-service/.venv/bin/python"
    python.unlink()
    python.symlink_to(external_python)

    with pytest.raises(stager.StageError):
        stager.stage_local_debug_runtime(
            repository,
            destination,
            backup_root,
            probe_runner=noop_probe,
        )

    assert (destination / "previous-runtime.txt").is_file()


@pytest.mark.parametrize("kind", ["external_file", "external_directory", "internal_file"])
def test_rejects_non_allowlisted_or_escaping_source_symlink(
    tmp_path: Path,
    kind: str,
) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    package = repository / "python-service/src/copilot_service"
    link = package / "linked"
    if kind == "external_file":
        outside = tmp_path / "outside.py"
        outside.write_text("VALUE = 1\n", encoding="utf-8")
        link.symlink_to(outside)
    elif kind == "external_directory":
        outside = tmp_path / "outside-package"
        outside.mkdir()
        (outside / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
        link.symlink_to(outside, target_is_directory=True)
    else:
        link.symlink_to("__init__.py")
    destination = tmp_path / "delivery/DebugRuntime"
    destination.parent.mkdir()

    with pytest.raises(stager.StageError):
        stager.stage_local_debug_runtime(
            repository,
            destination,
            tmp_path / "backups",
            probe_runner=noop_probe,
        )

    assert not destination.exists()


def test_probe_timeout_is_content_free_stage_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stager = load_stager()
    stage = tmp_path / "stage"
    make_repository(stage)

    def timeout(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise subprocess.TimeoutExpired(["python"], 30)

    monkeypatch.setattr(stager.subprocess, "run", timeout)

    with pytest.raises(stager.StageError):
        stager._run_stage_probe(stage)


def test_lock_rejects_hardlink_without_chmod_or_touching_destination(
    tmp_path: Path,
) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    destination = tmp_path / "delivery/DebugRuntime"
    destination.mkdir(parents=True)
    previous = destination / "previous-runtime.txt"
    previous.write_text("previous\n", encoding="utf-8")
    target = tmp_path / "shared-lock-target"
    target.write_text("owned elsewhere\n", encoding="utf-8")
    target.chmod(0o640)
    os.link(target, destination.parent / ".DebugRuntime.stage.lock")

    with pytest.raises(stager.StageError):
        stager.stage_local_debug_runtime(
            repository,
            destination,
            tmp_path / "backups",
            probe_runner=noop_probe,
        )

    assert target.stat().st_mode & 0o777 == 0o640
    assert previous.read_text(encoding="utf-8") == "previous\n"


def test_lock_inode_replacement_is_detected_before_swap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    destination = tmp_path / "delivery/DebugRuntime"
    destination.mkdir(parents=True)
    previous = destination / "previous-runtime.txt"
    previous.write_text("previous\n", encoding="utf-8")
    lock_path = destination.parent / ".DebugRuntime.stage.lock"
    swaps: list[tuple[Path, Path]] = []

    def replace_lock(stage: Path) -> None:
        del stage
        lock_path.unlink()
        lock_path.write_text("replacement\n", encoding="utf-8")

    monkeypatch.setattr(
        stager,
        "_atomic_swap_directories",
        lambda first, second: swaps.append((first, second)),
    )

    with pytest.raises(stager.StageError):
        stager.stage_local_debug_runtime(
            repository,
            destination,
            tmp_path / "backups",
            probe_runner=replace_lock,
        )

    assert swaps == []
    assert previous.read_text(encoding="utf-8") == "previous\n"


def test_destination_inode_replacement_is_detected_before_swap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    destination = tmp_path / "delivery/DebugRuntime"
    destination.mkdir(parents=True)
    (destination / "previous-runtime.txt").write_text("previous\n", encoding="utf-8")
    displaced = destination.parent / "displaced-runtime"
    swaps: list[tuple[Path, Path]] = []

    def replace_destination(stage: Path) -> None:
        del stage
        os.replace(destination, displaced)
        destination.mkdir()
        (destination / "intruder.txt").write_text("intruder\n", encoding="utf-8")

    monkeypatch.setattr(
        stager,
        "_atomic_swap_directories",
        lambda first, second: swaps.append((first, second)),
    )

    with pytest.raises(stager.StageError):
        stager.stage_local_debug_runtime(
            repository,
            destination,
            tmp_path / "backups",
            probe_runner=replace_destination,
        )

    assert swaps == []
    assert (destination / "intruder.txt").read_text(encoding="utf-8") == "intruder\n"
    assert (displaced / "previous-runtime.txt").is_file()


def test_stage_root_inode_replacement_is_detected_after_probe(tmp_path: Path) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    destination = tmp_path / "delivery/DebugRuntime"
    destination.parent.mkdir()

    def replace_stage(stage: Path) -> None:
        displaced = stage.with_name(f"{stage.name}.displaced")
        os.replace(stage, displaced)
        stage.mkdir()

    with pytest.raises(stager.StageError):
        stager.stage_local_debug_runtime(
            repository,
            destination,
            tmp_path / "backups",
            probe_runner=replace_stage,
        )

    assert not destination.exists()


def test_swap_that_raises_after_exchange_preserves_old_runtime_at_stage_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    destination = tmp_path / "delivery/DebugRuntime"
    destination.mkdir(parents=True)
    (destination / "previous-runtime.txt").write_text("previous\n", encoding="utf-8")
    backup_root = tmp_path / "backups"

    def swap_then_raise(first: Path, second: Path) -> None:
        fake_swap(first, second)
        raise OSError("injected post-swap failure")

    monkeypatch.setattr(stager, "_atomic_swap_directories", swap_then_raise)

    with pytest.raises(OSError, match="injected post-swap failure"):
        stager.stage_local_debug_runtime(
            repository, destination, backup_root, probe_runner=noop_probe
        )

    recoverable = list(backup_root.iterdir())
    assert len(recoverable) == 1
    assert (recoverable[0] / "previous-runtime.txt").read_text(encoding="utf-8") == (
        "previous\n"
    )


def test_venv_cache_and_non_interpreter_bin_entries_are_excluded(
    tmp_path: Path,
) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    venv = repository / "python-service/.venv"
    cache = venv / "lib/python3.12/site-packages/example/__pycache__"
    cache.mkdir(parents=True)
    (cache / "module.cpython-312.pyc").write_bytes(os.fsencode(repository.resolve()))
    launcher = venv / "bin/example-tool"
    launcher.write_text(
        f"#!{repository.resolve()}/python-service/.venv/bin/python\n",
        encoding="utf-8",
    )
    launcher.chmod(0o755)
    destination = tmp_path / "delivery/DebugRuntime"
    destination.parent.mkdir()

    stager.stage_local_debug_runtime(
        repository, destination, tmp_path / "backups", probe_runner=noop_probe
    )

    assert not (destination / cache.relative_to(repository)).exists()
    installed_launcher = destination / launcher.relative_to(repository)
    assert not installed_launcher.exists()


@pytest.mark.parametrize("field", ["repository", "destination", "backup"])
def test_rejects_control_characters_in_cli_paths(
    tmp_path: Path,
    field: str,
) -> None:
    stager = load_stager()
    repository = tmp_path / ("repository\npoison" if field == "repository" else "repository")
    make_repository(repository)
    destination = tmp_path / "delivery/DebugRuntime"
    destination.parent.mkdir()
    backup_root = tmp_path / "backups"
    if field == "destination":
        destination = destination.with_name("DebugRuntime\rpoison")
    elif field == "backup":
        backup_root = tmp_path / "backups\tpoison"

    with pytest.raises(stager.StageError):
        stager.stage_local_debug_runtime(
            repository, destination, backup_root, probe_runner=noop_probe
        )


def test_scans_relative_entry_names_for_sensitive_values(tmp_path: Path) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    source = (
        repository
        / "python-service/src/copilot_service/AMC_SOURCE_CANARY_FILENAME.py"
    )
    source.write_text("VALUE = 1\n", encoding="utf-8")
    destination = tmp_path / "delivery/DebugRuntime"
    destination.parent.mkdir()

    with pytest.raises(stager.StageError):
        stager.stage_local_debug_runtime(
            repository,
            destination,
            tmp_path / "backups",
            probe_runner=noop_probe,
        )

    assert not destination.exists()


def test_scans_empty_directory_names_for_sensitive_values(tmp_path: Path) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    source = (
        repository
        / "python-service/src/copilot_service/AMC_SOURCE_CANARY_EMPTY_DIR"
    )
    source.mkdir()
    destination = tmp_path / "delivery/DebugRuntime"
    destination.parent.mkdir()

    with pytest.raises(stager.StageError):
        stager.stage_local_debug_runtime(
            repository,
            destination,
            tmp_path / "backups",
            probe_runner=noop_probe,
        )

    assert not destination.exists()


def test_strips_and_rejects_extended_attributes_from_stage(tmp_path: Path) -> None:
    stager = load_stager()
    repository = tmp_path / "repository"
    make_repository(repository)
    source = repository / "python-service/src/copilot_service/xattr_source.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(
        ["/usr/bin/xattr", "-w", "user.stage-test", "secret-metadata", str(source)],
        check=True,
        capture_output=True,
    )
    destination = tmp_path / "delivery/DebugRuntime"
    destination.parent.mkdir()

    stager.stage_local_debug_runtime(
        repository, destination, tmp_path / "backups", probe_runner=noop_probe
    )

    installed = destination / source.relative_to(repository)
    result = subprocess.run(
        ["/usr/bin/xattr", str(installed)],
        check=True,
        capture_output=True,
        text=True,
    )
    assert set(result.stdout.splitlines()) <= {"com.apple.provenance"}
    assert "user.stage-test" not in result.stdout
