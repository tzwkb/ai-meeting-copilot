import hashlib
import json

import pytest

from copilot_service.knowledge.normalization import NormalizedDocumentV1


def test_line_endings_unicode_form_and_bom_share_revision_and_offsets() -> None:
    variants = (
        "Caf\u00e9\r\n\u4e2d\u6587\rline".encode(),
        "Cafe\u0301\n\u4e2d\u6587\nline".encode(),
        b"\xef\xbb\xbf" + "Cafe\u0301\r\n\u4e2d\u6587\rline".encode(),
    )
    documents = [NormalizedDocumentV1.from_bytes(value) for value in variants]
    assert {document.text for document in documents} == {"Caf\u00e9\n\u4e2d\u6587\nline"}
    assert len({document.revision for document in documents}) == 1
    assert [document.text.index("\u4e2d") for document in documents] == [5, 5, 5]


def test_revision_is_canonical_json_hash_and_trailing_whitespace_is_significant() -> None:
    document = NormalizedDocumentV1.from_bytes("text\n".encode())
    canonical = json.dumps(
        ["normalized-document-v1", "text\n"], ensure_ascii=False, separators=(",", ":")
    ).encode()
    assert document.revision == hashlib.sha256(canonical).hexdigest()
    assert document.revision != NormalizedDocumentV1.from_bytes(b"text").revision


def test_invalid_utf8_and_nonleading_bom_fail_or_remain_significant() -> None:
    with pytest.raises(UnicodeDecodeError):
        NormalizedDocumentV1.from_bytes(b"\xff")
    assert NormalizedDocumentV1.from_bytes("x\ufeff".encode()).text == "x\ufeff"
    assert NormalizedDocumentV1.from_bytes("\ufeff\ufeffx".encode()).text == "\ufeffx"
