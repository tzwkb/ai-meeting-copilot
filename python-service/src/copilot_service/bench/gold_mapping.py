import hashlib
import unicodedata
from dataclasses import dataclass
from pathlib import PurePosixPath

from copilot_service.knowledge.normalization import NormalizedDocumentV1


def canonical_source_path(value: str) -> str:
    if not value or "\\" in value or "\x00" in value or value.startswith("/"):
        raise ValueError("source path must be a canonical POSIX relative path")
    normalized = unicodedata.normalize("NFC", value)
    parts = PurePosixPath(normalized).parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise ValueError("source path contains an unsafe component")
    canonical = "/".join(parts)
    if canonical != normalized:
        raise ValueError("source path must be canonical")
    return canonical


def canonical_path_collisions(paths: list[str]) -> set[str]:
    seen: set[str] = set()
    collisions: set[str] = set()
    for path in paths:
        canonical = canonical_source_path(path)
        if canonical in seen:
            collisions.add(canonical)
        seen.add(canonical)
    return collisions


@dataclass(frozen=True, slots=True)
class GoldSpan:
    normalization_schema_id: str
    source_path: str
    document_revision: str
    heading_path: tuple[str, ...]
    start: int
    end: int
    span_sha256: str

    @classmethod
    def create(
        cls,
        document: NormalizedDocumentV1,
        source_path: str,
        heading_path: tuple[str, ...],
        start: int,
        end: int,
    ) -> "GoldSpan":
        if start < 0 or end <= start or end > len(document.text):
            raise ValueError("gold span must be a non-empty in-range half-open code-point range")
        span = document.text[start:end]
        return cls(
            normalization_schema_id=document.schema_id,
            source_path=canonical_source_path(source_path),
            document_revision=document.revision,
            heading_path=tuple(unicodedata.normalize("NFC", item) for item in heading_path),
            start=start,
            end=end,
            span_sha256=hashlib.sha256(span.encode("utf-8")).hexdigest(),
        )


@dataclass(frozen=True, slots=True)
class CandidateChunk:
    chunk_id: str
    normalization_schema_id: str
    source_path: str
    document_revision: str
    heading_path: tuple[str, ...]
    start: int
    end: int

    def __post_init__(self) -> None:
        if self.start < 0 or self.end <= self.start:
            raise ValueError("chunk span must be a non-empty half-open code-point range")


@dataclass(frozen=True, slots=True)
class GoldMappingResult:
    relevant_chunk_ids: tuple[str, ...]
    unmapped_gold: int

    @property
    def blocked(self) -> bool:
        return self.unmapped_gold > 0


def is_relevant_chunk(gold: GoldSpan, chunk: CandidateChunk) -> bool:
    if (
        chunk.normalization_schema_id != gold.normalization_schema_id
        or chunk.source_path != gold.source_path
        or chunk.document_revision != gold.document_revision
        or chunk.heading_path != gold.heading_path
    ):
        return False
    coverage = max(0, min(chunk.end, gold.end) - max(chunk.start, gold.start)) / (
        gold.end - gold.start
    )
    return coverage >= 0.80


def map_gold_spans(
    gold_spans: list[GoldSpan], candidate_chunks: list[CandidateChunk]
) -> GoldMappingResult:
    relevant: list[str] = []
    unmapped = 0
    for gold in gold_spans:
        matches = [chunk.chunk_id for chunk in candidate_chunks if is_relevant_chunk(gold, chunk)]
        if not matches:
            unmapped += 1
        for chunk_id in matches:
            if chunk_id not in relevant:
                relevant.append(chunk_id)
    return GoldMappingResult(tuple(relevant), unmapped)
