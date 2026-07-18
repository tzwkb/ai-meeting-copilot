# Continuation cancellation rollback report

Date: 2026-07-18 (Asia/Shanghai)

## Status

DONE_WITH_EXTERNAL_GAP

Baseline: `7e36574 fix: harden meeting continuation boundaries`

## Root cause

`MeetingStore._continue_segment_locked()` first changed the old segment's end time,
next ID, and continuation reason, then crossed cancellation points in finalize save,
autosave stop/restart, filesystem rename, and new-segment save. Its rollback branches
handled a false autosave result and `OSError`, but `AutosaveScheduler` deliberately
re-raised `CancelledError`, so cancellation bypassed them. Cancellation of
`asyncio.to_thread()` also canceled only the await, not the running rename.

The result depended on the cancellation point: either a phantom persisted next link,
or a segment-2 store with segment-1 memory and no current `.inprogress.md` file.

## RED evidence

Tests were added before production changes for cancellation during:

- `continuation_finalize`;
- old-file rename;
- autosave restart after switching in-memory state;
- `continuation_start`;
- new-segment start followed by an injected rollback rename failure.

```text
cd python-service
uv run pytest \
  tests/integration/test_long_meeting_continuation.py::test_cancelled_rollover_restores_store_memory_and_files \
  tests/integration/test_long_meeting_continuation.py::test_cancelled_rollover_with_failed_rollback_poison_store -q
```

Result before production changes: `5 failed`.

- finalize and rename cases retained `next_segment_id=meeting-series-0002`;
- autosave-restart and start cases retained store segment 2 while memory stayed at 1;
- the rollback-failure case propagated raw `CancelledError` without attempting or
  reporting a fatal rollback failure.

## Fix

- Each critical rollover await now runs in a shielded child and settles before
  cancellation propagates. This includes autosave prepare/finalize/stop/restart/start,
  Markdown read, and both rename directions. A canceled `to_thread` await therefore
  cannot race a rollback while its filesystem thread is still running.
- Once the first metadata mutation begins, every `BaseException` enters one unified
  rollback. Rollback itself runs independently and cannot be interrupted by repeated
  caller cancellation.
- Rollback stops autosave, removes any new `.inprogress.md`, verifies that old archive
  and in-progress paths are unambiguous, renames the archive back when necessary,
  restores the exact original Markdown and in-memory segment snapshot, and restarts
  autosave. The original exception, including `CancelledError`, is then re-raised.
- If rollback cannot establish the old state, the store records
  `storage_continuation_rollback_failed`, stops autosave best-effort, raises a
  non-retryable `StorageCheckpointError`, and rejects subsequent mutations with the
  same fatal error. It never reports rollover success from an unknown state.

## GREEN evidence

Focused cancellation tests:

```text
5 passed in 0.21s
```

Original continuation tests plus new cancellation cases:

```text
uv run pytest tests/integration/test_long_meeting_continuation.py -q
20 passed in 0.35s
```

Each successful-cancellation case verifies the old file, metadata, store, and memory,
forces and restores a checkpoint with no phantom link, then retries the same boundary
through the coordinator and reaches aligned segment 2. The fatal case verifies that
the operation lock releases and a later append fails immediately with the non-retryable
fatal storage code.

Repeated rollover concurrency and cancellation run:

```text
20 repetitions × 10 test nodes = 200 passed
```

Storage/recovery/autosave/continuation regression:

```text
51 passed in 0.39s
```

Static verification:

```text
uv run ruff check src/copilot_service/storage/meeting_store.py \
  tests/integration/test_long_meeting_continuation.py
uv run mypy --strict src
git diff --check -- <two task files>
```

Results: scoped Ruff passed; strict mypy passed for 94 source files; scoped diff check
passed.

## External verification gap

A concurrent adaptive-quality task has an uncommitted change in
`tests/unit/orchestration/coordinator_fakes.py` that passes new `load_probe` arguments
to the not-yet-updated coordinator. The attempted broader focused run therefore
reported `71 passed, 7 failed`; all seven failures were the same unrelated constructor
`TypeError`. That file was not edited or staged here. Per task coordination, root will
run the aggregate full Python suite after the adaptive source/test pair is complete.

## Scope

This follow-up changes only `MeetingStore`, the long-meeting continuation integration
tests, and this report. It does not touch or stage adaptive-quality, Qdrant,
real-endpoint, native, credential, network, release, or packaging files.
