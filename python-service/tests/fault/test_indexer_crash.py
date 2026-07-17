from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from copilot_service.knowledge.index_state import IndexState
from copilot_service.knowledge.markdown_loader import MarkdownLoader
from copilot_service.knowledge.rwlock import AsyncRWLock
from copilot_service.retrieval.hybrid import HybridRetriever
from copilot_service.vector.qdrant_local import VersionedVectorStore
from tests.integration.knowledge.test_indexer import build_stack, query


UnsafeMutation = Callable[[Path, Path], None]


def malformed_utf8(note: Path, _tmp_path: Path) -> None:
    note.write_bytes(b"# Plan\n\xff\xfe")


def oversized_document(note: Path, _tmp_path: Path) -> None:
    note.write_bytes(b"# Plan\n" + b"x" * (10 * 1024 * 1024 + 1))


def oversized_frontmatter(note: Path, _tmp_path: Path) -> None:
    note.write_text("---\nvalue: " + "x" * 65_537 + "\n---\n# Plan\n", encoding="utf-8")


def symlink_document(note: Path, tmp_path: Path) -> None:
    target = tmp_path / "outside.md"
    target.write_text("# Plan\nSecret replacement", encoding="utf-8")
    note.unlink()
    note.symlink_to(target)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutation",
    [malformed_utf8, oversized_document, oversized_frontmatter, symlink_document],
)
async def test_unsafe_document_retains_old_revision(
    tmp_path: Path, mutation: UnsafeMutation
) -> None:
    stack = build_stack(tmp_path)
    note = stack.root / "plan.md"
    note.write_text("# Plan\nThursday delivery", encoding="utf-8")
    await stack.indexer.scan()
    before = await stack.state.active_revision(
        stack.indexer.index_version, stack.indexer.document_id(note)
    )

    mutation(note, tmp_path)
    result = await stack.indexer.apply_path(note)

    after = await stack.state.active_revision(
        stack.indexer.index_version, stack.indexer.document_id(note)
    )
    assert result.action == "error"
    assert result.error is not None
    assert after == before
    assert "Thursday" in (await query(stack, "delivery day"))[0].content
    assert "Secret replacement" not in repr(stack.indexer.status.last_error)
    await stack.indexer.aclose()


@pytest.mark.asyncio
async def test_output_directory_inside_root_is_never_indexed(tmp_path: Path) -> None:
    stack = build_stack(tmp_path)
    await stack.indexer.scan()
    meeting = stack.root / "meetings" / "meeting.md"
    meeting.parent.mkdir()
    meeting.write_text("# Meeting\nSecret generated output", encoding="utf-8")

    result = await stack.indexer.apply_path(meeting)

    assert result.action == "skipped"
    assert await query(stack, "Secret generated output") == []
    assert await stack.state.active_revision(
        stack.indexer.index_version, stack.indexer.document_id(meeting)
    ) is None
    await stack.indexer.aclose()


class AlwaysChangingLoader(MarkdownLoader):
    def __init__(self) -> None:
        super().__init__()
        self.loads = 0
        self.enabled = False

    def load(self, path: Path, **kwargs):
        document = super().load(path, **kwargs)
        if not self.enabled:
            return document
        self.loads += 1
        path.write_text(
            f"# Plan\nFriday delivery revision {self.loads}\n", encoding="utf-8"
        )
        return document


@pytest.mark.asyncio
async def test_file_changing_during_read_stops_after_three_retries(tmp_path: Path) -> None:
    loader = AlwaysChangingLoader()
    stack = build_stack(tmp_path, loader=loader)
    note = stack.root / "plan.md"
    note.write_text("# Plan\nThursday delivery", encoding="utf-8")
    seeded = await stack.indexer.scan()
    assert seeded.activated
    before = await stack.state.active_revision(
        stack.indexer.index_version, stack.indexer.document_id(note)
    )
    loader.enabled = True
    note.write_text("# Plan\nFriday delivery", encoding="utf-8")

    result = await stack.indexer.apply_path(note)

    after = await stack.state.active_revision(
        stack.indexer.index_version, stack.indexer.document_id(note)
    )
    assert result.action == "error"
    assert loader.loads == 4
    assert after == before
    assert "Thursday" in (await query(stack, "delivery day"))[0].content
    assert stack.indexer.status.last_error is not None
    assert stack.indexer.status.last_error.code == "unstable_read"
    await stack.indexer.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["embedding", "disk-full"])
async def test_embedding_or_disk_failure_keeps_old_revision(
    tmp_path: Path, failure: str
) -> None:
    stack = build_stack(tmp_path)
    note = stack.root / "plan.md"
    note.write_text("# Plan\nThursday delivery", encoding="utf-8")
    await stack.indexer.scan()
    before = await stack.state.active_revision(
        stack.indexer.index_version, stack.indexer.document_id(note)
    )
    note.write_text("# Plan\nFriday delivery", encoding="utf-8")
    if failure == "embedding":
        stack.embedding.fail_documents = True
    else:
        stack.backend.fail_upsert = True

    result = await stack.indexer.apply_path(note)

    after = await stack.state.active_revision(
        stack.indexer.index_version, stack.indexer.document_id(note)
    )
    assert result.action == "error"
    assert after == before
    stack.embedding.fail_documents = False
    stack.backend.fail_upsert = False
    assert "Thursday" in (await query(stack, "delivery day"))[0].content
    assert "secret content" not in repr(stack.indexer.status.last_error).casefold()
    await stack.indexer.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stage",
    [
        "before_stage",
        "after_stage",
        "after_upsert",
        "after_activation",
        "during_old_delete",
    ],
)
async def test_process_death_at_each_revision_stage_never_exposes_partial_revision(
    tmp_path: Path, stage: str
) -> None:
    stack = build_stack(tmp_path)
    note = stack.root / "plan.md"
    note.write_text("# Plan\nThursday delivery", encoding="utf-8")
    await stack.indexer.scan()
    note.write_text("# Plan\nFriday delivery", encoding="utf-8")

    with pytest.raises(RuntimeError, match="injected crash"):
        await stack.indexer.apply_path(
            note,
            crash_after=stage,
        )

    reopened_state = IndexState(
        stack.state.path,
        root_uuid=stack.indexer.root_identity.root_uuid,
    )
    reopened_lock = AsyncRWLock()
    restarted_store = VersionedVectorStore(
        backend=stack.backend,
        index_state=reopened_state,
        index_lock=reopened_lock,
    )
    await restarted_store.reconcile()
    restarted_retriever = HybridRetriever(
        vector_store=restarted_store,
        index_state=reopened_state,
        index_lock=reopened_lock,
        sparse_encoder=stack.sparse,
        index_version=stack.indexer.index_version,
        embedding_model_id=stack.embedding.provider_id,
        dimension=stack.embedding.dimension,
        evidence_threshold=0.0,
    )
    prepared = await stack.indexer.embed_query("delivery day")
    visible = await restarted_retriever.query(prepared)
    assert len(visible) == 1
    expected = "Friday" if stage in {"after_activation", "during_old_delete"} else "Thursday"
    assert expected in visible[0].content
    active = await reopened_state.active_revision(
        stack.indexer.index_version, stack.indexer.document_id(note)
    )
    assert active is not None
    assert {visible[0].chunk_id} <= set(active.chunk_ids)
    await restarted_store.aclose()
    await stack.indexer.aclose()
