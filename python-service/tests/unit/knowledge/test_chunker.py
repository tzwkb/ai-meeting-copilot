from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest

from copilot_service.knowledge.chunker import chunk_document
from copilot_service.knowledge.ids import ChunkSchemaSpec, chunk_id, document_id
from copilot_service.knowledge.markdown_loader import MarkdownLoader
from copilot_service.knowledge.root_identity import (
    CanonicalRelativePath,
    KnowledgeRootIdentityV1,
    canonical_path_sha256,
)


ROOT_A = KnowledgeRootIdentityV1(
    schema_version=1,
    root_uuid=UUID("11111111-1111-1111-1111-111111111111"),
    volume_uuid="volume-a",
    identity_kind="document_identifier",
    identity_proof_sha256="a" * 64,
    canonical_path_sha256="b" * 64,
)
PLAN_PATH = CanonicalRelativePath("plan.md")


def base_chunk_schema() -> ChunkSchemaSpec:
    return ChunkSchemaSpec(
        schema_version=1,
        provider_model_id="intfloat/multilingual-e5-small",
        provider_revision="1" * 40,
        tokenizer_revision="2" * 40,
        tokenizer_config_sha256="a" * 64,
        document_normalization_schema_id="normalized-document-v1",
        document_prefix="passage: ",
        unicode_normalization="NFC",
        chunk_algorithm="markdown-block-greedy-v1",
        target_min_tokens=250,
        target_max_tokens=380,
        overlap_tokens=60,
        hard_cap_tokens=480,
        heading_format_version="canonical-json-array-v1",
        table_rule_version="whole-row-v1",
        code_fence_rule_version="logical-block-v1",
    )


class WordCounter:
    def __init__(self, schema: ChunkSchemaSpec | None = None) -> None:
        self.schema = schema or base_chunk_schema()
        self.chunk_schema_id = self.schema.chunk_schema_id

    def count_document_tokens(self, text: str) -> int:
        return len((self.schema.document_prefix + text).split())


def _load(tmp_path: Path, text: str):
    source = tmp_path / "plan.md"
    source.write_text(text, encoding="utf-8")
    identity = replace(ROOT_A, canonical_path_sha256=canonical_path_sha256(tmp_path))
    return MarkdownLoader().load(source, root=tmp_path, root_identity=identity)


def test_ids_change_only_for_the_affected_revision() -> None:
    doc = document_id(ROOT_A, PLAN_PATH)
    assert doc == document_id(ROOT_A, PLAN_PATH)
    other_root = replace(
        ROOT_A,
        root_uuid=UUID("22222222-2222-2222-2222-222222222222"),
        identity_proof_sha256="c" * 64,
    )
    assert doc != document_id(other_root, PLAN_PATH)
    first = chunk_id(doc, "hash-a", "chunk-schema-a", ("Delivery",), 0)
    second = chunk_id(doc, "hash-b", "chunk-schema-a", ("Delivery",), 0)
    assert first != second


def test_heading_paths_cannot_collide_on_separator_characters() -> None:
    doc = document_id(ROOT_A, PLAN_PATH)
    one_heading = chunk_id(doc, "hash-a", "chunk-schema-a", ("A/B",), 0)
    two_headings = chunk_id(doc, "hash-a", "chunk-schema-a", ("A", "B"), 0)
    assert one_heading != two_headings


def test_chunk_schema_id_is_stable_and_changes_for_every_identity_field() -> None:
    base = base_chunk_schema()
    assert base.chunk_schema_id == base_chunk_schema().chunk_schema_id
    alternatives = {
        "schema_version": 2,
        "provider_model_id": "BAAI/bge-m3",
        "provider_revision": "3" * 40,
        "tokenizer_revision": "4" * 40,
        "tokenizer_config_sha256": "b" * 64,
        "document_normalization_schema_id": "normalized-document-v2",
        "document_prefix": "document: ",
        "unicode_normalization": "NFKC",
        "chunk_algorithm": "markdown-block-greedy-v2",
        "target_min_tokens": 249,
        "target_max_tokens": 381,
        "overlap_tokens": 61,
        "hard_cap_tokens": 481,
        "heading_format_version": "json-path-v2",
        "table_rule_version": "cell-aware-v2",
        "code_fence_rule_version": "line-split-v2",
    }
    for field, value in alternatives.items():
        assert replace(base, **{field: value}).chunk_schema_id != base.chunk_schema_id, field


