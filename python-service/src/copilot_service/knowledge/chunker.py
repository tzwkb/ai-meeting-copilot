import hashlib
import json
import re
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from copilot_service.knowledge.ids import ChunkSchemaSpec, chunk_id, document_id
from copilot_service.knowledge.markdown_loader import MarkdownBlock, ParsedDocument
from copilot_service.knowledge.root_identity import CanonicalRelativePath


class TokenCounter(Protocol):
    @property
    def chunk_schema_id(self) -> str: ...

    def count_document_tokens(self, text: str) -> int: ...


@dataclass(frozen=True, slots=True)
class DocumentChunk:
    root_uuid: UUID
    document_normalization_schema_id: str
    document_id: str
    document_revision: str
    chunk_schema_id: str
    chunk_id: str
    heading_path: tuple[str, ...]
    chunk_index: int
    source_start_char: int
    source_end_char: int
    text: str
    embedding_text: str
    title: str
    tags: tuple[str, ...]
    relative_path: str
    modified_at: str
    modified_at_ns: int
    content_hash: str


@dataclass(frozen=True, slots=True)
class _Limits:
    target_min: int = 250
    target_max: int = 380
    overlap: int = 60
    hard_cap: int = 480


@dataclass(frozen=True, slots=True)
class _SpanUnit:
    start: int
    end: int


def _embedding_text(heading_path: tuple[str, ...], body: str) -> str:
    heading = json.dumps(list(heading_path), ensure_ascii=False, separators=(",", ":"))
    return f"{heading}\n{body}"


def _count(
    counter: TokenCounter, heading_path: tuple[str, ...], text: str
) -> int:
    value = counter.count_document_tokens(_embedding_text(heading_path, text))
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("token counter returned an invalid count")
    return value


def _limits(counter: TokenCounter) -> _Limits:
    candidate = getattr(counter, "chunk_schema_spec", None)
    if candidate is None:
        candidate = getattr(counter, "schema", None)
    if isinstance(candidate, ChunkSchemaSpec):
        if candidate.chunk_schema_id != counter.chunk_schema_id:
            raise ValueError("token counter chunk schema ID is not canonical")
        return _Limits(
            target_min=candidate.target_min_tokens,
            target_max=candidate.target_max_tokens,
            overlap=candidate.overlap_tokens,
            hard_cap=candidate.hard_cap_tokens,
        )
    if re.fullmatch(r"[0-9a-f]{64}", counter.chunk_schema_id) is None:
        raise ValueError("token counter chunk schema ID must be SHA-256")
    return _Limits()


def _line_units(text: str, start: int, end: int) -> list[_SpanUnit]:
    units: list[_SpanUnit] = []
    cursor = start
    for line in text[start:end].splitlines(keepends=True):
        units.append(_SpanUnit(cursor, cursor + len(line)))
        cursor += len(line)
    if cursor < end:
        units.append(_SpanUnit(cursor, end))
    return units


def _word_units(text: str, start: int, end: int) -> list[_SpanUnit]:
    units: list[_SpanUnit] = []
    for match in re.finditer(r"\s*\S+", text[start:end]):
        units.append(_SpanUnit(start + match.start(), start + match.end()))
    if not units and end > start:
        units.append(_SpanUnit(start, end))
    elif units and units[-1].end < end:
        units[-1] = _SpanUnit(units[-1].start, end)
    return units


def _split_oversized_unit(
    unit: _SpanUnit,
    *,
    document_text: str,
    heading_path: tuple[str, ...],
    counter: TokenCounter,
    hard_cap: int,
) -> list[_SpanUnit]:
    result: list[_SpanUnit] = []
    start = unit.start
    while start < unit.end:
        low = start + 1
        high = unit.end
        best = start
        while low <= high:
            middle = (low + high) // 2
            count = _count(counter, heading_path, document_text[start:middle])
            if count <= hard_cap:
                best = middle
                low = middle + 1
            else:
                high = middle - 1
        if best == start:
            raise ValueError("provider prefix and heading exceed chunk hard cap")
        result.append(_SpanUnit(start, best))
        start = best
    return result


def _block_units(
    block: MarkdownBlock,
    *,
    document_text: str,
    counter: TokenCounter,
    limits: _Limits,
) -> list[_SpanUnit]:
    if block.kind in {"table", "code_fence"}:
        units = _line_units(document_text, block.source_start_char, block.source_end_char)
    else:
        units = _word_units(document_text, block.source_start_char, block.source_end_char)
    safe: list[_SpanUnit] = []
    for unit in units:
        unit_text = document_text[unit.start : unit.end]
        if _count(counter, block.heading_path, unit_text) <= limits.hard_cap:
            safe.append(unit)
        elif block.kind == "table":
            raise ValueError("table row exceeds chunk hard cap")
        else:
            safe.extend(
                _split_oversized_unit(
                    unit,
                    document_text=document_text,
                    heading_path=block.heading_path,
                    counter=counter,
                    hard_cap=limits.hard_cap,
                )
            )
    return safe


def _overlap_start(
    units: list[_SpanUnit],
    start_index: int,
    end_index: int,
    *,
    document_text: str,
    heading_path: tuple[str, ...],
    counter: TokenCounter,
    overlap: int,
) -> int:
    if overlap == 0 or end_index - start_index <= 1:
        return end_index
    candidate = end_index - 1
    while candidate > start_index:
        value = document_text[units[candidate - 1].start : units[end_index - 1].end]
        if _count(counter, heading_path, value) > overlap:
            break
        candidate -= 1
    return candidate


