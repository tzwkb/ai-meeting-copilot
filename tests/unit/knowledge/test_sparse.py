import math

from copilot_service.knowledge.sparse import SparseCorpus, tokenize_bilingual


def test_bilingual_terms_preserve_codes_numbers_and_cjk_bigrams(tmp_path) -> None:
    corpus = SparseCorpus(tmp_path / "index-state.sqlite3")
    corpus.upsert("doc-1", "DE-42 周四 deliver 2026")
    vector = corpus.encode_query("DE-42 周四 2026")
    assert vector.indices == tuple(sorted(vector.indices))
    assert vector.indices
    assert all(value > 0 and math.isfinite(value) for value in vector.values)
    assert corpus.term_id("DE-42") is not None
    assert corpus.term_id("周四") is not None
    assert corpus.term_id("2026") is not None
    assert {"de-42", "周四", "deliver", "2026"} <= set(
        tokenize_bilingual("DE-42 周四 deliver 2026")
    )


def test_delete_updates_df_without_reusing_term_ids(tmp_path) -> None:
    corpus = SparseCorpus(tmp_path / "index-state.sqlite3")
    corpus.upsert("a", "术语 alpha")
    old_id = corpus.term_id("alpha")
    assert old_id is not None
    corpus.delete("a")
    corpus.upsert("b", "beta")
    beta_id = corpus.term_id("beta")
    assert beta_id is not None and beta_id > old_id
    assert corpus.document_frequency("alpha") == 0


def test_upsert_switches_document_frequency_transactionally(tmp_path) -> None:
    corpus = SparseCorpus(tmp_path / "index-state.sqlite3")
    corpus.upsert("a", "shared old")
    corpus.upsert("b", "shared stable")
    assert corpus.document_frequency("shared") == 2
    corpus.upsert("a", "replacement")
    assert corpus.document_frequency("shared") == 1
    assert corpus.document_frequency("old") == 0
    assert corpus.document_frequency("replacement") == 1
    assert corpus.integrity_check() == "ok"


def test_document_log_tf_and_query_smoothed_idf(tmp_path) -> None:
    corpus = SparseCorpus(tmp_path / "index-state.sqlite3")
    corpus.upsert("a", "alpha alpha common")
    corpus.upsert("b", "common beta")
    document = corpus.encode_documents(["alpha alpha common"])[0]
    query = corpus.encode_query("alpha common")
    document_values = dict(zip(document.indices, document.values, strict=True))
    query_values = dict(zip(query.indices, query.values, strict=True))
    alpha = corpus.term_id("alpha")
    common = corpus.term_id("common")
    assert alpha is not None and common is not None
    assert document_values[alpha] == math.log1p(2)
    assert query_values[alpha] > query_values[common]


def test_document_frequency_is_isolated_by_index_version(tmp_path) -> None:
    path = tmp_path / "index-state.sqlite3"
    first = SparseCorpus(path, index_version="v1")
    second = SparseCorpus(path, index_version="v2")
    first.upsert("a", "alpha common")
    second.upsert("b", "beta common")
    assert first.document_frequency("alpha") == 1
    assert first.document_frequency("beta") == 0
    assert second.document_frequency("alpha") == 0
    assert second.document_frequency("beta") == 1
