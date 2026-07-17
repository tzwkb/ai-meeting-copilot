from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

import yaml
from markdown_it import MarkdownIt

from copilot_service.knowledge.exclusions import ExclusionRules
from copilot_service.knowledge.normalization import NormalizedDocumentV1
from copilot_service.knowledge.root_identity import (
    CanonicalRelativePath,
    KnowledgeRootIdentityV1,
)


MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
MAX_FRONTMATTER_BYTES = 65_536


class UnsafeDocument(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class MarkdownBlock:
    kind: str
    heading_path: tuple[str, ...]
    text: str
    source_start_char: int
    source_end_char: int


@dataclass(frozen=True, slots=True)
class ParsedDocument:
    relative_path: str
    normalized: NormalizedDocumentV1
    metadata: Mapping[str, Any]
    blocks: tuple[MarkdownBlock, ...]
    modified_at: str
    modified_at_ns: int
    root_identity: KnowledgeRootIdentityV1 | None

    @property
    def content_hash(self) -> str:
        return self.normalized.content_sha256

    def source_span_hash(self, start: int, end: int) -> str:
        return self.normalized.source_span_sha256(start, end)


def _line_offsets(text: str) -> list[int]:
    offsets = [0]
    for line in text.splitlines(keepends=True):
        offsets.append(offsets[-1] + len(line))
    if offsets[-1] < len(text):
        offsets.append(len(text))
    return offsets


def _raw_frontmatter_size(raw: bytes) -> int | None:
    payload = raw[3:] if raw.startswith(b"\xef\xbb\xbf") else raw
    lines = payload.splitlines(keepends=True)
    if not lines or lines[0].rstrip(b"\r\n") != b"---":
        return None
    body_start = len(lines[0])
    cursor = body_start
    for line in lines[1:]:
        if line.rstrip(b"\r\n") == b"---":
            body_end = cursor
            if payload[max(body_start, body_end - 2) : body_end] == b"\r\n":
                body_end -= 2
            elif payload[max(body_start, body_end - 1) : body_end] in {b"\r", b"\n"}:
                body_end -= 1
            return body_end - body_start
        cursor += len(line)
    return None


def _frontmatter(text: str) -> tuple[Mapping[str, Any], str]:
    if not text.startswith("---\n"):
        return MappingProxyType({}), text
    closing_start = text.find("\n---\n", 4)
    closing_length = 5
    if closing_start < 0 and text.endswith("\n---"):
        closing_start = len(text) - 4
        closing_length = 4
    if closing_start < 0:
        raise UnsafeDocument("frontmatter is not terminated")
    raw = text[4:closing_start]
    if len(raw.encode("utf-8")) > MAX_FRONTMATTER_BYTES:
        raise UnsafeDocument("frontmatter exceeds 65536 bytes")
    try:
        loaded = yaml.safe_load(raw) if raw.strip() else {}
    except yaml.YAMLError as error:
        raise UnsafeDocument("frontmatter YAML is invalid") from error
    if not isinstance(loaded, dict) or not all(isinstance(key, str) for key in loaded):
        raise UnsafeDocument("frontmatter must be a string-keyed mapping")
    body_start = closing_start + closing_length
    prefix = text[:body_start]
    parser_text = "".join("\n" if character == "\n" else " " for character in prefix)
    return MappingProxyType(dict(loaded)), parser_text + text[body_start:]


def _block_kind(token_type: str) -> str:
    if token_type == "heading_open":
        return "heading"
    if token_type == "table_open":
        return "table"
    if token_type in {"fence", "code_block"}:
        return "code_fence"
    if token_type.endswith("list_open"):
        return "list"
    return "paragraph"


def _parse_blocks(text: str, parser_text: str) -> tuple[MarkdownBlock, ...]:
    parser = MarkdownIt("commonmark", {"html": False}).enable("table")
    try:
        tokens = parser.parse(parser_text)
    except Exception as error:
        raise UnsafeDocument("Markdown parsing failed") from error
    offsets = _line_offsets(text)
    headings: list[str] = []
    blocks: list[MarkdownBlock] = []
    seen: set[tuple[int, int, str]] = set()
    for index, token in enumerate(tokens):
        if token.map is None or token.level != 0:
            continue
        start_line, end_line = token.map
        if start_line >= len(offsets):
            continue
        start = offsets[start_line]
        end = offsets[min(end_line, len(offsets) - 1)]
        if end <= start:
            continue
        kind = _block_kind(token.type)
        if token.type == "heading_open":
            level = int(token.tag[1:])
            inline = tokens[index + 1] if index + 1 < len(tokens) else None
            title = inline.content if inline is not None and inline.type == "inline" else ""
            headings[:] = headings[: level - 1]
            headings.append(title)
        elif token.type.endswith("_close") or token.type in {"inline"}:
            continue
        key = (start, end, kind)
        if key in seen:
            continue
        seen.add(key)
        blocks.append(
            MarkdownBlock(
                kind=kind,
                heading_path=tuple(headings),
                text=text[start:end],
                source_start_char=start,
                source_end_char=end,
            )
        )
    return tuple(blocks)


class MarkdownLoader:
    def __init__(
        self,
        *,
        meeting_output_directory: Path | None = None,
        user_exclusions: tuple[str, ...] = (),
    ) -> None:
        self._exclusions = ExclusionRules(meeting_output_directory, user_exclusions)

    def supports(self, path: Path, *, root: Path) -> bool:
        return (
            path.suffix.casefold() == ".md"
            and not self._exclusions.is_excluded(path, root=root)
            and not path.is_symlink()
        )

    def load(
        self,
        path: Path,
        *,
        root: Path,
        root_identity: KnowledgeRootIdentityV1 | None = None,
    ) -> ParsedDocument:
        if path.is_symlink():
            raise UnsafeDocument("Markdown document cannot be a symlink")
        if not self.supports(path, root=root):
            raise UnsafeDocument("Markdown document is excluded or unsupported")
        try:
            relative = CanonicalRelativePath.from_path(path, root)
            metadata = path.stat(follow_symlinks=False)
        except (OSError, ValueError) as error:
            raise UnsafeDocument(str(error)) from error
        if metadata.st_size > MAX_DOCUMENT_BYTES:
            raise UnsafeDocument("document exceeds 10485760 bytes")
        try:
            raw = path.read_bytes()
            if len(raw) > MAX_DOCUMENT_BYTES:
                raise UnsafeDocument("document exceeds 10485760 bytes")
            frontmatter_size = _raw_frontmatter_size(raw)
            if frontmatter_size is not None and frontmatter_size > MAX_FRONTMATTER_BYTES:
                raise UnsafeDocument("frontmatter exceeds 65536 bytes")
            normalized = NormalizedDocumentV1.from_bytes(raw)
        except UnicodeDecodeError as error:
            raise UnsafeDocument("document must be strict UTF-8") from error
        except OSError as error:
            raise UnsafeDocument("document could not be read") from error
        frontmatter, parser_text = _frontmatter(normalized.text)
        blocks = _parse_blocks(normalized.text, parser_text)
        modified = datetime.fromtimestamp(metadata.st_mtime, tz=UTC).isoformat()
        return ParsedDocument(
            relative_path=relative.value,
            normalized=normalized,
            metadata=frontmatter,
            blocks=blocks,
            modified_at=modified,
            modified_at_ns=metadata.st_mtime_ns,
            root_identity=root_identity,
        )
