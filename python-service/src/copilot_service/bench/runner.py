import argparse
import importlib
from collections.abc import Callable
from pathlib import Path
from typing import cast

from copilot_service.bench.fixtures import fixture_gate_path, validate_fixtures

StageCallable = Callable[[Path, Path], Path]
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


def run_stage(stage: str, config: Path, output_root: Path) -> Path:
    if not config.is_file():
        raise ValueError(f"benchmark config does not exist: {config}")
    callable_stage = _resolve_stage(stage)
    run_directory = callable_stage(config, output_root)
    if not isinstance(run_directory, Path) or not run_directory.is_dir():
        raise ValueError(f"{stage} did not return a created run directory")
    return run_directory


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
    args = parser.parse_args(argv)

    if args.command == "validate-fixtures":
        result = validate_fixtures(args.root, write_gate=True)
        if result.status != "valid":
            parser.exit(2, f"blocked_fixtures: {fixture_gate_path(args.root)}\n")
        return 0

    try:
        run_directory = run_stage(args.stage, args.config, args.output_root)
    except StageUnavailableError as error:
        parser.exit(2, f"stage_unavailable: {error}\n")
    except (OSError, ValueError) as error:
        parser.exit(2, f"benchmark stage failed: {error}\n")
    if args.print_run_dir:
        print(run_directory)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
