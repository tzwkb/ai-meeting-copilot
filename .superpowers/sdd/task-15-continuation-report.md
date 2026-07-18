# Task 15 continuation report

## Status

DONE_WITH_CONCERNS

Baseline: `1499a28 feat: complete meeting copilot runtime slice`

## Root cause

`RealtimeCoordinator` persisted a final to `MeetingStore` before `MeetingMemory`
checked its segment capacity. At the hard cap, the boundary final was therefore already
in the old segment. In addition, both production `RuntimeManager` construction paths
created `MeetingMemory` without a continuation handler, so the memory boundary raised
`MeetingSegmentLimitReached` instead of rolling storage.

## RED

Command:

```text
cd python-service
uv run pytest tests/integration/test_long_meeting_continuation.py tests/unit/storage/test_meeting_recovery.py::test_legacy_markdown_without_continuation_metadata_uses_safe_defaults -q
```

Result: `6 failed`.

The failures were the expected missing behaviors:

- `MeetingMemory.prepare_append` did not exist.
- `MeetingStore.continue_segment` did not exist.
- recovered Markdown had no series/segment/link metadata.
- `RuntimeManager` supplied no production continuation handler.

No production code was changed before this RED run.

## Implementation

- Added a non-mutating pre-persistence capacity check at the meeting-memory boundary.
  Ordinary finals still persist store-first; a cap-triggering final rolls storage first
  and is then appended only to the new store and memory segment.
- Added transactional `MeetingStore.continue_segment`. It checkpoints linked old state,
  atomically renames the old `.inprogress.md`, starts and checkpoints the new segment,
  and rolls the old file and in-memory state back on finalize/start failure.
- Kept one live store, memory, coordinator, and runtime session object during rollover.
- Carried the ledger generation into the empty new segment so the boundary append
  advances monotonically rather than restarting at zero.
- Added bounded unique meeting IDs from the production runtime factory, plus a stable
  series ID, 1-based segment number, previous/next segment IDs, and normalized
  `meeting_memory_limit` reason in Markdown frontmatter.
- Preserved backward-compatible recovery defaults for Markdown without continuation
  fields and restored current segment metadata so it can continue again.
- Wired the handler for both new-session and recovered-session `RuntimeManager` paths.

## GREEN and verification

Initial focused GREEN:

```text
uv run pytest tests/integration/test_long_meeting_continuation.py tests/unit/storage/test_meeting_recovery.py::test_legacy_markdown_without_continuation_metadata_uses_safe_defaults -q
```

Result: `6 passed`.

Focused storage/orchestration/runtime regression:

```text
uv run pytest tests/unit/orchestration/test_coordinator.py tests/unit/orchestration/test_meeting_memory.py tests/unit/orchestration/test_memory_compactor.py tests/unit/storage/test_meeting_store.py tests/unit/storage/test_meeting_recovery.py tests/unit/storage/test_autosave.py tests/property/test_memory_compaction.py tests/integration/test_runtime_composition.py tests/integration/test_long_meeting_continuation.py -q
```

Result: `54 passed`.

Full Python suite, first run before unrelated concurrent vector-test edits appeared:

```text
uv run pytest -q
```

Result: `636 passed, 7 skipped, 2 warnings`. The warnings are the existing WebSockets
deprecated close-code property and Qdrant local payload-index limitation.

During final verification, another process added uncommitted changes to
`tests/integration/vector/test_qdrant_local.py` and
`src/copilot_service/vector/qdrant_local.py`. A second full-suite run with those
out-of-scope working-tree edits present reported `1 failed, 636 passed, 7 skipped`:
the newly added Qdrant concurrent stress test counted 69 query errors. Its isolated
retry still failed with 66 query errors. Those vector files are not part of this task,
were not edited or staged here, and are excluded from this commit.

Static verification:

```text
uv run ruff check .
uv run mypy --strict src
git diff --check
```

Results: Ruff passed; strict mypy passed for 94 source files; diff check passed.

## Focused coverage

- The cap-triggering final exists only in segment 2.
- Segment 1 is finalized and segment 2 remains `.inprogress.md`.
- Both directions of continuation metadata parse and recover.
- Ledger generation increases across the boundary.
- Finalize-stage and new-segment-start write failures retain old store and memory state.
- A recovered current segment preserves its series and can create segment 3.
- The production runtime supplies a callable continuation handler.
- Legacy Markdown without continuation fields recovers with safe segment-1 defaults.

## Risks and scope

- No external API, credential, release, packaging, or published artifact was touched.
- Final full-suite verification was affected by concurrent uncommitted vector changes;
  the required continuation-focused suite and all requested static gates remain green.
- Continuation reasons are intentionally restricted to the approved
  `meeting_memory_limit` value; adding another reason requires an explicit schema change.
- Segment rollover performs two durable Markdown writes plus one atomic rename. A true
  rollback-path filesystem failure is normalized as
  `storage_continuation_rollback_failed` rather than silently clearing memory.
