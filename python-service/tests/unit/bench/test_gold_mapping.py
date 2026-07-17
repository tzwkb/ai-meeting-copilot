from collections.abc import Callable
from dataclasses import replace

import pytest

from copilot_service.bench.gold_mapping import (
    CandidateChunk,
    GoldSpan,
    canonical_path_collisions,
    is_relevant_chunk,
    map_gold_spans,
)
from copilot_service.knowledge.normalization import NormalizedDocumentV1


def _gold(*, start: int = 2, end: int = 7) -> GoldSpan:
    document = NormalizedDocumentV1.from_bytes("ab\u4e2d\U0001f642cdefgh".encode())
    return GoldSpan.create(document, "docs/Caf\u00e9.md", ("Heading",), start, end)


def _chunk(start: int, end: int, *, chunk_id: str = "chunk") -> CandidateChunk:
    gold = _gold()
    return CandidateChunk(
        chunk_id=chunk_id,
        normalization_schema_id=gold.normalization_schema_id,
        source_path=gold.source_path,
        document_revision=gold.document_revision,
        heading_path=gold.heading_path,
        start=start,
        end=end,
    )


def test_exactly_eighty_percent_is_relevant_one_code_point_less_is_not() -> None:
    assert is_relevant_chunk(_gold(), _chunk(2, 6))
    assert not is_relevant_chunk(_gold(), _chunk(2, 5))


def test_multibyte_chinese_and_emoji_ranges_use_unicode_code_points() -> None:
    document = NormalizedDocumentV1.from_bytes("ab\u4e2d\U0001f642cdefgh".encode())
    gold = GoldSpan.create(document, "docs/Caf\u00e9.md", ("Heading",), 2, 4)
    chunk = replace(_chunk(2, 4), start=2, end=4)
    assert document.text[gold.start : gold.end] == "\u4e2d\U0001f642"
    assert is_relevant_chunk(gold, chunk)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda value: replace(value, normalization_schema_id="normalized-document-v2"),
        lambda value: replace(value, source_path="docs/other.md"),
        lambda value: replace(value, document_revision="0" * 64),
        lambda value: replace(value, heading_path=("Other",)),
    ],
)
def test_identity_mismatch_is_not_relevant(
    mutation: Callable[[CandidateChunk], CandidateChunk],
) -> None:
    assert not is_relevant_chunk(_gold(), mutation(_chunk(2, 7)))


@pytest.mark.parametrize(("start", "end"), [(2, 2), (3, 2), (-1, 2), (0, 99)])
def test_invalid_gold_ranges_are_rejected(start: int, end: int) -> None:
    document = NormalizedDocumentV1.from_bytes(b"short")
    with pytest.raises(ValueError):
        GoldSpan.create(document, "doc.md", (), start, end)


def test_paths_are_nfc_posix_relative_and_traversal_is_rejected() -> None:
    gold = GoldSpan.create(
        NormalizedDocumentV1.from_bytes(b"abcdef"), "docs/Cafe\u0301.md", (), 0, 2
    )
    assert gold.source_path == "docs/Caf\u00e9.md"
    with pytest.raises(ValueError):
        GoldSpan.create(NormalizedDocumentV1.from_bytes(b"abcdef"), "../doc.md", (), 0, 2)


@pytest.mark.parametrize(
    "bad_path", ["/absolute.md", "a\\b.md", "a/./b.md", "a/../b.md", "nul\x00.md"]
)
def test_rejects_noncanonical_source_paths(bad_path: str) -> None:
    with pytest.raises(ValueError):
        GoldSpan.create(NormalizedDocumentV1.from_bytes(b"abcdef"), bad_path, (), 0, 2)


def test_nfc_equivalent_source_paths_are_reported_as_collision() -> None:
    assert canonical_path_collisions(["docs/Caf\u00e9.md", "docs/Cafe\u0301.md"]) == {
        "docs/Caf\u00e9.md"
    }


def test_multiple_overlapping_chunks_are_mapped_in_candidate_order() -> None:
    result = map_gold_spans([_gold()], [_chunk(2, 7, chunk_id="a"), _chunk(1, 8, chunk_id="b")])
    assert result.relevant_chunk_ids == ("a", "b")
    assert result.unmapped_gold == 0
    assert not result.blocked


def test_boundary_crossing_without_eighty_percent_blocks_candidate() -> None:
    result = map_gold_spans([_gold()], [_chunk(0, 5, chunk_id="left"), _chunk(5, 9, chunk_id="right")])
    assert result.relevant_chunk_ids == ()
    assert result.unmapped_gold == 1
    assert result.blocked
