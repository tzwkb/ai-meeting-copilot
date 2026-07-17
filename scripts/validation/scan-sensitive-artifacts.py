#!/usr/bin/env python3
import argparse
from pathlib import Path

from copilot_service.bench.artifacts import SensitiveArtifactError, scan_sensitive_artifacts


def main() -> int:
    parser = argparse.ArgumentParser(description="Reject sensitive benchmark/config artifacts")
    parser.add_argument("paths", nargs="+", type=Path)
    args = parser.parse_args()
    try:
        scan_sensitive_artifacts(args.paths)
    except SensitiveArtifactError as error:
        parser.exit(2, f"sensitive artifact scan failed: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
