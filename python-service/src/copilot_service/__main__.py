from __future__ import annotations

import sys
from collections.abc import Sequence

from copilot_service import __version__
from copilot_service.bootstrap import main as service_main
from copilot_service.models.diagnostics import diagnostics_main
from copilot_service.models.installer import models_main


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments == ["--version"]:
        print(__version__)
        return 0
    if arguments and arguments[0] == "models":
        return models_main(arguments[1:])
    if arguments and arguments[0] == "diagnostics":
        return diagnostics_main(arguments[1:])
    return service_main(arguments)


raise SystemExit(main())
