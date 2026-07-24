from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal, Never, Protocol, TextIO

from copilot_service.config import (
    DebugRuntimeProfileSelection,
    RuntimeComponentProfile,
    RuntimeConfigurator,
    RuntimeProfile,
    load_quality_calibration,
    load_debug_runtime_profile,
    load_runtime_profile,
)
from copilot_service.ipc.auth import take_session_token_from_environment
from copilot_service.ipc.credential_pipe import CredentialVault, read_credential_envelope
from copilot_service.ipc.gateway import (
    GatewayApplication,
    GatewayServer,
    IPCGateway,
)
from copilot_service.metrics.logger import MetricsLogger
from copilot_service.metrics.schema import MetricRecord
from copilot_service.models.paths import application_support_root, bundled_resource_path
from copilot_service.models.manifest import (
    load_release_manifest,
    validate_release_set,
)
from copilot_service.runtime import RuntimeManager
from copilot_service.runtime_factory import (
    DebugSourceRuntimeComponentFactory,
    SelectedRuntimeComponentFactory,
)


_DEFAULT_PROFILE = bundled_resource_path("runtime-profile.json")
_DEFAULT_QUALITY_CALIBRATION = bundled_resource_path(
    "adaptive-quality-calibration.json"
)
_DEFAULT_METRICS = (
    Path.home()
    / "Library"
    / "Logs"
    / "AI Meeting Copilot"
    / "service-metrics.jsonl"
)
_PARENT_WATCH_INTERVAL_SECONDS = 0.25


class BootstrapError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class ServiceRuntimeSelection:
    profile: RuntimeComponentProfile
    validation_status: Literal["final_validated", "provisional_unvalidated"]
    debug_source: DebugRuntimeProfileSelection | None = None


class ApplicationFactory(Protocol):
    def __call__(
        self,
        selection: ServiceRuntimeSelection,
        credentials: CredentialVault,
        metrics: MetricsLogger,
    ) -> GatewayApplication: ...


class _SafeArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        del message
        raise BootstrapError("invalid_startup_arguments")


def _default_application_factory(
    selection: ServiceRuntimeSelection,
    credentials: CredentialVault,
    metrics: MetricsLogger,
) -> GatewayApplication:
    require_final_calibration = selection.debug_source is None
    quality_calibration = load_quality_calibration(
        _DEFAULT_QUALITY_CALIBRATION,
        require_final=require_final_calibration,
    )
    component_factory = (
        DebugSourceRuntimeComponentFactory(selection.debug_source)
        if selection.debug_source is not None
        else SelectedRuntimeComponentFactory()
    )
    return RuntimeManager(
        selection.profile,
        credentials,
        metrics,
        component_factory=component_factory,
        quality_calibration=quality_calibration,
        require_final_quality_calibration=require_final_calibration,
    )


def _ready_line(
    port: int,
    validation_status: Literal["final_validated", "provisional_unvalidated"] = (
        "final_validated"
    ),
) -> str:
    return json.dumps(
        {
            "type": "ready",
            "port": port,
            "protocol_version": 1,
            "runtime_validation_status": validation_status,
            "service_process_id": os.getpid(),
        },
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )


def _load_service_runtime_profile(path: Path) -> RuntimeProfile:
    if not getattr(sys, "_MEIPASS", None):
        return load_runtime_profile(path)
    profile = load_runtime_profile(
        path,
        verify_project_provenance=False,
        validate_schema=False,
    )
    validate_release_set(
        runtime_manifest=load_release_manifest(
            bundled_resource_path("runtime-artifacts.lock.json"),
            expected_type="runtime_code",
        ),
        model_manifest=load_release_manifest(
            bundled_resource_path("model-assets.lock.json"),
            expected_type="model_data",
        ),
        source_manifest=load_release_manifest(
            bundled_resource_path("bundled-sources.lock.json"),
            expected_type="bundled_project_source",
        ),
        runtime_profile_sha256=profile.identity_sha256,
    )
    return profile


def _load_service_runtime_selection(
    *,
    runtime_profile_path: Path,
    debug_source_profile_path: Path | None,
) -> ServiceRuntimeSelection:
    if debug_source_profile_path is not None:
        if getattr(sys, "_MEIPASS", None):
            raise BootstrapError("debug_source_profile_packaged")
        selected = load_debug_runtime_profile(debug_source_profile_path)
        return ServiceRuntimeSelection(
            profile=selected.profile,
            validation_status=selected.validation_status,
            debug_source=selected,
        )
    return ServiceRuntimeSelection(
        profile=_load_service_runtime_profile(runtime_profile_path),
        validation_status="final_validated",
    )


async def _wait_for_parent_exit(
    expected_parent_pid: int,
    *,
    parent_pid_reader: Callable[[], int] = os.getppid,
    poll_interval_seconds: float = _PARENT_WATCH_INTERVAL_SECONDS,
) -> None:
    if poll_interval_seconds < 0:
        raise ValueError("parent watchdog poll interval must be nonnegative")
    while expected_parent_pid > 1 and parent_pid_reader() == expected_parent_pid:
        await asyncio.sleep(poll_interval_seconds)


