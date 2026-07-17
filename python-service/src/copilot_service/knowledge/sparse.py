from __future__ import annotations

import hashlib
import importlib
import json
import math
import re
import sqlite3
import unicodedata
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from copilot_service.knowledge.index_state import (
    _connect,
    _initialize,
    _update_document_frequency,
)
from copilot_service.vector.models import SparseVector


SPARSE_SCHEMA_VERSION = 1
SPARSE_MODEL_ID = "bilingual-lexical-v1"
_TOKEN_PATTERN = re.compile(
    r"[A-Za-z]+(?:-[A-Za-z0-9]+)+|[A-Za-z]+|\d+(?:[.,]\d+)*|"
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+"
)
_CJK = re.compile(r"^[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+$")


def _jieba() -> Any:
    try:
        return importlib.import_module("jieba")
    except ImportError as error:
        raise RuntimeError("jieba is required for bilingual sparse tokenization") from error


def tokenize_bilingual(text: str) -> tuple[str, ...]:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    tokens: list[str] = []
    for match in _TOKEN_PATTERN.finditer(normalized):
        value = match.group(0)
        if _CJK.fullmatch(value) is None:
            tokens.append(value)
            continue
        segmented = [
            token.strip()
            for token in _jieba().cut(value, cut_all=False)
            if token.strip()
        ]
        tokens.extend(segmented or [value])
        tokens.extend(value[index : index + 2] for index in range(len(value) - 1))
    return tuple(tokens)


def _normalized_term(term: str) -> str:
    normalized = unicodedata.normalize("NFKC", term).casefold().strip()
    if not normalized or any(character.isspace() for character in normalized):
        raise ValueError("term must normalize to one non-empty token")
    return normalized


