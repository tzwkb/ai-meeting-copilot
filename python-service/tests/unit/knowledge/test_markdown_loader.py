from pathlib import Path
from uuid import UUID

import pytest

from copilot_service.knowledge.markdown_loader import MarkdownLoader, UnsafeDocument
from copilot_service.knowledge.root_identity import KnowledgeRootIdentityV1, canonical_path_sha256


def _identity(root: Path) -> KnowledgeRootIdentityV1:
    return KnowledgeRootIdentityV1(
        schema_version=1,
        root_uuid=UUID("11111111-1111-1111-1111-111111111111"),
        volume_uuid="volume-a",
        identity_kind="document_identifier",
        identity_proof_sha256="a" * 64,
        canonical_path_sha256=canonical_path_sha256(root),
    )


def test_loader_preserves_heading_path_table_code_and_frontmatter(tmp_path: Path) -> None:
    source = tmp_path / "plan.md"
    source.write_text(
        "---\ntags: [release, de]\n---\n# Delivery\n## German\n"
        "| Date | Owner |\n|---|---|\n| Thu | McCain |\n\n```text\nDE-42\n```\n",
        encoding="utf-8",
    )
    document = MarkdownLoader().load(source, root=tmp_path, root_identity=_identity(tmp_path))
    assert document.relative_path == "plan.md"
    assert document.metadata["tags"] == ["release", "de"]
    table = next(block for block in document.blocks if block.kind == "table")
    code = next(block for block in document.blocks if block.kind == "code_fence")
    assert table.heading_path == ("Delivery", "German")
    assert "Thu | McCain" in table.text
    assert code.text == document.normalized.text[code.source_start_char : code.source_end_char]


def test_loader_rejects_oversized_frontmatter(tmp_path: Path) -> None:
    source = tmp_path / "bad.md"
    source.write_text("---\n" + ("x" * 65_537) + "\n---\n", encoding="utf-8")
    with pytest.raises(UnsafeDocument, match="frontmatter exceeds 65536 bytes"):
        MarkdownLoader().load(source, root=tmp_path)


def test_frontmatter_limit_is_enforced_before_crlf_normalization(tmp_path: Path) -> None:
    source = tmp_path / "bad-crlf.md"
    source.write_bytes(b"---\r\n" + (b"x\r\n" * 21_847) + b"---\r\n")
    with pytest.raises(UnsafeDocument, match="frontmatter exceeds 65536 bytes"):
        MarkdownLoader().load(source, root=tmp_path)


def test_loader_rejects_invalid_utf8_oversized_files_and_symlinks(tmp_path: Path) -> None:
    invalid = tmp_path / "invalid.md"
    invalid.write_bytes(b"\xff")
    with pytest.raises(UnsafeDocument, match="UTF-8"):
        MarkdownLoader().load(invalid, root=tmp_path)
    oversized = tmp_path / "oversized.md"
    oversized.write_bytes(b"x" * (10 * 1024 * 1024 + 1))
    with pytest.raises(UnsafeDocument, match="10485760 bytes"):
        MarkdownLoader().load(oversized, root=tmp_path)
    link = tmp_path / "link.md"
    link.symlink_to(invalid)
    with pytest.raises(UnsafeDocument, match="symlink"):
        MarkdownLoader().load(link, root=tmp_path)


def test_normalized_equivalents_share_revision_spans_and_hashes(tmp_path: Path) -> None:
    first = tmp_path / "first.md"
    second = tmp_path / "second.md"
    first.write_bytes("# Café\r\nbody\r\n".encode())
    second.write_bytes(b"\xef\xbb\xbf" + "# Café\nbody\n".encode())
    first_document = MarkdownLoader().load(first, root=tmp_path)
    second_document = MarkdownLoader().load(second, root=tmp_path)
    assert first_document.normalized.revision == second_document.normalized.revision
    assert first_document.normalized.content_sha256 == second_document.normalized.content_sha256
    assert first_document.blocks[0].source_start_char == second_document.blocks[0].source_start_char
    assert first_document.blocks[0].source_end_char == second_document.blocks[0].source_end_char
    first.write_bytes("# Café\nbody \n".encode())
    assert MarkdownLoader().load(first, root=tmp_path).normalized.revision != (
        second_document.normalized.revision
    )


def test_exclusions_cover_internal_directories_temporary_files_and_meeting_output(
    tmp_path: Path,
) -> None:
    meeting = tmp_path / "meetings"
    meeting.mkdir()
    loader = MarkdownLoader(meeting_output_directory=meeting)
    for relative in (".git/a.md", ".obsidian/a.md", ".draft.md", "notes.md~"):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("ignored", encoding="utf-8")
        assert not loader.supports(path, root=tmp_path)
    meeting_note = meeting / "current.md"
    meeting_note.write_text("ignored", encoding="utf-8")
    assert not loader.supports(meeting_note, root=tmp_path)
