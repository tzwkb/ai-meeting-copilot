from __future__ import annotations

import asyncio
import json
import sqlite3
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar
from uuid import UUID

from copilot_service.vector.models import RevisionCommit


_T = TypeVar("_T")


@dataclass(frozen=True, slots=True)
class ActiveSnapshot:
    index_version: str
    active_revisions: Mapping[str, str]
    active_chunk_ids: frozenset[str]


@dataclass(frozen=True, slots=True)
class SparseCorpusSnapshot:
    active_document_count: int
    document_frequencies: Mapping[int, int]


@dataclass(frozen=True, slots=True)
class ReconcileReport:
    deleted_points: int
    deleted_revisions: int
    missing_active_points: int = 0
    repaired_documents: int = 0
    blocked_documents: int = 0
    complete: bool = True


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, timeout=30.0, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=FULL")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA busy_timeout=30000")
    return connection


def _initialize(path: Path, root_uuid: UUID | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with _connect(path) as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS schema_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS index_versions (
                index_version TEXT PRIMARY KEY,
                root_uuid TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 0 CHECK(active IN (0, 1))
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_active_index_version
                ON index_versions(active) WHERE active=1;
            CREATE TABLE IF NOT EXISTS documents (
                document_id TEXT PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS revisions (
                document_id TEXT NOT NULL,
                revision TEXT NOT NULL,
                index_version TEXT NOT NULL,
                chunk_ids_json TEXT NOT NULL,
                PRIMARY KEY(document_id, revision, index_version),
                FOREIGN KEY(document_id) REFERENCES documents(document_id) ON DELETE CASCADE,
                FOREIGN KEY(index_version) REFERENCES index_versions(index_version)
                    ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS active_revisions (
                index_version TEXT NOT NULL,
                document_id TEXT NOT NULL,
                revision TEXT NOT NULL,
                PRIMARY KEY(index_version, document_id),
                FOREIGN KEY(document_id, revision, index_version)
                    REFERENCES revisions(document_id, revision, index_version)
                    ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS terms (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token TEXT NOT NULL UNIQUE,
                document_frequency INTEGER NOT NULL DEFAULT 0
                    CHECK(document_frequency >= 0 AND document_frequency <= 4294967295)
            );
            CREATE TABLE IF NOT EXISTS revision_terms (
                document_id TEXT NOT NULL,
                revision TEXT NOT NULL,
                index_version TEXT NOT NULL,
                term_id INTEGER NOT NULL,
                term_count INTEGER NOT NULL CHECK(term_count > 0),
                PRIMARY KEY(document_id, revision, index_version, term_id),
                FOREIGN KEY(document_id, revision, index_version)
                    REFERENCES revisions(document_id, revision, index_version)
                    ON DELETE CASCADE,
                FOREIGN KEY(term_id) REFERENCES terms(id)
            );
            CREATE TABLE IF NOT EXISTS index_term_df (
                index_version TEXT NOT NULL,
                term_id INTEGER NOT NULL,
                document_frequency INTEGER NOT NULL DEFAULT 0
                    CHECK(document_frequency >= 0 AND document_frequency <= 4294967295),
                PRIMARY KEY(index_version, term_id),
                FOREIGN KEY(index_version) REFERENCES index_versions(index_version)
                    ON DELETE CASCADE,
                FOREIGN KEY(term_id) REFERENCES terms(id)
            );
            """
        )
        connection.execute(
            "INSERT OR IGNORE INTO schema_meta(key, value) VALUES('schema_version', '1')"
        )
        existing_schema = connection.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()
        if existing_schema is None or existing_schema["value"] != "1":
            raise ValueError("unsupported index-state schema version")
        if root_uuid is not None:
            root_value = str(root_uuid)
            existing_root = connection.execute(
                "SELECT value FROM schema_meta WHERE key='root_uuid'"
            ).fetchone()
            if existing_root is not None and existing_root["value"] != root_value:
                raise ValueError("root_identity_conflict: index state belongs to another root")
            connection.execute(
                "INSERT OR IGNORE INTO schema_meta(key, value) VALUES('root_uuid', ?)",
                (root_value,),
            )


def _update_document_frequency(
    connection: sqlite3.Connection,
    *,
    index_version: str,
    document_id: str,
    revision: str,
    delta: int,
) -> None:
    if delta not in {-1, 1}:
        raise ValueError("document-frequency delta must be -1 or 1")
    parameters = (document_id, revision, index_version)
    if delta > 0:
        term_ids = connection.execute(
            """
            SELECT term_id FROM revision_terms
            WHERE document_id=? AND revision=? AND index_version=?
            """,
            parameters,
        ).fetchall()
        connection.executemany(
            """
            INSERT INTO index_term_df(index_version, term_id, document_frequency)
            VALUES(?, ?, 1)
            ON CONFLICT(index_version, term_id)
            DO UPDATE SET document_frequency=document_frequency+1
            """,
            [(index_version, int(row["term_id"])) for row in term_ids],
        )
    else:
        expected_row = connection.execute(
            """
            SELECT COUNT(*) AS count FROM revision_terms
            WHERE document_id=? AND revision=? AND index_version=?
            """,
            parameters,
        ).fetchone()
        expected = int(expected_row["count"] if expected_row is not None else 0)
        updated = connection.execute(
            """
            UPDATE index_term_df SET document_frequency=document_frequency-1
            WHERE index_version=? AND term_id IN (
                SELECT term_id FROM revision_terms
                WHERE document_id=? AND revision=? AND index_version=?
            )
            """,
            (index_version, *parameters),
        )
        if updated.rowcount != expected:
            raise RuntimeError("versioned document frequency is inconsistent")
    connection.execute(
        f"""
        UPDATE terms SET document_frequency=document_frequency{delta:+d}
        WHERE id IN (
            SELECT term_id FROM revision_terms
            WHERE document_id=? AND revision=? AND index_version=?
        )
        """,
        parameters,
    )


async def _complete_thread(function: Callable[[], _T]) -> _T:
    task = asyncio.create_task(asyncio.to_thread(function))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await asyncio.shield(task)
        finally:
            raise


def _validate_commit(value: object) -> RevisionCommit:
    if not isinstance(value, RevisionCommit):
        raise TypeError("revision must be a RevisionCommit")
    return value


class IndexState:
    def __init__(self, path: Path, *, root_uuid: UUID | None = None) -> None:
        self.path = path
        self.root_uuid = root_uuid
        _initialize(path, root_uuid)

    async def ensure_terms(self, terms: Mapping[int, str]) -> None:
        def operation() -> None:
            with _connect(self.path) as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    for term_id, token in sorted(terms.items()):
                        if (
                            isinstance(term_id, bool)
                            or not isinstance(term_id, int)
                            or term_id <= 0
                            or term_id > 0xFFFFFFFF
                            or not isinstance(token, str)
                            or not token
                            or any(character.isspace() for character in token)
                            or unicodedata.normalize("NFKC", token).casefold() != token
                        ):
                            raise ValueError("term IDs must map uint32 values to canonical tokens")
                        existing = connection.execute(
                            "SELECT token FROM terms WHERE id=?", (term_id,)
                        ).fetchone()
                        if existing is not None and existing["token"] != token:
                            raise ValueError("term ID is already bound to another token")
                        token_owner = connection.execute(
                            "SELECT id FROM terms WHERE token=?", (token,)
                        ).fetchone()
                        if token_owner is not None and int(token_owner["id"]) != term_id:
                            raise ValueError("term token is already bound to another ID")
                        if existing is None:
                            highest = connection.execute(
                                "SELECT COALESCE(MAX(id), 0) AS id FROM terms"
                            ).fetchone()
                            if highest is not None and term_id <= int(highest["id"]):
                                raise ValueError("new term IDs must increase monotonically")
                        connection.execute(
                            "INSERT OR IGNORE INTO terms(id, token) VALUES(?, ?)",
                            (term_id, token),
                        )
                    connection.execute("COMMIT")
                except BaseException:
                    connection.execute("ROLLBACK")
                    raise

        await _complete_thread(operation)

    async def activate_index_version(self, index_version: str) -> str | None:
        if not index_version:
            raise ValueError("index version is required")

        def operation() -> str | None:
            with _connect(self.path) as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    exists = connection.execute(
                        "SELECT 1 FROM index_versions WHERE index_version=?",
                        (index_version,),
                    ).fetchone()
                    if exists is None:
                        raise ValueError("index version must be staged before activation")
                    previous_row = connection.execute(
                        "SELECT index_version FROM index_versions WHERE active=1"
                    ).fetchone()
                    previous = (
                        str(previous_row["index_version"])
                        if previous_row is not None
                        else None
                    )
                    if previous != index_version:
                        connection.execute("UPDATE index_versions SET active=0 WHERE active=1")
                        connection.execute(
                            "UPDATE index_versions SET active=1 WHERE index_version=?",
                            (index_version,),
                        )
                    connection.execute("COMMIT")
                    return previous
                except BaseException:
                    connection.execute("ROLLBACK")
                    raise

        return await _complete_thread(operation)

    async def ensure_index_version(self, index_version: str) -> None:
        if not index_version:
            raise ValueError("index version is required")

        def operation() -> None:
            root_value = str(self.root_uuid) if self.root_uuid is not None else "unbound"
            with _connect(self.path) as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    connection.execute(
                        """
                        INSERT OR IGNORE INTO index_versions(index_version, root_uuid)
                        VALUES(?, ?)
                        """,
                        (index_version, root_value),
                    )
                    stored = connection.execute(
                        "SELECT root_uuid FROM index_versions WHERE index_version=?",
                        (index_version,),
                    ).fetchone()
                    if stored is None or str(stored["root_uuid"]) != root_value:
                        raise ValueError("root_identity_conflict: index version root changed")
                    connection.execute("COMMIT")
                except BaseException:
                    connection.execute("ROLLBACK")
                    raise

        await _complete_thread(operation)

    async def active_index_version(self) -> str | None:
        def operation() -> str | None:
            with _connect(self.path) as connection:
                rows = connection.execute(
                    "SELECT index_version FROM index_versions WHERE active=1"
                ).fetchall()
                if len(rows) > 1:
                    raise RuntimeError("index state contains multiple active versions")
                return str(rows[0]["index_version"]) if rows else None

        return await _complete_thread(operation)

    async def stage_revision(
        self, revision: RevisionCommit, term_counts: Mapping[int, int]
    ) -> None:
        commit = _validate_commit(revision)
        validated_counts: dict[int, int] = {}
        for term_id, count in term_counts.items():
            if (
                isinstance(term_id, bool)
                or not isinstance(term_id, int)
                or term_id <= 0
                or term_id > 0xFFFFFFFF
                or isinstance(count, bool)
                or not isinstance(count, int)
                or count <= 0
            ):
                raise ValueError("revision term counts must be positive uint32 mappings")
            validated_counts[term_id] = count

        def operation() -> None:
            root_value = str(self.root_uuid) if self.root_uuid is not None else "unbound"
            with _connect(self.path) as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    connection.execute(
                        """
                        INSERT OR IGNORE INTO index_versions(index_version, root_uuid)
                        VALUES(?, ?)
                        """,
                        (commit.index_version, root_value),
                    )
                    stored_root = connection.execute(
                        "SELECT root_uuid FROM index_versions WHERE index_version=?",
                        (commit.index_version,),
                    ).fetchone()
                    if stored_root is None or stored_root["root_uuid"] != root_value:
                        raise ValueError("root_identity_conflict: index version root changed")
                    connection.execute(
                        "INSERT OR IGNORE INTO documents(document_id) VALUES(?)",
                        (commit.document_id,),
                    )
                    chunk_ids = json.dumps(
                        list(commit.chunk_ids), ensure_ascii=False, separators=(",", ":")
                    )
                    existing = connection.execute(
                        """
                        SELECT chunk_ids_json FROM revisions
                        WHERE document_id=? AND revision=? AND index_version=?
                        """,
                        (commit.document_id, commit.revision, commit.index_version),
                    ).fetchone()
                    if existing is not None:
                        rows = connection.execute(
                            """
                            SELECT term_id, term_count FROM revision_terms
                            WHERE document_id=? AND revision=? AND index_version=?
                            """,
                            (commit.document_id, commit.revision, commit.index_version),
                        ).fetchall()
                        stored_counts = {
                            int(row["term_id"]): int(row["term_count"]) for row in rows
                        }
                        if (
                            str(existing["chunk_ids_json"]) != chunk_ids
                            or stored_counts != validated_counts
                        ):
                            raise ValueError("revision identity cannot be rebound")
                        connection.execute("COMMIT")
                        return
                    connection.execute(
                        """
                        INSERT INTO revisions(document_id, revision, index_version, chunk_ids_json)
                        VALUES(?, ?, ?, ?)
                        """,
                        (commit.document_id, commit.revision, commit.index_version, chunk_ids),
                    )
                    for term_id, count in sorted(validated_counts.items()):
                        if connection.execute(
                            "SELECT 1 FROM terms WHERE id=?", (term_id,)
                        ).fetchone() is None:
                            raise ValueError("revision references an unknown persistent term ID")
                        connection.execute(
                            """
                            INSERT INTO revision_terms(
                                document_id, revision, index_version, term_id, term_count
                            ) VALUES(?, ?, ?, ?, ?)
                            """,
                            (
                                commit.document_id,
                                commit.revision,
                                commit.index_version,
                                term_id,
                                count,
                            ),
                        )
                    connection.execute("COMMIT")
                except BaseException:
                    connection.execute("ROLLBACK")
                    raise

        await _complete_thread(operation)

    async def activate_revision(
        self, document_id: str, revision: RevisionCommit
    ) -> str | None:
        commit = _validate_commit(revision)
        if commit.document_id != document_id:
            raise ValueError("activation document ID does not match revision")

        def operation() -> str | None:
            with _connect(self.path) as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    staged = connection.execute(
                        """
                        SELECT 1 FROM revisions
                        WHERE document_id=? AND revision=? AND index_version=?
                        """,
                        (document_id, commit.revision, commit.index_version),
                    ).fetchone()
                    if staged is None:
                        raise ValueError("revision must be staged before activation")
                    previous_row = connection.execute(
                        """
                        SELECT revision FROM active_revisions
                        WHERE index_version=? AND document_id=?
                        """,
                        (commit.index_version, document_id),
                    ).fetchone()
                    previous = str(previous_row["revision"]) if previous_row is not None else None
                    if previous == commit.revision:
                        connection.execute("COMMIT")
                        return previous
                    if previous is not None:
                        _update_document_frequency(
                            connection,
                            index_version=commit.index_version,
                            document_id=document_id,
                            revision=previous,
                            delta=-1,
                        )
                    connection.execute(
                        """
                        INSERT INTO active_revisions(index_version, document_id, revision)
                        VALUES(?, ?, ?)
                        ON CONFLICT(index_version, document_id)
                        DO UPDATE SET revision=excluded.revision
                        """,
                        (commit.index_version, document_id, commit.revision),
                    )
                    _update_document_frequency(
                        connection,
                        index_version=commit.index_version,
                        document_id=document_id,
                        revision=commit.revision,
                        delta=1,
                    )
                    connection.execute("COMMIT")
                    return previous
                except BaseException:
                    connection.execute("ROLLBACK")
                    raise

        return await _complete_thread(operation)

    async def active_snapshot(self, index_version: str) -> ActiveSnapshot:
        def operation() -> ActiveSnapshot:
            with _connect(self.path) as connection:
                connection.execute("BEGIN")
                rows = connection.execute(
                    """
                    SELECT active.document_id, active.revision, revisions.chunk_ids_json
                    FROM active_revisions AS active
                    JOIN revisions USING(index_version, document_id, revision)
                    WHERE active.index_version=?
                    ORDER BY active.document_id
                    """,
                    (index_version,),
                ).fetchall()
                active_revisions = {
                    str(row["document_id"]): str(row["revision"]) for row in rows
                }
                chunks = frozenset(
                    str(chunk)
                    for row in rows
                    for chunk in json.loads(row["chunk_ids_json"])
                )
                connection.execute("COMMIT")
                return ActiveSnapshot(index_version, active_revisions, chunks)

        return await _complete_thread(operation)

    async def active_revision(
        self, index_version: str, document_id: str
    ) -> RevisionCommit | None:
        if not index_version or not document_id:
            raise ValueError("index version and document ID are required")

        def operation() -> RevisionCommit | None:
            with _connect(self.path) as connection:
                row = connection.execute(
                    """
                    SELECT active.revision, revisions.chunk_ids_json
                    FROM active_revisions AS active
                    JOIN revisions USING(index_version, document_id, revision)
                    WHERE active.index_version=? AND active.document_id=?
                    """,
                    (index_version, document_id),
                ).fetchone()
            if row is None:
                return None
            return RevisionCommit(
                document_id=document_id,
                revision=str(row["revision"]),
                index_version=index_version,
                chunk_ids=tuple(str(value) for value in json.loads(row["chunk_ids_json"])),
            )

        return await _complete_thread(operation)

    async def sparse_snapshot(self) -> SparseCorpusSnapshot:
        def operation() -> SparseCorpusSnapshot:
            with _connect(self.path) as connection:
                connection.execute("BEGIN")
                count = connection.execute(
                    "SELECT COUNT(*) AS count FROM active_revisions"
                ).fetchone()
                rows = connection.execute(
                    "SELECT id, document_frequency FROM terms ORDER BY id"
                ).fetchall()
                connection.execute("COMMIT")
                return SparseCorpusSnapshot(
                    active_document_count=int(count["count"] if count is not None else 0),
                    document_frequencies={
                        int(row["id"]): int(row["document_frequency"]) for row in rows
                    },
                )

        return await _complete_thread(operation)

    async def reconcile(self, vector_store: Any) -> ReconcileReport:
        def inventory() -> tuple[dict[str, set[str]], dict[str, list[sqlite3.Row]]]:
            with _connect(self.path) as connection:
                versions = [
                    str(row["index_version"])
                    for row in connection.execute(
                        "SELECT index_version FROM index_versions ORDER BY index_version"
                    )
                ]
                active_by_version: dict[str, set[str]] = {}
                revisions_by_version: dict[str, list[sqlite3.Row]] = {}
                for version in versions:
                    rows = connection.execute(
                        """
                        SELECT revisions.chunk_ids_json
                        FROM active_revisions
                        JOIN revisions USING(index_version, document_id, revision)
                        WHERE active_revisions.index_version=?
                        """,
                        (version,),
                    ).fetchall()
                    active_by_version[version] = {
                        str(chunk)
                        for row in rows
                        for chunk in json.loads(row["chunk_ids_json"])
                    }
                    revisions_by_version[version] = connection.execute(
                        """
                        SELECT rowid, document_id, revision, chunk_ids_json
                        FROM revisions WHERE index_version=? ORDER BY rowid DESC
                        """,
                        (version,),
                    ).fetchall()
                return active_by_version, revisions_by_version

        active_before, revisions_by_version = await _complete_thread(inventory)
        stored_by_version: dict[str, set[str]] = {}
        for version in active_before:
            stored_by_version[version] = set(await vector_store.list_ids(version))

        def repair() -> tuple[int, int, int]:
            missing_active_points = 0
            repaired_documents = 0
            blocked_documents = 0
            with _connect(self.path) as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    active_rows = connection.execute(
                        """
                        SELECT active_revisions.index_version,
                               active_revisions.document_id,
                               active_revisions.revision,
                               revisions.chunk_ids_json,
                               revisions.rowid AS revision_rowid
                        FROM active_revisions
                        JOIN revisions USING(index_version, document_id, revision)
                        ORDER BY active_revisions.index_version, active_revisions.document_id
                        """
                    ).fetchall()
                    for active in active_rows:
                        version = str(active["index_version"])
                        document_id = str(active["document_id"])
                        current_revision = str(active["revision"])
                        current_rowid = int(active["revision_rowid"])
                        active_ids = {
                            str(item) for item in json.loads(active["chunk_ids_json"])
                        }
                        missing = active_ids - stored_by_version.get(version, set())
                        if not missing:
                            continue
                        missing_active_points += len(missing)
                        replacement: str | None = None
                        for candidate in revisions_by_version.get(version, []):
                            if (
                                str(candidate["document_id"]) != document_id
                                or str(candidate["revision"]) == current_revision
                                or int(candidate["rowid"]) >= current_rowid
                            ):
                                continue
                            candidate_ids = {
                                str(item)
                                for item in json.loads(candidate["chunk_ids_json"])
                            }
                            if candidate_ids <= stored_by_version.get(version, set()):
                                replacement = str(candidate["revision"])
                                break
                        _update_document_frequency(
                            connection,
                            index_version=version,
                            document_id=document_id,
                            revision=current_revision,
                            delta=-1,
                        )
                        if replacement is None:
                            connection.execute(
                                """
                                DELETE FROM active_revisions
                                WHERE index_version=? AND document_id=?
                                """,
                                (version, document_id),
                            )
                            blocked_documents += 1
                            continue
                        connection.execute(
                            """
                            UPDATE active_revisions SET revision=?
                            WHERE index_version=? AND document_id=?
                            """,
                            (replacement, version, document_id),
                        )
                        _update_document_frequency(
                            connection,
                            index_version=version,
                            document_id=document_id,
                            revision=replacement,
                            delta=1,
                        )
                        repaired_documents += 1
                    connection.execute("COMMIT")
                except BaseException:
                    connection.execute("ROLLBACK")
                    raise
            return missing_active_points, repaired_documents, blocked_documents

        missing_count, repaired_count, blocked_count = await _complete_thread(repair)

        active_after = {
            version: set((await self.active_snapshot(version)).active_chunk_ids)
            for version in active_before
        }
        deleted_points = 0
        for version, active_ids in active_after.items():
            orphaned = sorted(stored_by_version.get(version, set()) - active_ids)
            if orphaned:
                await vector_store.delete(version, orphaned)
                deleted_points += len(orphaned)

        def cleanup() -> int:
            with _connect(self.path) as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    cursor = connection.execute(
                        """
                        DELETE FROM revisions
                        WHERE NOT EXISTS (
                            SELECT 1 FROM active_revisions
                            WHERE active_revisions.index_version=revisions.index_version
                              AND active_revisions.document_id=revisions.document_id
                              AND active_revisions.revision=revisions.revision
                        )
                        """
                    )
                    connection.execute("COMMIT")
                    return max(cursor.rowcount, 0)
                except BaseException:
                    connection.execute("ROLLBACK")
                    raise

        deleted_revisions = await _complete_thread(cleanup)
        return ReconcileReport(
            deleted_points=deleted_points,
            deleted_revisions=deleted_revisions,
            missing_active_points=missing_count,
            repaired_documents=repaired_count,
            blocked_documents=blocked_count,
            complete=blocked_count == 0,
        )

    async def integrity_check(self) -> str:
        def operation() -> str:
            with _connect(self.path) as connection:
                result = connection.execute("PRAGMA integrity_check").fetchone()
                return str(result[0] if result is not None else "missing")

        return await _complete_thread(operation)


__all__ = [
    "ActiveSnapshot",
    "IndexState",
    "ReconcileReport",
    "SparseCorpusSnapshot",
]
