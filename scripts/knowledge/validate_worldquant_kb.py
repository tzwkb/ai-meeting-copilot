#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from uuid import UUID


MODEL_REVISION = "614241f622f53c4eeff9890bdc4f31cfecc418b3"
EXPECTED_SCHEMA_ID = "eb8a5ac88400ae4b652193a3ce53065655079996e89c0a382e0ac3998c38bd7b"
FORUM_URL = re.compile(
    r"https://support\.worldquantbrain\.com/hc/en-us/community/posts/(\d+)(?:[-/?#][^)\s]*)?"
)
MARKDOWN_LINK = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
H2 = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)


def parse_args() -> argparse.Namespace:
    repo = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(
        description="Validate the curated WorldQuant BRAIN Markdown with the app's real loader/chunker."
    )
    parser.add_argument("--repo", type=Path, default=repo)
    parser.add_argument(
        "--root",
        type=Path,
        default=repo / "我的知识库" / "WorldQuant-BRAIN-个人知识库",
    )
    parser.add_argument("--output", type=Path)
    parser.add_argument("--strict", action="store_true")
    return parser.parse_args()


def h2_sections(text: str) -> list[tuple[str, str]]:
    matches = list(H2.finditer(text))
    return [
        (
            match.group(1).strip(),
            text[match.end() : matches[index + 1].start() if index + 1 < len(matches) else len(text)],
        )
        for index, match in enumerate(matches)
    ]


