import asyncio
import tempfile
from collections import Counter
from pathlib import Path

import pytest
from hypothesis import given, settings, strategies as st

from copilot_service.knowledge.sparse import SparseCorpus, tokenize_bilingual


DOCUMENTS = ("doc-0", "doc-1", "doc-2", "doc-3")
TEXTS = (
    "DE-42 周四 alpha",
    "release 2026 本地化",
    "mixed 中英 beta beta",
    "project-code RC-7 deadline",
)
OPERATIONS = st.lists(
    st.tuples(
        st.sampled_from(("upsert", "delete")),
        st.sampled_from(DOCUMENTS),
        st.sampled_from(TEXTS),
    ),
    min_size=1,
    max_size=40,
)


@settings(max_examples=1_000, deadline=None, derandomize=True)
@given(OPERATIONS)
def test_arbitrary_update_order_preserves_df_ids_vectors_and_wal_reopen(
    operations,
) -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "index-state.sqlite3"
        corpus = SparseCorpus(path)
        active: dict[str, str] = {}
        highest_term_id = 0
        known_terms: dict[str, int] = {}
        for action, document, text in operations:
            if action == "upsert":
                corpus.upsert(document, text)
                active[document] = text
            else:
                corpus.delete(document)
                active.pop(document, None)
            fresh_df: Counter[str] = Counter()
            for current in active.values():
                fresh_df.update(set(tokenize_bilingual(current)))
            for term in set(known_terms) | set(fresh_df):
                assert corpus.document_frequency(term) == fresh_df[term]
            for term in fresh_df:
                term_id = corpus.term_id(term)
                assert term_id is not None
                prior = known_terms.setdefault(term, term_id)
                assert prior == term_id
                highest_term_id = max(highest_term_id, term_id)
            rows = corpus.term_rows()
            assert len({term_id for term_id, _token, _df in rows}) == len(rows)
            assert [term_id for term_id, _token, _df in rows] == sorted(
                term_id for term_id, _token, _df in rows
            )
            assert highest_term_id <= max((row[0] for row in rows), default=0)
            encoded = corpus.encode_query("DE-42 周四 release beta")
            assert encoded.indices == tuple(sorted(encoded.indices))
            assert corpus.integrity_check() == "ok"
            reopened = SparseCorpus(path).encode_query("DE-42 周四 release beta")
            assert reopened == encoded


@pytest.mark.asyncio
async def test_cancelled_activation_never_exposes_half_updated_df(tmp_path) -> None:
    corpus = SparseCorpus(tmp_path / "index-state.sqlite3")
    corpus.upsert("doc", "alpha")
    task = asyncio.create_task(asyncio.to_thread(corpus.upsert, "doc", "beta"))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert corpus.integrity_check() == "ok"
    state = (
        corpus.document_frequency("alpha"),
        corpus.document_frequency("beta"),
    )
    assert state in {(1, 0), (0, 1)}
