# Task 3 Report: Start Barrier Integration and Session Divergence Recovery

## Status

Implemented on `fix/session-start-readiness` from baseline `4bc8fad`.

The UI now remains in Starting with capture inactive until the service accepts `start_session`. Terminal `session_mismatch` and `session_not_active` events trigger one idempotent recovery that stops and clears local capture, deactivates IPC audio without sending a remote lifecycle command, tears down the runtime, clears suggestion state, and returns capture and controls to idle.

## Implementation

### Accepted-start publication and cancellation safety

- Made `MeetingServiceBridge` internal for App unit coverage.
- Replaced direct `start_session` send with the Task 2 `WebSocketIPCClient.startSession` acceptance barrier.
- Deferred both IPC activation and bridge `sessionID` publication until the barrier returns.
- Added cancellation checks after barrier acceptance and after cross-actor IPC activation.
- On cancellation or failure after activation, clears the bridge session and deactivates IPC so no audio window remains live.
- Replaced abort and successful finish cleanup with full IPC session deactivation.
- Added idempotent bridge-only `discardSession()` for service-loss recovery without `end_session`.

### Local and IPC discard

- Added idempotent `MeetingSessionController.discardAfterServiceLoss()`.
- It performs local `stop` then replay `clear`, sets state to idle, and sends no service lifecycle command.
- Added `WebSocketIPCClient.deactivateSession()` with detach-before-await semantics:
  - clears `activeSessionID`;
  - takes and nils the old `sendWindow`;
  - resets request, reset, resume, checkpoint, pause, and coalescing state;
  - awaits only the detached old window's `clear()`.
- Updated `close()` to deactivate audio before its first suspension while preserving the Task 2 overlapping-close operation set.

### Terminal session divergence recovery

- Added exact classification for `session_mismatch` and `session_not_active` only.
- Added `SessionDesynchronizationRecoveryGate` as a MainActor single-flight gate.
- Recovery order is fixed: cancel/await active action, discard local capture, discard bridge/IPC state, teardown runtime, publish cleared idle UI.
- Duplicate terminal errors while recovery is active do not start duplicate cleanup.
- `service_cleanup_failed` retains precedence over the terminal code after teardown.
- The recovery flag blocks start, pause/resume, end, force generation, configuration, language, recovered-meeting resume, and archive actions.
- `shutdown()` waits for in-flight divergence recovery before continuing.
- Terminal errors bypass `.failed`, so the suggestion state is cleared instead of left degraded.

### Starting UI

- Mapped `--ui-state starting` to capture `.idle` and controls `.starting`.
- Added UI coverage proving only the disabled Starting button exists; Start, Pause, Draft now, and End are absent.

## TDD Evidence

### RED

1. New App bridge acceptance test failed to compile because `MeetingServiceBridge` was private.
2. Local discard test failed to compile because `discardAfterServiceLoss()` was absent.
3. IPC test failed to compile because `deactivateSession()` was absent.
4. Bridge discard test failed to compile because `discardSession()` was absent.
5. App recovery tests failed to compile because terminal classification, recovery orchestration, gate, internal handler, and wait hook were absent.
6. Starting UI test failed because no Starting button existed and the fixture still exposed idle controls.

The capture-order test characterizes behavior already established by the earlier start-order work: while the gated service start is blocked, controller state is `.starting` and capture start count remains zero.

One supplied bridge assertion initially exposed UUID case-only noise: the encoded expected UUID was uppercase while the actual UUID was normalized lowercase. The assertion now normalizes both sides; the behavioral barrier assertion is unchanged.

### GREEN

- Bridge publication/rejection tests passed after switching to the acceptance barrier.
- Local capture discard, IPC deactivate, and blocked-close audio rejection tests passed after minimal implementations.
- Bridge cancellation/discard tests passed after activation-safe cleanup.
- Classification, ordered recovery, gate idempotence, and real-controller UI clearing tests passed after App recovery integration.
- Starting UI test passed after fixture mapping.

## Final Verification

- `swift test --package-path native/Packages/MeetingCopilotKit --filter 'MeetingSessionControllerTests|WebSocketIPCClientTests'`
  - 33 tests, 0 failures.
  - Includes all Task 2 start/close race tests.
