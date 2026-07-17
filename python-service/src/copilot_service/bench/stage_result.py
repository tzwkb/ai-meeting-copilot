from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from copilot_service.bench.trusted_artifacts import TrustedArtifactInput


@dataclass(frozen=True, slots=True)
class StageRunResult:
    run_directory: Path
    artifact_inputs: Mapping[str, TrustedArtifactInput]
