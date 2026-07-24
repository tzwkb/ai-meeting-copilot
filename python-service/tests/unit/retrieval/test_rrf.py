from copilot_service.retrieval.rrf import reciprocal_rank_fusion


def test_rrf_rewards_documents_present_in_both_lists() -> None:
    fused = reciprocal_rank_fusion([["a", "b"], ["b", "c"]], k=60)
    assert fused[0][0] == "b"
    assert {item[0] for item in fused} == {"a", "b", "c"}


def test_rrf_ignores_duplicate_items_within_one_ranking() -> None:
    fused = reciprocal_rank_fusion([["a", "a", "b"], ["b"]], k=60)
    assert [item for item, _ in fused] == ["b", "a"]


def test_rrf_requires_positive_k() -> None:
    try:
        reciprocal_rank_fusion([["a"]], k=0)
    except ValueError as error:
        assert "positive" in str(error)
    else:
        raise AssertionError("zero RRF k must fail")