class SparseCorpus:
    def __init__(self, path: Path, *, index_version: str = "default") -> None:
        if not index_version:
            raise ValueError("sparse index version is required")
        self.path = path
        self.index_version = index_version
        _initialize(path, None)

    def _ensure_terms(
        self, connection: sqlite3.Connection, counts: Counter[str]
    ) -> dict[str, int]:
        result: dict[str, int] = {}
        for token in sorted(counts):
            connection.execute("INSERT OR IGNORE INTO terms(token) VALUES(?)", (token,))
            row = connection.execute("SELECT id FROM terms WHERE token=?", (token,)).fetchone()
            if row is None:
                raise RuntimeError("persistent term insertion failed")
            term_id = int(row["id"])
            if term_id > 0xFFFFFFFF:
                raise OverflowError("persistent sparse term ID exceeds uint32")
            result[token] = term_id
        return result

    def term_counts(self, text: str) -> dict[int, int]:
        counts = Counter(tokenize_bilingual(text))
        with _connect(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                terms = self._ensure_terms(connection, counts)
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
        return {terms[token]: count for token, count in counts.items()}

    def upsert(self, document_id: str, text: str) -> str:
        if not document_id:
            raise ValueError("document ID is required")
        normalized = unicodedata.normalize("NFKC", text)
        revision = hashlib.sha256(
            json.dumps(
                [SPARSE_MODEL_ID, normalized], ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
        ).hexdigest()
        counts = Counter(tokenize_bilingual(normalized))
        with _connect(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                term_ids = self._ensure_terms(connection, counts)
                connection.execute(
                    """
                    INSERT OR IGNORE INTO index_versions(index_version, root_uuid, active)
                    VALUES(?, 'unbound', 0)
                    """,
                    (self.index_version,),
                )
                connection.execute(
                    """
                    UPDATE index_versions SET active=1
                    WHERE index_version=?
                      AND NOT EXISTS(SELECT 1 FROM index_versions WHERE active=1)
                    """,
                    (self.index_version,),
                )
                connection.execute(
                    "INSERT OR IGNORE INTO documents(document_id) VALUES(?)", (document_id,)
                )
                connection.execute(
                    """
                    INSERT OR IGNORE INTO revisions(
                        document_id, revision, index_version, chunk_ids_json
                    ) VALUES(?, ?, ?, '[]')
                    """,
                    (document_id, revision, self.index_version),
                )
                connection.execute(
                    """
                    DELETE FROM revision_terms
                    WHERE document_id=? AND revision=? AND index_version=?
                    """,
                    (document_id, revision, self.index_version),
                )
                connection.executemany(
                    """
                    INSERT INTO revision_terms(
                        document_id, revision, index_version, term_id, term_count
                    ) VALUES(?, ?, ?, ?, ?)
                    """,
                    [
                        (document_id, revision, self.index_version, term_ids[token], count)
                        for token, count in sorted(counts.items())
                    ],
                )
                previous = connection.execute(
                    """
                    SELECT revision FROM active_revisions
                    WHERE index_version=? AND document_id=?
                    """,
                    (self.index_version, document_id),
                ).fetchone()
                previous_revision = str(previous["revision"]) if previous is not None else None
                if previous_revision != revision:
                    if previous_revision is not None:
                        _update_document_frequency(
                            connection,
                            index_version=self.index_version,
                            document_id=document_id,
                            revision=previous_revision,
                            delta=-1,
                        )
                    connection.execute(
                        """
                        INSERT INTO active_revisions(index_version, document_id, revision)
                        VALUES(?, ?, ?)
                        ON CONFLICT(index_version, document_id)
                        DO UPDATE SET revision=excluded.revision
                        """,
                        (self.index_version, document_id, revision),
                    )
                    _update_document_frequency(
                        connection,
                        index_version=self.index_version,
                        document_id=document_id,
                        revision=revision,
                        delta=1,
                    )
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
        return revision

    def delete(self, document_id: str) -> str | None:
        with _connect(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                previous = connection.execute(
                    """
                    SELECT revision FROM active_revisions
                    WHERE index_version=? AND document_id=?
                    """,
                    (self.index_version, document_id),
                ).fetchone()
                if previous is None:
                    connection.execute("COMMIT")
                    return None
                revision = str(previous["revision"])
                _update_document_frequency(
                    connection,
                    index_version=self.index_version,
                    document_id=document_id,
                    revision=revision,
                    delta=-1,
                )
                connection.execute(
                    "DELETE FROM active_revisions WHERE index_version=? AND document_id=?",
                    (self.index_version, document_id),
                )
                connection.execute("COMMIT")
                return revision
            except BaseException:
                connection.execute("ROLLBACK")
                raise

    def encode_documents(self, texts: Sequence[str]) -> tuple[SparseVector, ...]:
        if not texts:
            return ()
        return tuple(self._document_vector(text) for text in texts)

    def _document_vector(self, text: str) -> SparseVector:
        counts = self.term_counts(text)
        indices = tuple(sorted(counts))
        return SparseVector(
            indices=indices,
            values=tuple(math.log1p(counts[index]) for index in indices),
        )

    def encode_query(self, text: str) -> SparseVector:
        counts = Counter(tokenize_bilingual(text))
        if not counts:
            return SparseVector((), ())
        with _connect(self.path) as connection:
            rows = connection.execute(
                """
                SELECT terms.id, terms.token,
                       COALESCE(index_term_df.document_frequency, 0) AS document_frequency
                FROM terms
                LEFT JOIN index_term_df
                  ON index_term_df.term_id=terms.id
                 AND index_term_df.index_version=?
                """,
                (self.index_version,),
            ).fetchall()
            active = connection.execute(
                "SELECT COUNT(*) AS count FROM active_revisions WHERE index_version=?",
                (self.index_version,),
            ).fetchone()
        terms = {
            str(row["token"]): (int(row["id"]), int(row["document_frequency"]))
            for row in rows
        }
        document_count = int(active["count"] if active is not None else 0)
        values: dict[int, float] = {}
        for token, count in counts.items():
            item = terms.get(token)
            if item is None:
                continue
            term_id, df = item
            idf = math.log((document_count + 1) / (df + 1)) + 1
            value = math.log1p(count) * idf
            if value > 0 and math.isfinite(value):
                values[term_id] = value
        indices = tuple(sorted(values))
        return SparseVector(indices, tuple(values[index] for index in indices))

    def term_id(self, term: str) -> int | None:
        normalized = _normalized_term(term)
        with _connect(self.path) as connection:
            row = connection.execute(
                "SELECT id FROM terms WHERE token=?", (normalized,)
            ).fetchone()
        return int(row["id"]) if row is not None else None

    def document_frequency(self, term: str) -> int:
        normalized = _normalized_term(term)
        with _connect(self.path) as connection:
            row = connection.execute(
                """
                SELECT COALESCE(index_term_df.document_frequency, 0) AS document_frequency
                FROM terms
                LEFT JOIN index_term_df
                  ON index_term_df.term_id=terms.id
                 AND index_term_df.index_version=?
                WHERE terms.token=?
                """,
                (self.index_version, normalized),
            ).fetchone()
        return int(row["document_frequency"]) if row is not None else 0

    def term_rows(self) -> tuple[tuple[int, str, int], ...]:
        with _connect(self.path) as connection:
            rows = connection.execute(
                """
                SELECT terms.id, terms.token,
                       COALESCE(index_term_df.document_frequency, 0) AS document_frequency
                FROM terms
                LEFT JOIN index_term_df
                  ON index_term_df.term_id=terms.id
                 AND index_term_df.index_version=?
                ORDER BY terms.id
                """,
                (self.index_version,),
            ).fetchall()
        return tuple(
            (int(row["id"]), str(row["token"]), int(row["document_frequency"]))
            for row in rows
        )

    def integrity_check(self) -> str:
        with _connect(self.path) as connection:
            result = connection.execute("PRAGMA integrity_check").fetchone()
        return str(result[0] if result is not None else "missing")


class SparseEncoder:
    model_id = SPARSE_MODEL_ID
    schema_version = SPARSE_SCHEMA_VERSION

    def __init__(self, corpus: SparseCorpus) -> None:
        self._corpus = corpus

    @property
    def index_version(self) -> str:
        return self._corpus.index_version

    def term_counts(self, text: str) -> dict[int, int]:
        return self._corpus.term_counts(text)

    def encode_documents(self, texts: Sequence[str]) -> tuple[SparseVector, ...]:
        return self._corpus.encode_documents(texts)

    def encode_query(self, text: str) -> SparseVector:
        return self._corpus.encode_query(text)


__all__ = [
    "SPARSE_MODEL_ID",
    "SPARSE_SCHEMA_VERSION",
    "SparseCorpus",
    "SparseEncoder",
    "SparseVector",
    "tokenize_bilingual",
]
