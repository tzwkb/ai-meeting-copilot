import hashlib
import json
import unicodedata
from dataclasses import dataclass
from typing import ClassVar


@dataclass(frozen=True, slots=True)
class NormalizedDocumentV1:
    text: str
    revision: str

    schema_id: ClassVar[str] = "normalized-document-v1"

    @property
    def content_sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()

    def source_span_sha256(self, start: int, end: int) -> str:
        if start < 0 or end <= start or end > len(self.text):
            raise ValueError("source span is outside normalized document")
        return hashlib.sha256(self.text[start:end].encode("utf-8")).hexdigest()

    @classmethod
    def from_bytes(cls, value: bytes) -> "NormalizedDocumentV1":
        text = value.decode("utf-8", errors="strict")
        if text.startswith("\ufeff"):
            text = text[1:]
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        text = unicodedata.normalize("NFC", text)
        canonical = json.dumps(
            [cls.schema_id, text], ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        return cls(text=text, revision=hashlib.sha256(canonical).hexdigest())
