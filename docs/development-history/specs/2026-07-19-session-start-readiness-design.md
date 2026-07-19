# Meeting startup readiness and persistent local knowledge identity

Date: 2026-07-19

## Context

The macOS debug app can report an active meeting even when the Python service rejected `start_session` with `knowledge_index_not_ready`. The Swift bridge currently treats a successful WebSocket write as server acceptance, starts audio capture, and leaves the UI active. Subsequent audio and lifecycle commands then fail with `session_not_active` or `session_mismatch`.

The selected local APFS knowledge directory also returns no Foundation `documentIdentifier`. The existing `launch_fallback` contract therefore creates a new root UUID and full vector index on every app launch. The same knowledge path has already accumulated duplicate identity records and duplicate Qdrant indexes.

The approved product choice is to prefer fast, persistent single-machine behavior: a fallback identity is reused while its canonical path and volume remain unchanged. A startup scan still reconciles all Markdown before a meeting can become active.

## Goals

- Reuse the same fallback root UUID and identity proof across app launches for the same canonical path on the same volume.
- Prevent audio capture and the active UI state until the service has accepted `start_session`.
- Retry the transient `knowledge_index_not_ready` rejection for at most 60 seconds.
- Surface every non-transient startup rejection immediately.
- Stop local capture and return to idle if the service reports `session_mismatch` or `session_not_active` for an established local meeting.
- Preserve the existing IPC protocol version and Python index schema.

## Non-goals

- No background indexing before the user presses Start.
- No index progress bar or per-file progress event.
- No new cross-platform identity kind in protocol version 1.
- No automatic deletion of unknown index directories during normal app startup.
- No change to E5, Qdrant, chunking, retrieval ranking, or LLM generation.

## Chosen design

### Persistent path-bound fallback identity

`KnowledgeRootIdentityController` keeps `document_identifier` as the preferred identity. When it is unavailable, selection follows this order:

1. Resolve and canonicalize the selected directory.
2. Search stored fallback records from newest to oldest for the same volume UUID and canonical path hash.
3. Reuse the complete stored identity pair: both `rootUUID` and `identityProofSHA256`.
4. If none exists, create the first fallback identity with the existing Swift-owned UUID and proof generation.
5. Remove every older fallback record for that volume and canonical path, then persist one refreshed record with the latest bookmark.

Reusing the complete UUID/proof pair is required because Python rejects a known UUID whose proof changes. A path match on another volume never reuses the identity. A path move without a stable `documentIdentifier` receives a new identity and full index.

This changes the fallback trust model deliberately: replacing a directory at the same path on the same volume is treated as the same knowledge root. The mandatory startup scan reconciles changed, added, and deleted Markdown before meeting acceptance, so stale content is not served to the meeting.

In operational terms, the same canonical path on the same volume reuses the UUID/proof pair and reconciles replacement content; a move or cross-volume transfer creates a new identity and rebuilds the index.

The wire identity remains `launch_fallback` for protocol compatibility. The user-facing warning becomes `root_identity_path_bound`, replacing the inaccurate `root_identity_not_persistent` wording.

### Server-acceptance startup barrier

`WebSocketIPCClient` gains one bounded session-start operation. It uses the ordered WebSocket stream and the existing heartbeat command:

1. Send `start_session` with one candidate session UUID.
2. Send a uniquely identified heartbeat immediately after it.
3. Wait for the matching `heartbeat_ack`. Python processes commands from this connection in order, so the ACK proves the preceding start command has completed.
4. If no error preceded the ACK, return accepted.
5. If every error preceding the ACK is `knowledge_index_not_ready`, clear that transient result, wait 50 milliseconds, and retry with the same session UUID.
6. If any other error preceded the ACK, fail immediately with that server code.
7. If acceptance has not occurred within 60 seconds, fail with `knowledge_index_start_timeout`.

Transient readiness errors used by the barrier may be recorded only in content-free service metrics. Those records contain no transcript, suggestion, Markdown, or other body text. The errors do not reach the UI event sink, do not mark the suggestion state degraded, and cannot precede rejected audio frames because capture remains inactive until acceptance. Other errors continue through the existing event path.

If the transport or protocol fails while this barrier is pending, that start attempt fails as `session_start_transport_lost`. The IPC client suppresses its normal automatic recovery callback for this one state, so startup failure and service recovery cannot concurrently replace the same runtime. The user can start again after deterministic teardown.

