import hashlib
import json
import re
from dataclasses import asdict, dataclass

from copilot_service.knowledge.root_identity import (
    CanonicalRelativePath,
    KnowledgeRootIdentityV1,
)


_SHA256 = re.compile(r"[0-9a-f]{64}")
_IMMUTABLE_REVISION = re.compile(r"[0-9a-f]{40,64}")


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def document_id(
    root: KnowledgeRootIdentityV1, relative_path: CanonicalRelativePath
) -> str:
    identity = json.dumps(
        [root.schema_version, str(root.root_uuid), relative_path.value],
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return _digest(identity)


@dataclass(frozen=True, slots=True)
class ChunkSchemaSpec:
    schema_version: int
    provider_model_id: str
    provider_revision: str
    tokenizer_revision: str
    tokenizer_config_sha256: str
    document_normalization_schema_id: str
    document_prefix: str
    unicode_normalization: str
    chunk_algorithm: str
    target_min_tokens: int
    target_max_tokens: int
    overlap_tokens: int
    hard_cap_tokens: int
    heading_format_version: str
    table_rule_version: str
    code_fence_rule_version: str

    def __post_init__(self) -> None:
        if self.schema_version < 1 or isinstance(self.schema_version, bool):
            raise ValueError("chunk schema version must be a positive integer")
        if not self.provider_model_id:
            raise ValueError("provider model ID is required")
        for name, value in (
            ("provider", self.provider_revision),
            ("tokenizer", self.tokenizer_revision),
        ):
            if _IMMUTABLE_REVISION.fullmatch(value) is None:
                raise ValueError(f"{name} revision must be a full immutable revision")
        if _SHA256.fullmatch(self.tokenizer_config_sha256) is None:
            raise ValueError("tokenizer config hash must be SHA-256")
        if self.unicode_normalization not in {"NFC", "NFKC"}:
            raise ValueError("unsupported chunk Unicode normalization")
        if not (
            0 < self.target_min_tokens <= self.target_max_tokens <= self.hard_cap_tokens
            and 0 <= self.overlap_tokens < self.target_max_tokens
        ):
            raise ValueError("invalid chunk token limits")
        for value in (
            self.document_normalization_schema_id,
            self.chunk_algorithm,
            self.heading_format_version,
            self.table_rule_version,
            self.code_fence_rule_version,
        ):
            if not value:
                raise ValueError("chunk identity fields cannot be empty")

    @property
    def chunk_schema_id(self) -> str:
        canonical = json.dumps(
            asdict(self), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        return _digest(canonical)


def chunk_id(
    document: str,
    revision: str,
    chunk_schema_id: str,
    headings: tuple[str, ...],
    document_index: int,
) -> str:
    identity = json.dumps(
        [document, revision, chunk_schema_id, list(headings), document_index],
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return _digest(identity)
