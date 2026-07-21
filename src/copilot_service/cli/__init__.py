from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path
from typing import Never

from copilot_service.cli.ask import run_ask
from copilot_service.cli.listen import run_listen
from copilot_service.cli.serve import run_serve


class _SafeParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        del message
        print(f"copilot: {sys.argv[1] if len(sys.argv) > 1 else 'help'}: unknown command", file=sys.stderr)
        sys.exit(2)


def _parser() -> _SafeParser:
    p = _SafeParser(prog="copilot", add_help=True)
    sub = p.add_subparsers(dest="command")

    ask = sub.add_parser("ask", help="one-shot RAG query")
    ask.add_argument("question", nargs="+", help="question text")

    listen = sub.add_parser("listen", help="capture audio and answer in realtime")
    listen.add_argument("--device", type=int, default=None, help="audio input device ID")
    listen.add_argument("--language", choices=("auto", "zh", "en"), default="auto")

    serve = sub.add_parser("serve", help="start knowledge index daemon")
    serve.add_argument("--knowledge-root", type=Path, required=True, help="path to markdown knowledge root")
    serve.add_argument("--output-root", type=Path, required=True, help="path to meeting output directory")

    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "ask":
        return asyncio.run(run_ask(" ".join(args.question)))
    if args.command == "listen":
        return asyncio.run(run_listen(device_id=args.device, language=args.language))
    if args.command == "serve":
        return asyncio.run(run_serve(args.knowledge_root, args.output_root))
    _parser().print_help()
    return 1


__all__ = ["main"]