`MeetingServiceBridge` stores its session ID and calls `activateSession` only after the barrier succeeds. `MeetingSessionController` already starts capture after `service.startSession` returns, so no capture begins while indexing or after a rejected start. If startup fails, `abortSession` is a no-op because the bridge has not published a session ID.

### Session-desynchronization recovery

`session_mismatch` and `session_not_active` are terminal for the current local capture epoch. When either arrives while the local controller is starting, active, paused, ending, or in a storage error:

1. Stop capture and clear replay without sending another lifecycle command.
2. Clear the bridge and IPC client session state.
3. Tear down the inconsistent service connection.
4. Return the overlay controls to idle.
5. Keep the error code visible as diagnostic status without retaining a degraded suggestion card.

Recovery is idempotent. Repeated terminal events cannot start multiple teardown operations.
The recovery single-flight state also participates in every meeting and configuration action guard, and shutdown waits for it, so MainActor reentrancy cannot admit a new session while an older teardown is awaiting IPC or process cleanup.

## State flow

```text
Idle
  -> Starting
  -> configure_runtime accepted
  -> start_session + heartbeat barrier
       -> knowledge_index_not_ready: retry, remain Starting
       -> other rejection/timeout: no capture, return Error
       -> accepted: activate client session, start capture, enter Active

Active/Paused/Ending
  -> session_mismatch or session_not_active
  -> stop local capture
  -> clear session and service
  -> Idle with diagnostic status
```

## Migration

On the next knowledge-root reopen, duplicate fallback records with the same volume and canonical path are collapsed deterministically to the newest stored record. Its complete UUID/proof pair is preserved, allowing the most recently used Qdrant index to be reused.

Legacy index directories are not deleted by production startup. The known stale duplicate created during diagnosis may be removed separately after the rebuilt app proves that the retained identity is stable and its index contains the expected documents and points.

## Tests

### Platform identity tests

- Selecting a fallback root, constructing a new controller with a different launch ID, and reopening the bookmark preserves UUID and proof.
- Repeated selection removes duplicate fallback records for the same volume/path.
- The same path on another volume receives a new UUID.
- A stable `documentIdentifier` retains the existing move and replacement behavior.

### IPC startup tests

- `knowledge_index_not_ready` followed by the matching heartbeat ACK causes a retry.
- A later attempt with no error returns only after its matching ACK.
- Transient readiness errors are not delivered to the UI sink.
- Any other server error fails immediately and leaves audio sending inactive.
- Timeout and cancellation leave the client without an active session.
- A pending-start transport failure returns `session_start_transport_lost`, leaves audio inactive, and does not invoke concurrent automatic recovery.
- The Python gateway emits a rejected-start error before acknowledging the immediately following heartbeat on the ordered connection.

### Feature and app tests

- Capture does not start while service start acceptance is pending.
- A rejected start never starts capture and invokes only a no-op abort.
- A terminal session-desynchronization error stops capture, clears replay, and returns controls to idle.
- Repeated terminal errors perform only one teardown.
- Starting controls expose only a disabled Starting action; Pause, Draft now, and End remain absent.

### Pending end-to-end validation

The following Task 4B checks have not yet been run; this design records required evidence, not a passing result.

- Launch the rebuilt app against the real E5/Qdrant debug profile.
- Press Start immediately after launch.
- Observe Starting while the index scan runs and Active only after acceptance.
- A transient `knowledge_index_not_ready` may appear only in content-free service metrics while the barrier retries; confirm it never reaches the UI, never precedes a rejected audio frame, and is not followed by a lifecycle rejection with `session_mismatch`.
- Force a draft from a WorldQuant question and verify evidence resolves to the imported sublibrary.
- Require the first complete usable draft latency displayed by the App to be at most 2,000 ms.
- End the meeting and verify the UI returns to idle and a Markdown meeting record is saved.
- Relaunch the app and verify the same root UUID and index directory are reused without full embedding.

## Acceptance criteria

- The first Start after launch cannot create a frontend-only active session.
- No audio frame is sent before server acceptance.
- The current local knowledge root reuses one UUID across app restarts.
- The active index still reports 12 documents and 119 vector points before incremental changes.
- Start, Draft now, Pause/Resume, and End work in one real local session.
- The first complete usable draft in the real smoke is produced within 2,000 ms.
- Focused Swift tests, the full Swift package suite, Python tests affected by identity contracts, app build, code signing, and real local smoke tests pass.
