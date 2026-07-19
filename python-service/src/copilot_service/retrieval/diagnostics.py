from __future__ import annotations

from dataclasses import dataclass

from copilot_service.vector.models import SourceRef


@dataclass(frozen=True, slots=True)
class RetrievalDiagnostic:
    sequence: int
    query_sha256: str
    snapshot_sha256: str
    dense_top_score: float | None
    sparse_top_score: float | None
    gate_passed: bool


@dataclass(frozen=True, slots=True)
class DiagnosticRetrievalResult:
    sources: tuple[SourceRef, ...]
    diagnostic: RetrievalDiagnostic | None


__all__ = ["DiagnosticRetrievalResult", "RetrievalDiagnostic"]