- `xcodebuild test -project native/MeetingCopilot.xcodeproj -scheme MeetingCopilotUnitTests -destination 'platform=macOS'`
  - 44 tests, 0 failures.
- `xcodebuild test -project native/MeetingCopilot.xcodeproj -scheme MeetingCopilot -destination 'platform=macOS' -only-testing:MeetingCopilotUITests/MeetingCopilotUITests/testStartingShowsOnlyDisabledStartingControl`
  - 1 test, 0 failures.
- `git diff --check`
  - passed.

## Self-review

- Changes are limited to the eight Task 3 source/test files.
- No identity or Python files were modified.
- The SDD ledger was not modified.
- Audio deactivation does not write shared window state after awaiting old-window cleanup, so actor reentrancy cannot erase a newly activated window.
- `closeOperations` remains a set of operation IDs; one completed close cannot reopen starts while another close is still in flight.
- Terminal recovery publishes idle only after teardown and preserves a teardown cleanup failure code.

## Concerns

No functional concerns found. Xcode emitted host-environment diagnostics about the missing debugger version and Core Graphics context teardown during UI/App tests; all requested tests completed with zero failures.

---

# Task 3 Follow-up: Terminal Recovery Fencing

## Root Cause

`MeetingRuntimeController.recoverService()` launched an untracked task. A terminal `session_mismatch` or `session_not_active` could complete teardown and publish idle while that older task was still suspended; its later timeout or success path could then overwrite the terminal UI and runtime state.

Checkpoint recovery also lacked explicit ownership for manually resumed recovered meetings. A late `checkpoint_restored` event could therefore update checkpoint state and satisfy a newer wait after the original resume had been cancelled.

## Implementation

- Added a MainActor single-flight service-recovery task gate and made terminal recovery cancel and await the tracked recovery before publishing final idle state.
- Added runtime-generation fencing to asynchronous supervisor, capture, recovery, and IPC event callbacks. Events from a torn-down runtime are ignored.
- Invalidated the runtime generation synchronously when terminal divergence is received and before scheduled teardown.
- Kept terminal cleanup ordered: cancel active work, discard local capture, deactivate/discard bridge state, await stale recovery, tear down, then publish final UI.
- Added explicit recovered-meeting resume ownership in `WebSocketIPCClient`; unmatched or cancelled late checkpoint restores are dropped without mutating checkpoint state or reaching the event sink.
- Added cancellation cleanup for recovered-meeting ownership in `MeetingServiceBridge`.

## TDD Evidence

### RED

1. The IPC ownership tests first failed to compile because the recovered-meeting resume API did not exist. After the minimal send wrapper was added, the stale restore test failed because `lastCheckpoint` became non-nil and the event sink received the late event.
2. The real-controller terminal test first failed to compile because controller injection and tracked service-recovery hooks did not exist.
3. The stale-runtime event assertion first failed to compile because no generation-bound runtime event sink existed.
4. The cancelled recovered-resume test first failed to compile because the ownership cancellation API did not exist.

### GREEN

- The real-controller regression now proves terminal recovery stops and clears active capture, waits for a cancellation-ignoring recovery task, and retains the final terminal idle UI after that stale task completes.
- A separate test proves service recovery is single-flight.
- IPC tests prove deactivation drops a late checkpoint restore, explicit manual resume owns the matching restore, and cancellation removes that ownership.
- Existing Task 2 start and close race coverage remains green in the focused package run.

## Final Verification

- `swift test --package-path native/Packages/MeetingCopilotKit --filter 'MeetingSessionControllerTests|WebSocketIPCClientTests'`
  - 36 tests, 0 failures.
- `xcodebuild test -quiet -project native/MeetingCopilot.xcodeproj -scheme MeetingCopilotUnitTests -destination 'platform=macOS'`
  - exited 0.
- Starting UI first run and two retries did not reach the UI assertion. Xcode reported `DebuggerLLDB.DebuggerVersionStore.StoreError: no debugger version`; the detailed retry timed out activating the app while it was in `Running Background` at `MeetingCopilotUITests.swift:116`. This is recorded as an environment-blocked UI check, not a passing test.
- `git diff --check`
  - passed.

## Scope

- Modified only Task 3 App/IPC source and test files plus this report.
- Did not modify the SDD ledger, Python, identity, retrieval, or LLM files.