def _chunk_block(
    block: MarkdownBlock,
    *,
    document_text: str,
    counter: TokenCounter,
    limits: _Limits,
) -> list[tuple[int, int, tuple[str, ...]]]:
    whole = document_text[block.source_start_char : block.source_end_char]
    whole_count = _count(counter, block.heading_path, whole)
    if block.kind == "code_fence" and whole_count <= limits.hard_cap:
        return [(block.source_start_char, block.source_end_char, block.heading_path)]
    units = _block_units(
        block, document_text=document_text, counter=counter, limits=limits
    )
    chunks: list[tuple[int, int, tuple[str, ...]]] = []
    start_index = 0
    while start_index < len(units):
        end_index = start_index
        while end_index < len(units):
            candidate = document_text[units[start_index].start : units[end_index].end]
            if (
                _count(counter, block.heading_path, candidate) > limits.target_max
                and end_index > start_index
            ):
                break
            if _count(counter, block.heading_path, candidate) > limits.hard_cap:
                break
            end_index += 1
        if end_index == start_index:
            end_index += 1
        start = units[start_index].start
        end = units[end_index - 1].end
        if _count(counter, block.heading_path, document_text[start:end]) > limits.hard_cap:
            raise ValueError("chunk exceeds provider hard cap")
        chunks.append((start, end, block.heading_path))
        if end_index == len(units):
            break
        next_start = _overlap_start(
            units,
            start_index,
            end_index,
            document_text=document_text,
            heading_path=block.heading_path,
            counter=counter,
            overlap=limits.overlap,
        )
        start_index = end_index if next_start <= start_index else next_start
    return chunks


def _coalesce_prose_blocks(
    blocks: tuple[MarkdownBlock, ...],
    *,
    document_text: str,
    counter: TokenCounter,
    limits: _Limits,
) -> tuple[MarkdownBlock, ...]:
    result: list[MarkdownBlock] = []
    pending: MarkdownBlock | None = None

    def flush() -> None:
        nonlocal pending
        if pending is not None:
            result.append(pending)
            pending = None

    for block in blocks:
        if block.kind == "heading":
            flush()
            continue
        if block.kind in {"table", "code_fence"}:
            flush()
            result.append(block)
            continue
        if pending is None or pending.heading_path != block.heading_path:
            flush()
            pending = block
            continue
        candidate_text = document_text[pending.source_start_char : block.source_end_char]
        if _count(counter, block.heading_path, candidate_text) > limits.target_max:
            flush()
            pending = block
            continue
        pending = MarkdownBlock(
            kind="paragraph",
            heading_path=block.heading_path,
            text=candidate_text,
            source_start_char=pending.source_start_char,
            source_end_char=block.source_end_char,
        )
    flush()
    return tuple(result)


def _tags(document: ParsedDocument) -> tuple[str, ...]:
    value = document.metadata.get("tags", ())
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return tuple(value)
    return ()


def chunk_document(
    document: ParsedDocument, token_counter: TokenCounter
) -> tuple[DocumentChunk, ...]:
    if document.root_identity is None:
        raise ValueError("parsed document requires a verified root identity")
    limits = _limits(token_counter)
    relative = CanonicalRelativePath(document.relative_path)
    doc_id = document_id(document.root_identity, relative)
    spans: list[tuple[int, int, tuple[str, ...]]] = []
    blocks = _coalesce_prose_blocks(
        document.blocks,
        document_text=document.normalized.text,
        counter=token_counter,
        limits=limits,
    )
    for block in blocks:
        spans.extend(
            _chunk_block(
                block,
                document_text=document.normalized.text,
                counter=token_counter,
                limits=limits,
            )
        )
    chunks: list[DocumentChunk] = []
    for index, (start, end, headings) in enumerate(spans):
        body = document.normalized.text[start:end]
        embedding = _embedding_text(headings, body)
        if _count(token_counter, headings, body) > limits.hard_cap:
            raise ValueError("chunk exceeds provider hard cap")
        chunks.append(
            DocumentChunk(
                root_uuid=document.root_identity.root_uuid,
                document_normalization_schema_id=document.normalized.schema_id,
                document_id=doc_id,
                document_revision=document.normalized.revision,
                chunk_schema_id=token_counter.chunk_schema_id,
                chunk_id=chunk_id(
                    doc_id,
                    document.normalized.revision,
                    token_counter.chunk_schema_id,
                    headings,
                    index,
                ),
                heading_path=headings,
                chunk_index=index,
                source_start_char=start,
                source_end_char=end,
                text=body,
                embedding_text=embedding,
                title=headings[-1] if headings else PathStem.from_relative(document.relative_path),
                tags=_tags(document),
                relative_path=document.relative_path,
                modified_at=document.modified_at,
                modified_at_ns=document.modified_at_ns,
                content_hash=hashlib.sha256(body.encode("utf-8")).hexdigest(),
            )
        )
    return tuple(chunks)


class PathStem:
    @staticmethod
    def from_relative(value: str) -> str:
        name = value.rsplit("/", 1)[-1]
        return name.rsplit(".", 1)[0]