async def _serve_until_parent_exit(
    server: GatewayServer,
    *,
    expected_parent_pid: int,
    parent_pid_reader: Callable[[], int] = os.getppid,
    poll_interval_seconds: float = _PARENT_WATCH_INTERVAL_SECONDS,
) -> Literal["parent_exited", "server_stopped"]:
    serve_task = asyncio.create_task(
        server.serve_forever(),
        name="gateway-serve-forever",
    )
    parent_task = asyncio.create_task(
        _wait_for_parent_exit(
            expected_parent_pid,
            parent_pid_reader=parent_pid_reader,
            poll_interval_seconds=poll_interval_seconds,
        ),
        name="parent-process-watchdog",
    )
    try:
        done, _ = await asyncio.wait(
            {serve_task, parent_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if parent_task in done:
            await parent_task
            return "parent_exited"
        await serve_task
        return "server_stopped"
    finally:
        for task in (serve_task, parent_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(serve_task, parent_task, return_exceptions=True)


async def run_service(
    *,
    runtime_profile_path: Path,
    debug_source_profile_path: Path | None = None,
    credential_stdin: bool,
    stdin: BinaryIO,
    stdout: TextIO,
    metrics_path: Path = _DEFAULT_METRICS,
    application_factory: ApplicationFactory = _default_application_factory,
) -> None:
    expected_parent_pid = os.getppid()
    credentials = CredentialVault()
    metrics = MetricsLogger(metrics_path)
    server: GatewayServer | None = None
    application: GatewayApplication | None = None
    try:
        token = take_session_token_from_environment()
        if credential_stdin:
            read_credential_envelope(stdin, credentials)
        selection = _load_service_runtime_selection(
            runtime_profile_path=runtime_profile_path,
            debug_source_profile_path=debug_source_profile_path,
        )
        application = application_factory(selection, credentials, metrics)
        gateway = IPCGateway(
            expected_token=token,
            configurator=RuntimeConfigurator(
                selection.profile,
                model_root_base=application_support_root(),
                create_model_root=selection.debug_source is not None,
            ),
            application=application,
            metrics=metrics,
        )
        attach_publisher = getattr(application, "attach_publisher", None)
        if callable(attach_publisher):
            attach_publisher(gateway.publish)
        server = await gateway.serve(host="127.0.0.1", port=0)
        stdout.write(_ready_line(server.port, selection.validation_status) + "\n")
        stdout.flush()
        metrics.record_nowait(
            MetricRecord(
                stage="bootstrap",
                status=(
                    "ready_provisional_unvalidated"
                    if selection.debug_source is not None
                    else "ready"
                ),
            )
        )
        shutdown_reason = await _serve_until_parent_exit(
            server,
            expected_parent_pid=expected_parent_pid,
        )
        if shutdown_reason == "parent_exited":
            metrics.record_nowait(
                MetricRecord(
                    stage="bootstrap",
                    status="parent_exited",
                )
            )
    except Exception:
        metrics.record_nowait(
            MetricRecord(
                stage="bootstrap",
                status="failed",
                error_code="startup_failed",
            )
        )
        raise
    finally:
        if server is not None:
            server.close()
            await server.wait_closed()
        if application is not None:
            close_application = getattr(application, "aclose", None)
            if callable(close_application):
                await close_application()
        credentials.clear()
        metrics.close()


def _parser() -> _SafeArgumentParser:
    parser = _SafeArgumentParser(prog="ai-meeting-copilot-service", add_help=True)
    parser.add_argument("--credential-stdin", action="store_true")
    profiles = parser.add_mutually_exclusive_group()
    profiles.add_argument("--runtime-profile", type=Path)
    profiles.add_argument("--debug-source-profile", type=Path)
    return parser


def main(
    argv: list[str] | None = None,
    *,
    application_factory: ApplicationFactory = _default_application_factory,
    stdin: BinaryIO | None = None,
    stdout: TextIO | None = None,
    metrics_path: Path = _DEFAULT_METRICS,
) -> int:
    try:
        arguments = _parser().parse_args(argv)
        asyncio.run(
            run_service(
                runtime_profile_path=arguments.runtime_profile or _DEFAULT_PROFILE,
                debug_source_profile_path=arguments.debug_source_profile,
                credential_stdin=arguments.credential_stdin,
                stdin=stdin or sys.stdin.buffer,
                stdout=stdout or sys.stdout,
                metrics_path=metrics_path,
                application_factory=application_factory,
            )
        )
    except KeyboardInterrupt:
        return 0
    except Exception:
        return 2
    return 0


__all__ = [
    "ApplicationFactory",
    "BootstrapError",
    "ServiceRuntimeSelection",
    "main",
    "run_service",
]
