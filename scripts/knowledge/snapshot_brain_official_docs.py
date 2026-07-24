#!/usr/bin/env python3
"""Snapshot and normalize the official BRAIN documentation bundled with cnhkmcp."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None


OPERATOR_CATALOGS = {
    "arithmetic_operators.json",
    "cross_sectional_operators.json",
    "group_operators.json",
    "logical_operators.json",
    "reduce_operators.json",
    "special_operators.json",
    "time_series_operators.json",
    "transformational_operators.json",
    "vector_operators.json",
}


def require_beautiful_soup() -> Any:
    if BeautifulSoup is None:
        raise RuntimeError(
            "beautifulsoup4 is required; run this script with the cnhkmcp "
            "environment or install scripts/knowledge/requirements.txt"
        )
    return BeautifulSoup


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def locate_source() -> Path:
    configured = os.environ.get("CNHKMCP_KNOWLEDGE_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    candidates = sorted(
        (Path.home() / ".codex" / "cnhkmcp-venv" / "lib").glob(
            "python*/site-packages/cnhkmcp/knowledge"
        )
    )
    if not candidates:
        raise FileNotFoundError(
            "Cannot locate cnhkmcp/knowledge; pass --source or set CNHKMCP_KNOWLEDGE_DIR."
        )
    return candidates[-1].resolve()


def digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def html_to_text(value: str) -> str:
    soup = require_beautiful_soup()(value, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    return "\n".join(line.strip() for line in soup.get_text("\n").splitlines() if line.strip())


def normalize_value(value: Any) -> str:
    if isinstance(value, str):
        return html_to_text(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def normalize_document(payload: dict[str, Any], source_file: str) -> dict[str, Any]:
    content = payload.get("content") or []
    blocks = []
    for index, item in enumerate(content):
        value = item.get("value")
        blocks.append(
            {
                "index": index,
                "id": item.get("id"),
                "type": item.get("type"),
                "text": normalize_value(value),
                "value": value,
            }
        )
    return {
        "source_file": source_file,
        "id": payload.get("id"),
        "title": payload.get("title"),
        "last_modified": payload.get("lastModified"),
        "category": payload.get("category"),
        "sequence": payload.get("sequence"),
        "blocks": blocks,
    }


def snapshot(source: Path, output: Path) -> dict[str, Any]:
    raw_dir = output / "raw"
    normalized_dir = output / "normalized"
    raw_dir.mkdir(parents=True, exist_ok=True)
    normalized_dir.mkdir(parents=True, exist_ok=True)

    files = sorted(source.glob("*.json"))
    records: list[dict[str, Any]] = []
    last_modified: list[str] = []
    documentation_count = 0
    operator_count = 0
    operator_definition_count = 0

    for path in files:
        copied = raw_dir / path.name
        shutil.copy2(path, copied)
        payload = json.loads(path.read_text(encoding="utf-8"))
        kind = "operator_catalog" if path.name in OPERATOR_CATALOGS else "documentation"
        record = {
            "file": path.name,
            "kind": kind,
            "sha256": digest(copied),
            "bytes": copied.stat().st_size,
        }
        if kind == "operator_catalog":
            operator_count += 1
            definition_count = len(payload) if isinstance(payload, list) else 0
            operator_definition_count += definition_count
            record["definition_count"] = definition_count
        else:
            documentation_count += 1
            normalized = normalize_document(payload, path.name)
            write_json(normalized_dir / path.name, normalized)
            record.update(
                {
                    "id": payload.get("id"),
                    "title": payload.get("title"),
                    "category": payload.get("category"),
                    "last_modified": payload.get("lastModified"),
                    "block_count": len(payload.get("content") or []),
                }
            )
            if payload.get("lastModified"):
                last_modified.append(payload["lastModified"])
        records.append(record)

    write_json(output / "source_registry.json", records)
    manifest = {
        "schema_version": 1,
        "source": "cnhkmcp bundled WorldQuant BRAIN official documentation snapshot",
        "source_directory": str(source),
        "snapshot_at": utc_now(),
        "file_count": len(records),
        "documentation_count": documentation_count,
        "operator_catalog_count": operator_count,
        "operator_definition_count": operator_definition_count,
        "last_modified_min": min(last_modified, default=None),
        "last_modified_max": max(last_modified, default=None),
        "raw_directory": "raw",
        "normalized_directory": "normalized",
        "registry": "source_registry.json",
    }
    write_json(output / "manifest.json", manifest)
    return manifest


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(
            "我的知识库/WorldQuant-BRAIN-个人知识库/_sources/official"
        ),
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    source = args.source.expanduser().resolve() if args.source else locate_source()
    output = args.output.expanduser().resolve()
    manifest = snapshot(source, output)
    print(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
