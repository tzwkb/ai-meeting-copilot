from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess


def _repository_root() -> Path:
    return next(
        parent
        for parent in Path(__file__).resolve().parents
        if (parent / "bin" / "copilot").is_file()
    )


REPOSITORY_ROOT = _repository_root()
LAUNCHER = REPOSITORY_ROOT / "bin" / "copilot"


def _write_command(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def _app_bundle(directory: Path) -> Path:
    app = directory / "MeetingCopilot-Debug.app"
    executable = app / "Contents" / "MacOS" / "MeetingCopilot"
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o755)
    return app


def _launcher_environment(tmp_path: Path, app: Path) -> tuple[dict[str, str], Path]:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    log = tmp_path / "commands.log"
    _write_command(fake_bin, "launchctl", 'printf "launchctl %s\\n" "$*" >> "$FAKE_COMMAND_LOG"')
    _write_command(fake_bin, "open", 'printf "open %s\\n" "$*" >> "$FAKE_COMMAND_LOG"')
    _write_command(fake_bin, "pgrep", 'printf "4321\\n"')
    environment = os.environ.copy()
    environment.update(
        {
            "PATH": f"{fake_bin}:{environment['PATH']}",
            "FAKE_COMMAND_LOG": str(log),
            "AI_MEETING_COPILOT_APP_PATH": str(app),
        }
    )
    return environment, log


def test_start_opens_the_native_app_without_killing_it(tmp_path: Path) -> None:
    app = _app_bundle(tmp_path)
    environment, log = _launcher_environment(tmp_path, app)

    result = subprocess.run(
        [str(LAUNCHER), "start"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    calls = log.read_text(encoding="utf-8")
    assert f"open {app}" in calls
    assert "launchctl" not in calls
    assert "launchctl" not in LAUNCHER.read_text(encoding="utf-8")
    assert "killall" not in LAUNCHER.read_text(encoding="utf-8")


def test_status_json_reports_process_and_canonical_paths(tmp_path: Path) -> None:
    app = _app_bundle(tmp_path)
    environment, _ = _launcher_environment(tmp_path, app)

    result = subprocess.run(
        [str(LAUNCHER), "status", "--json"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["repository_root"] == str(REPOSITORY_ROOT)
    assert payload["app_path"] == str(app)
    assert payload["app_installed"] is True
    assert payload["app_running"] is True
    assert payload["knowledge_root"] == str(REPOSITORY_ROOT / "我的知识库")
    assert payload["output_root"] == str(REPOSITORY_ROOT / "会议纪要")


def test_command_file_delegates_without_restart_logic() -> None:
    command_file = REPOSITORY_ROOT / "启动会议助手.command"
    source = command_file.read_text(encoding="utf-8")

    assert "bin/copilot" in source
    assert "killall" not in source
    assert "sleep" not in source
