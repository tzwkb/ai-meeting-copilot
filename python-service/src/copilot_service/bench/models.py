from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal


@dataclass(frozen=True, slots=True)
class AsrCandidate:
    name: str
    cer_percent: float
    wer_percent: float
    term_recall_percent: float
    first_usable_partial_p95_ms: float
    final_p95_ms: float
    early_cut_percent: float
    rss_slope_mb_min: float


@dataclass(frozen=True, slots=True)
class RetrievalCandidate:
    name: str
    chinese_recall_at_5_percent: float
    english_recall_at_5_percent: float
    mixed_recall_at_5_percent: float
    citation_accuracy_percent: float
    no_evidence_warning_percent: float
    query_embedding_p95_ms: float

    @property
    def macro_recall_at_5_percent(self) -> float:
        return (
            self.chinese_recall_at_5_percent
            + self.english_recall_at_5_percent
            + self.mixed_recall_at_5_percent
        ) / 3.0


VectorStoreKind = Literal["qdrant-client-local", "qdrant-edge-py", "qdrant-server"]


@dataclass(frozen=True, slots=True)
class VectorStoreCandidate:
    name: str
    kind: VectorStoreKind
    query_p95_ms: float
    update_visibility_failures: int
    query_errors: int
    rss_mb: float


@dataclass(frozen=True, slots=True)
class GateDecision:
    status: str
    winner: str | None
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CandidateResult:
    name: str
    timings: dict[str, dict[str, float]]
    quality_metrics: dict[str, float]
    resource_metrics: dict[str, float]
    failing_sample_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class BenchmarkRun:
    stage: str
    started_at: datetime
    environment: dict[str, Any]
    metrics: dict[str, Any]
    gate: dict[str, Any]
    selected_artifact: dict[str, Any]
