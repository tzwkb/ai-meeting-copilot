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