def test_900_token_section_is_stable_overlapping_and_hard_capped(tmp_path: Path) -> None:
    text = "# Delivery\n\n" + " ".join(f"word-{index}" for index in range(900)) + "\n"
    document = _load(tmp_path, text)
    counter = WordCounter()
    first = chunk_document(document, counter)
    second = chunk_document(document, counter)
    assert first == second
    assert len(first) >= 3
    assert all(counter.count_document_tokens(chunk.embedding_text) <= 480 for chunk in first)
    assert all(chunk.chunk_index == index for index, chunk in enumerate(first))
    assert all(
        first[index].source_start_char < first[index - 1].source_end_char
        for index in range(1, len(first))
    )
    assert all(
        chunk.text
        == document.normalized.text[chunk.source_start_char : chunk.source_end_char]
        for chunk in first
    )


def test_table_splits_only_between_complete_rows(tmp_path: Path) -> None:
    rows = ["| code | description |", "|---|---|"]
    rows.extend(f"| DE-{index} | " + "detail " * 30 + "|" for index in range(30))
    document = _load(tmp_path, "# Table\n\n" + "\n".join(rows) + "\n")
    chunks = chunk_document(document, WordCounter())
    assert len(chunks) > 1
    assert all(chunk.text.startswith("|") and chunk.text.endswith("\n") for chunk in chunks)
    assert all("\n|" in chunk.text for chunk in chunks)


def test_short_prose_blocks_coalesce_but_never_cross_a_heading(tmp_path: Path) -> None:
    first = " ".join(f"first-{index}" for index in range(140))
    second = " ".join(f"second-{index}" for index in range(140))
    document = _load(
        tmp_path,
        f"# Delivery\n\n{first}\n\n{second}\n\n# Delivery\n\nthird block\n",
    )
    chunks = chunk_document(document, WordCounter())
    assert first in chunks[0].text
    assert second in chunks[0].text
    assert "third block" not in chunks[0].text
    assert chunks[-1].text == "third block\n"


def test_repeated_headings_use_document_global_ordinals_and_schema_specific_ids(
    tmp_path: Path,
) -> None:
    body = " ".join(f"word-{index}" for index in range(400))
    document = _load(tmp_path, f"# Repeat\n\n{body}\n\n# Repeat\n\n{body}\n")
    e5 = chunk_document(document, WordCounter())
    bge_schema = replace(
        base_chunk_schema(),
        provider_model_id="BAAI/bge-m3",
        provider_revision="3" * 40,
        tokenizer_revision="4" * 40,
        tokenizer_config_sha256="b" * 64,
        document_prefix="",
    )
    bge = chunk_document(document, WordCounter(bge_schema))
    assert [chunk.chunk_index for chunk in e5] == list(range(len(e5)))
    assert len({chunk.chunk_id for chunk in e5}) == len(e5)
    assert [chunk.chunk_id for chunk in e5] != [chunk.chunk_id for chunk in bge]


def test_chunking_rejects_missing_root_identity_or_arbitrary_schema_id(tmp_path: Path) -> None:
    document = _load(tmp_path, "body\n")
    without_identity = replace(document, root_identity=None)
    with pytest.raises(ValueError, match="root identity"):
        chunk_document(without_identity, WordCounter())
    counter = WordCounter()
    counter.chunk_schema_id = "f" * 64
    with pytest.raises(ValueError, match="chunk schema"):
        chunk_document(document, counter)
