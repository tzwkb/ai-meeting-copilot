# Task 15 continuation hardening report

Date: 2026-07-18 (Asia/Shanghai)

## Status

DONE

Review baseline: `f0819c5 fix: continue long meetings across segments`

Fix starting point: `8c6175d fix: serialize qdrant local operations`

## RED evidence

No continuation production file was changed before the first two RED runs.

```text
cd python-service
uv run pytest tests/unit/orchestration/test_meeting_memory.py::test_restore_ignores_live_caps_and_never_invokes_continuation_handler -q
```

Result: `1 failed`. Recovery invoked the live continuation handler and recorded
`meeting_memory_limit`.

```text
uv run pytest tests/integration/test_long_meeting_continuation.py -q
```

Result: `8 failed, 4 passed`. The failures reproduced the reviewed defects:

- a transcript appended during rollover disappeared from the new segment;
- late suggestion and memory writes were acknowledged despite being discarded;
- an external checkpoint could target the archived `.inprogress.md` path;
- one oversized final rolled twice and split store from memory;
- a context-ineligible final bypassed the persisted-store cap;
- recovery exposed no historical ID chain and runtime reused segment 1's ID.

Additional self-review regressions were also added RED-first:

- duplicate current-segment documents: `1 failed`, because recovery accepted both;
- concurrent rollovers using one next ID: `1 failed`, because the uniqueness check
  ran before the serialization lock;
- production `RecoveryCatalog`: `1 failed`, because it returned only segment 3 in
  `known_segment_ids` and bypassed `MeetingStore.restore` chain resolution.

## Implementation

- Replaced the rollover-only lock with one operation lock shared by transcript,
  suggestion, memory snapshot, language, checkpoint, pause, finalize, stop, and
  rollover operations. Autosave's callback takes only the state lock; it never
  recursively takes the operation lock. The lock order is operation → autosave write
  lock → state lock, with no state lock held while awaiting autosave.
- Transcript writes that arrive during rollover wait and persist in the new segment.
  Suggestion and memory-snapshot writes capture their origin segment and return false
  after a rollover instead of acknowledging discarded old-segment state. External
  checkpoints wait and write only the current path.
- Added a single-use append reservation between memory preflight and insertion. A
  boundary final is checked once, and an indivisible oversized final is admitted to
  an empty new segment without a second rollover.
- Restored memory through an internal insertion path that never invokes the live
  continuation handler or live caps, then applied the exact recovered generation and
  segment number.
- Added persisted-store event and byte bounds. Every final is checked, including
  context-ineligible echo finals. Such finals can roll the shared store/memory segment
  but are never inserted into memory recall.
- Persisted recovery now resolves and validates the complete bidirectional chain:
  unique documents and IDs, series root, adjacent segment numbers, symmetric links,
  and consistent continuation reason. Both `MeetingStore.restore` and the production
  IPC `RecoveryCatalog.restore` use the same resolver.
- Recovery reserves every historical ID in both `MeetingStore` and `RuntimeManager`.
  The uniqueness check runs inside the operation lock, so concurrent rollovers cannot
  reuse an ID. Rollback restores the prior ID set and transcript-byte count.

## GREEN evidence

```text
uv run pytest tests/integration/test_long_meeting_continuation.py -q
```

Result: `15 passed`.

```text
uv run pytest tests/unit/orchestration/test_coordinator.py tests/unit/orchestration/test_meeting_memory.py tests/unit/orchestration/test_memory_compactor.py tests/unit/storage/test_meeting_store.py tests/unit/storage/test_meeting_recovery.py tests/unit/storage/test_autosave.py tests/property/test_memory_compaction.py tests/integration/test_runtime_composition.py tests/integration/test_long_meeting_continuation.py tests/unit/test_config.py -q
```

Result: `73 passed`.

```text
uv run mypy --strict src
```

Result: `Success: no issues found in 94 source files`.

Task-scoped Ruff and `git diff --check` passed.

## Full-suite coordination

The first run while the concurrent Qdrant task was still editing its regression
reported `678 passed, 7 skipped, 1 failed`; that test observed only 63 of 100 updates
finishing during queries. Full Ruff likewise found its temporary unused import. Those
files were neither edited nor staged here.

Fresh final verification after the Qdrant task committed:

```text
uv run pytest -q
```

Result: `679 passed, 7 skipped, 2 warnings in 31.23s`. The warnings are the existing
WebSockets close-code deprecation and Qdrant Local payload-index notice.

```text
uv run ruff check .
uv run mypy --strict src
git diff --check
```

Results: full Ruff passed; strict mypy passed for 94 source files; diff check passed.

The five rollover concurrency regressions also passed in 10 consecutive runs
(`50 passed` total), with one-second deadlock timeouts in each test.

## Scope and risks

- No Qdrant, real-endpoint, native, credential, network, release, or packaging file was
  edited or staged by this task.
- Recovery reads safe Markdown candidates under the configured meetings root to build
  the chain. A missing, malformed, duplicate, looping, or asymmetric linked document
  fails closed rather than permitting ID reuse.
- One final may exceed the byte cap when it is indivisible and the segment is empty;
  the following final rolls normally. The event is never split or evicted.
