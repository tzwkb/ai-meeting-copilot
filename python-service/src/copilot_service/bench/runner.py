import argparse
import importlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from copilot_service.bench.fixtures import fixture_gate_path, validate_fixtures
from copilot_service.bench.report import _baselines_for_run, promote_run
from copilot_service.bench.trusted_artifacts import TrustedArtifactInput


@dataclass(frozen=True, slots=True)
class StageRunResult:
    run_directory: Path
    artifact_inputs: Mapping[str, TrustedArtifactInput]


StageCallable = Callable[[Path, Path], Path | StageRunResult]
StageTarget = str | StageCallable

STAGE_REGISTRY: dict[str, StageTarget] = {
    "asr": "copilot_service.bench.asr:run",
    "retrieval-dense": "copilot_service.bench.retrieval:run_dense",
    "retrieval": "copilot_service.bench.retrieval:run_hybrid",
    "vector-store": "copilot_service.bench.vector_store:run",
}


class StageUnavailableError(RuntimeError):
    pass


def _resolve_stage(stage: str) -> StageCallable:
    target = STAGE_REGISTRY[stage]
    if callable(target):
        return target
    module_name, separator, attribute = target.partition(":")
    if not separator or not module_name or not attribute:
        raise StageUnavailableError(f"invalid registry target for {stage}")
    try:
        module = importlib.import_module(module_name)
        value = getattr(module, attribute)
    except (ImportError, AttributeError) as error:
        raise StageUnavailableError(f"{stage}: {target}") from error
    if not callable(value):
        raise StageUnavailableError(f"{stage}: {target} is not callable")
    return cast(StageCallable, value)


def run_stage(stage: str, config: Path, output_root: Path) -> Path | StageRunResult:
    if not config.is_file():
        raise ValueError(f"benchmark config does not exist: {config}")
    callable_stage = _resolve_stage(stage)
    result = callable_stage(config, output_root)
    run_directory = (
        result.run_directory if isinstance(result, StageRunResult) else result
    )
    if not isinstance(run_directory, Path) or not run_directory.is_dir():
        raise ValueError(f"{stage} did not return a created run directory")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m copilot_service.bench.runner")
    subcommands = parser.add_subparsers(dest="command", required=True)
    fixtures = subcommands.add_parser("validate-fixtures")
    fixtures.add_argument("--root", type=Path, required=True)
    stage = subcommands.add_parser("run-stage")
    stage.add_argument("stage", choices=tuple(STAGE_REGISTRY))
    stage.add_argument("--config", type=Path, required=True)
    stage.add_argument("--output-root", type=Path, required=True)
    stage.add_argument("--print-run-dir", action="store_true")
    stage.add_argument("--decision-out", type=Path)
    args = parser.parse_args(argv)

    if args.command == "validate-fixtures":
        fixture_result = validate_fixtures(args.root, write_gate=True)
        if fixture_result.status != "valid":
            parser.exit(2, f"blocked_fixtures: {fixture_gate_path(args.root)}\n")
        return 0

    try:
        result = run_stage(args.stage, args.config, args.output_root)
        run_directory = (
            result.run_directory if isinstance(result, StageRunResult) else result
        )
        if args.decision_out is not None:
            if not isinstance(result, StageRunResult):
                raise ValueError("stage did not return runtime artifact inputs")
            promote_run(
                run_directory,
                _baselines_for_run(run_directory),
                args.decision_out,
                artifact_inputs=result.artifact_inputs,
            )
    except StageUnavailableError as error:
        parser.exit(2, f"stage_unavailable: {error}\n")
    except (OSError, ValueError):
        parser.exit(2, "benchmark stage failed: invalid stage output\n")
    if args.print_run_dir:
        print(run_directory)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
