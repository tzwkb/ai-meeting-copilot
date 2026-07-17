from __future__ import annotations

from collections.abc import Hashable, Sequence
from typing import TypeVar


Item = TypeVar("Item", bound=Hashable)


def reciprocal_rank_fusion(
    rankings: Sequence[Sequence[Item]], *, k: int = 60
) -> list[tuple[Item, float]]:
    if k <= 0:
        raise ValueError("RRF k must be positive")
    scores: dict[Item, float] = {}
    best_rank: dict[Item, int] = {}
    first_seen: dict[Item, int] = {}
    seen_order = 0
    for ranking in rankings:
        per_ranking: set[Item] = set()
        for rank, item in enumerate(ranking, start=1):
            if item in per_ranking:
                continue
            per_ranking.add(item)
            if item not in first_seen:
                first_seen[item] = seen_order
                seen_order += 1
            best_rank[item] = min(best_rank.get(item, rank), rank)
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank)
    return sorted(
        scores.items(),
        key=lambda pair: (-pair[1], best_rank[pair[0]], first_seen[pair[0]], str(pair[0])),
    )