def percentile(values: list[int], fraction: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def main() -> int:
    args = parse_args()
    repo = args.repo.resolve(strict=True)
    root = args.root.resolve(strict=True)
    service_src = repo / "python-service" / "src"
    sys.path.insert(0, str(service_src))

    from tokenizers import Tokenizer

    from copilot_service.knowledge.chunker import chunk_document
    from copilot_service.knowledge.markdown_loader import MarkdownLoader
    from copilot_service.knowledge.root_identity import (
        KnowledgeRootIdentityV1,
        canonical_path_sha256,
    )
    from copilot_service.providers._embedding_runtime import (
        count_tokens,
        tokenizer_fingerprint,
    )
    from copilot_service.providers.e5_onnx import e5_chunk_schema_spec

    tokenizer_path = repo / "artifacts" / "embedding" / "e5" / "files" / "tokenizer.json"
    tokenizer = Tokenizer.from_file(str(tokenizer_path))
    fingerprint = tokenizer_fingerprint(tokenizer)
    schema = e5_chunk_schema_spec(
        revision=MODEL_REVISION,
        tokenizer_revision=MODEL_REVISION,
        tokenizer_config_sha256=fingerprint,
    )

    class E5TokenCounter:
        chunk_schema_spec = schema
        chunk_schema_id = schema.chunk_schema_id

        def count_document_tokens(self, text: str) -> int:
            return count_tokens(tokenizer, schema.document_prefix + text)

    counter = E5TokenCounter()
    identity = KnowledgeRootIdentityV1(
        schema_version=1,
        root_uuid=UUID("12345678-1234-5678-9234-567812345678"),
        volume_uuid=None,
        identity_kind="launch_fallback",
        identity_proof_sha256="a" * 64,
        canonical_path_sha256=canonical_path_sha256(root),
    )
    loader = MarkdownLoader()
    documents = sorted(root.rglob("*.md"))
    forum_inventory_path = root / "_sources" / "forum" / "inventory.json"
    official_registry_path = root / "_sources" / "official" / "source_registry.json"
    forum_inventory = json.loads(forum_inventory_path.read_text(encoding="utf-8"))
    official_registry = json.loads(official_registry_path.read_text(encoding="utf-8"))
    forum_ids = {int(item["id"]) for item in forum_inventory}

    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    doc_reports: list[dict[str, object]] = []
    all_chunks = []
    all_sizes: list[int] = []
    all_forum_refs: set[int] = set()

    if schema.chunk_schema_id != EXPECTED_SCHEMA_ID:
        errors.append(
            {
                "code": "chunk_schema_mismatch",
                "detail": f"{schema.chunk_schema_id} != {EXPECTED_SCHEMA_ID}",
            }
        )

    for path in documents:
        relative = path.relative_to(root).as_posix()
        raw = path.read_text(encoding="utf-8")
        sections = h2_sections(raw)
        missing_evidence = [
            title
            for title, body in sections
            if "证据：" not in body and "来源：" not in body
        ]
        if missing_evidence:
            errors.append(
                {
                    "code": "h2_missing_evidence",
                    "detail": f"{relative}: {', '.join(missing_evidence)}",
                }
            )

        forum_refs = {int(value) for value in FORUM_URL.findall(raw)}
        all_forum_refs.update(forum_refs)
        missing_forum_refs = sorted(forum_refs - forum_ids)
        if missing_forum_refs:
            errors.append(
                {
                    "code": "forum_reference_not_archived",
                    "detail": f"{relative}: {missing_forum_refs}",
                }
            )

        broken_relative_links: list[str] = []
        for target in MARKDOWN_LINK.findall(raw):
            target = target.strip().strip("<>")
            if (
                not target
                or target.startswith(("http://", "https://", "#", "mailto:"))
            ):
                continue
            path_part = target.split("#", 1)[0]
            if path_part and not (path.parent / path_part).resolve().exists():
                broken_relative_links.append(target)
        if broken_relative_links:
            errors.append(
                {
                    "code": "broken_relative_link",
                    "detail": f"{relative}: {broken_relative_links}",
                }
            )

        document = loader.load(path, root=root, root_identity=identity)
        first = chunk_document(document, counter)
        second = chunk_document(document, counter)
        if first != second:
            errors.append(
                {"code": "nondeterministic_chunks", "detail": relative}
            )
        if [item.chunk_index for item in first] != list(range(len(first))):
            errors.append({"code": "noncontiguous_chunk_index", "detail": relative})
        if len({item.chunk_id for item in first}) != len(first):
            errors.append({"code": "duplicate_chunk_id", "detail": relative})

        span_failures = sum(
            item.text
            != document.normalized.text[
                item.source_start_char : item.source_end_char
            ]
            for item in first
        )
        if span_failures:
            errors.append(
                {
                    "code": "source_span_mismatch",
                    "detail": f"{relative}: {span_failures}",
                }
            )

        sizes = [
            counter.count_document_tokens(item.embedding_text) for item in first
        ]
        if any(value > schema.hard_cap_tokens for value in sizes):
            errors.append({"code": "chunk_over_hard_cap", "detail": relative})
        if any(value < 150 for value in sizes):
            errors.append({"code": "chunk_under_150", "detail": relative})
        if any(not item.heading_path for item in first):
            errors.append({"code": "empty_heading_path", "detail": relative})

        special_blocks = Counter(
            block.kind
            for block in document.blocks
            if block.kind in {"table", "code_fence"}
        )
        if special_blocks:
            warnings.append(
                {
                    "code": "special_markdown_blocks",
                    "detail": f"{relative}: {dict(special_blocks)}",
                }
            )

        doc_reports.append(
            {
                "path": relative,
                "h2_count": len(sections),
                "chunks": len(first),
                "token_min": min(sizes) if sizes else 0,
                "token_median": median(sizes) if sizes else 0,
                "token_max": max(sizes) if sizes else 0,
                "tokens_200_380": sum(200 <= value <= 380 for value in sizes),
                "tokens_250_380": sum(250 <= value <= 380 for value in sizes),
                "forum_reference_count": len(forum_refs),
                "tags": list(first[0].tags) if first else [],
            }
        )
        all_chunks.extend(first)
        all_sizes.extend(sizes)

    duplicate_chunk_ids = len(all_chunks) - len(
        {item.chunk_id for item in all_chunks}
    )
    if duplicate_chunk_ids:
        errors.append(
            {
                "code": "global_duplicate_chunk_id",
                "detail": str(duplicate_chunk_ids),
            }
        )

    in_edit_range = sum(200 <= value <= 380 for value in all_sizes)
    edit_range_ratio = in_edit_range / len(all_sizes) if all_sizes else 0.0
    if edit_range_ratio < 0.8:
        warnings.append(
            {
                "code": "insufficient_200_380_ratio",
                "detail": (
                    f"{edit_range_ratio:.4f}; target_min is editorial and is not "
                    "enforced by the runtime chunker"
                ),
            }
        )

    h2_total = sum(
        value
        for item in doc_reports
        if isinstance((value := item["h2_count"]), int)
    )
    report = {
        "schema_version": 1,
        "generated_at": datetime.now(UTC).isoformat(),
        "repo": str(repo),
        "knowledge_root": str(root),
        "status": "pass" if not errors else "fail",
        "runtime": {
            "model_revision": MODEL_REVISION,
            "tokenizer_fingerprint": fingerprint,
            "chunk_schema_id": schema.chunk_schema_id,
            "expected_chunk_schema_id": EXPECTED_SCHEMA_ID,
            "hard_cap_tokens": schema.hard_cap_tokens,
        },
        "sources": {
            "official_registry_count": len(official_registry),
            "forum_inventory_count": len(forum_inventory),
            "forum_references_used": len(all_forum_refs),
        },
        "summary": {
            "documents": len(documents),
            "chunks": len(all_chunks),
            "h2_sections": h2_total,
            "token_min": min(all_sizes) if all_sizes else 0,
            "token_p25": percentile(all_sizes, 0.25),
            "token_median": median(all_sizes) if all_sizes else 0,
            "token_p75": percentile(all_sizes, 0.75),
            "token_max": max(all_sizes) if all_sizes else 0,
            "tokens_under_150": sum(value < 150 for value in all_sizes),
            "tokens_200_380": in_edit_range,
            "tokens_200_380_ratio": edit_range_ratio,
            "tokens_250_380": sum(250 <= value <= 380 for value in all_sizes),
            "tokens_over_480": sum(value > 480 for value in all_sizes),
        },
        "documents": doc_reports,
        "errors": errors,
        "warnings": warnings,
    }
    rendered = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return 1 if args.strict and errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
