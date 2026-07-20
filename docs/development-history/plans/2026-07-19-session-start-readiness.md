# Reliable Meeting Startup Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the macOS app reuse its local knowledge index across launches, wait for server acceptance before capturing audio, and recover safely from session-state divergence.

**Architecture:** Swift persists the newest complete fallback UUID/proof pair for a canonical path on one volume. `WebSocketIPCClient` owns a bounded ordered start/heartbeat barrier; the App bridge publishes a session only after that barrier succeeds. A terminal service-session error invokes one idempotent local cleanup path that stops capture before clearing IPC and runtime state.

**Tech Stack:** Swift 6, Swift Concurrency actors, XCTest, WebSocket protocol v1, Python 3.12, pytest, macOS 14.2, XcodeGen, Xcode, local E5 ONNX, Qdrant Local.

## Global Constraints

- Keep protocol version 1 and the Python index schema unchanged.
- Keep `document_identifier` as the preferred root identity.
- A fallback root is reusable only when both volume UUID and NFC canonical path SHA-256 match.
- Reuse the complete stored `rootUUID` and `identityProofSHA256`; never recompute one without the other.
- Treat replacement at the same canonical path on the same volume as the same root; the mandatory startup scan reconciles its contents.
- Retry only `knowledge_index_not_ready`, for at most 60 seconds.
- Wait 50 milliseconds between readiness retries; never spin on `Task.yield()` alone.
- Do not capture or send audio before server acceptance.
- Do not expose transient readiness errors to the suggestion UI.
- A transport or protocol failure during pending start fails that attempt as `session_start_transport_lost` and suppresses concurrent automatic service recovery.
- Treat `session_mismatch` and `session_not_active` as terminal for the current local capture epoch.
- Do not change E5, Qdrant, chunking, retrieval ranking, or LLM generation.
- Preserve the existing Debug-only credential path and never print or move credential contents.

---

### Task 1: Persist and Migrate the Path-Bound Knowledge Identity

**Files:**
- Modify: `native/Packages/MeetingCopilotKit/Sources/CopilotPlatform/KnowledgeRootIdentityController.swift`
- Modify: `native/Packages/MeetingCopilotKit/Tests/CopilotPlatformTests/KnowledgeRootIdentityControllerTests.swift`
- Modify: `python-service/src/copilot_service/knowledge/root_identity.py`
- Modify: `python-service/tests/unit/knowledge/test_root_identity.py`
- Modify: `python-service/tests/integration/knowledge/test_indexer.py`
- Modify: `contracts/protocol-v1.md`

**Interfaces:**
- Consumes: persisted `[StoredKnowledgeRootIdentity]` in append order, where the last matching entry is newest.
- Produces: unchanged public `select(_:)` and `reopen(bookmarkData:)`; fallback warning `root_identity_path_bound`; one stored fallback entry per volume/path.

- [ ] **Step 1: Replace the old cross-launch fallback expectation with a failing persistence test**

Replace `testFallbackIdentityIsReusedOnlyWithinOneLaunch` with:

```swift
func testFallbackIdentityReusesUUIDAndProofAcrossControllerRestart() throws {
    let store = MemoryIdentityStore()
    let resolver = FakeRootResolver(
        volume: volumeA,
        documentIdentifier: nil,
        canonicalPath: "/network-vault"
    )
    let firstController = makeController(
        resolver: resolver, store: store, launch: "aaaaaaaa"
    )
    let first = try firstController.select(URL(fileURLWithPath: "/network-vault"))
    let restarted = makeController(
        resolver: resolver, store: store, launch: "bbbbbbbb"
    )
    let reopened = try restarted.reopen(bookmarkData: first.bookmarkData)

    XCTAssertEqual(reopened.identity.rootUUID, first.identity.rootUUID)
    XCTAssertEqual(
        reopened.identity.identityProofSHA256,
        first.identity.identityProofSHA256
    )
    XCTAssertEqual(reopened.warningCode, "root_identity_path_bound")
}
```

- [ ] **Step 2: Run the focused Swift test and verify RED**

```bash
swift test --package-path native/Packages/MeetingCopilotKit \
  --filter KnowledgeRootIdentityControllerTests/testFallbackIdentityReusesUUIDAndProofAcrossControllerRestart
```

Expected: FAIL because the restarted controller returns a different UUID/proof and `root_identity_not_persistent`.

- [ ] **Step 3: Implement complete-pair reuse without duplicate migration yet**

In the fallback branch of `select(_:)`, replace launch-memory-only lookup with newest stored lookup:

```swift
let existing = records.reversed().first {
    $0.identityKind == .launchFallback
        && $0.volumeUUID == snapshot.volumeUUID
        && $0.canonicalPathSHA256 == pathHash
}
let rootUUID = existing?.rootUUID ?? UUID()
let proof = existing?.identityProofSHA256 ?? Self.sha256([
    "launch_bound_fallback_v1",
    launchID.uuidString.lowercased(),
    snapshot.volumeUUID.uuidString.lowercased(),
    path,
])
```

Build the refreshed record from that pair, set `warning = "root_identity_path_bound"`, and remove the now-unused `launchFallbacks` property. Leave the old proof-only removal in place until the next RED test.

- [ ] **Step 4: Run the focused Swift test and verify GREEN**

Run the Step 2 command again. Expected: 1 test passes.

- [ ] **Step 5: Add a failing duplicate-collapse migration test**

Add:

```swift
func testFallbackSelectionKeepsNewestIdentityAndCollapsesDuplicates() throws {
    let store = MemoryIdentityStore()
    let resolver = FakeRootResolver(
        volume: volumeA,
        documentIdentifier: nil,
        canonicalPath: "/network-vault"
    )
    let firstController = makeController(
        resolver: resolver, store: store, launch: "aaaaaaaa"
    )
    let first = try firstController.select(URL(fileURLWithPath: "/network-vault"))
    let old = try XCTUnwrap(try store.load().first)
    let newestUUID = UUID(uuidString: "33333333-3333-3333-3333-333333333333")!
    let newestProof = String(repeating: "f", count: 64)
    let newest = StoredKnowledgeRootIdentity(
        rootUUID: newestUUID,
        volumeUUID: volumeA,
        identityKind: .launchFallback,
        identityProofSHA256: newestProof,
        canonicalPathSHA256: first.identity.canonicalPathSHA256,
        canonicalPath: "/network-vault",
        bookmarkData: Data("newest".utf8)
    )
    let unrelated = StoredKnowledgeRootIdentity(
        rootUUID: UUID(uuidString: "44444444-4444-4444-4444-444444444444")!,
        volumeUUID: volumeB,
        identityKind: .launchFallback,
        identityProofSHA256: String(repeating: "e", count: 64),
        canonicalPathSHA256: String(repeating: "d", count: 64),
        canonicalPath: "/other-vault",
        bookmarkData: Data("other".utf8)
    )
    try store.save([old, unrelated, newest])

    let restarted = makeController(
        resolver: resolver, store: store, launch: "bbbbbbbb"
    )
    let selected = try restarted.reopen(bookmarkData: newest.bookmarkData)
    let stored = try store.load()
    let matching = stored.filter {
        $0.identityKind == .launchFallback
            && $0.volumeUUID == volumeA
            && $0.canonicalPathSHA256 == first.identity.canonicalPathSHA256
    }

    XCTAssertEqual(selected.identity.rootUUID, newestUUID)
    XCTAssertEqual(selected.identity.identityProofSHA256, newestProof)
    XCTAssertEqual(selected.bookmarkData, Data("/network-vault".utf8))
    XCTAssertEqual(matching.map(\.rootUUID), [newestUUID])
    XCTAssertTrue(stored.contains(unrelated))
}
```

- [ ] **Step 6: Run the migration test and verify RED**

```bash
swift test --package-path native/Packages/MeetingCopilotKit \
  --filter KnowledgeRootIdentityControllerTests/testFallbackSelectionKeepsNewestIdentityAndCollapsesDuplicates
```

Expected: FAIL because both same-volume/path records remain stored.

- [ ] **Step 7: Collapse all legacy duplicates for the selected volume/path**

Replace fallback proof-only removal with:

```swift
records.removeAll {
    $0.identityKind == .launchFallback
        && $0.volumeUUID == snapshot.volumeUUID
        && $0.canonicalPathSHA256 == pathHash
}
```

Append only the refreshed newest record after removal.

- [ ] **Step 8: Add cross-volume and stale-bookmark regression coverage**

Add `testFallbackSamePathOnDifferentVolumeGetsNewIdentity`: select `/network-vault` on `volumeA`, change the fake resolver to `volumeB`, create a new controller, select the same path, and assert UUID/proof differ while both volume records remain. Rename the stale-bookmark test to `testStaleBookmarkRefreshUsesPathBoundFallback`, expect `root_identity_path_bound`, and keep `createCount == 1`.

- [ ] **Step 9: Run all platform identity tests and verify GREEN**

```bash
swift test --package-path native/Packages/MeetingCopilotKit \
  --filter KnowledgeRootIdentityControllerTests
```

Expected: all identity tests pass, including unchanged `documentIdentifier` move/replacement tests.

- [ ] **Step 10: Write the failing Python warning-contract test**

Replace `test_fallback_launches_require_new_swift_owned_identity` with:

```python
def test_fallback_identity_reports_path_bound_warning(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    registry = KnowledgeRootIdentityRegistry(tmp_path / "registry.json")
    identity = identity_for(root, identity_kind="launch_fallback", proof="c" * 64)
    first = registry.accept(identity, root)
    restarted = registry.accept(identity, root)
    assert first.warning == "root_identity_path_bound"
    assert restarted.warning == "root_identity_path_bound"
    assert not first.preexisting
    assert restarted.preexisting
```

- [ ] **Step 11: Run the Python warning test and verify RED**

```bash
cd python-service
.venv/bin/pytest \
  tests/unit/knowledge/test_root_identity.py::test_fallback_identity_reports_path_bound_warning -q
```

Expected: FAIL because Python still returns `root_identity_not_persistent`.

- [ ] **Step 12: Change the Python fallback warning and protocol documentation**

Change the registry warning string to `root_identity_path_bound`. Update `contracts/protocol-v1.md` to state:

```text
document_identifier requires a non-null volume_uuid. launch_fallback keeps a null
wire volume_uuid; the macOS identity store binds and reuses the complete UUID/proof
pair by local volume UUID plus NFC canonical-path SHA-256. A same-volume replacement
at the same path is reconciled by the mandatory startup scan.
```

- [ ] **Step 13: Add a no-reembedding regression test**

In `FakeEmbedding`, add `document_embedding_calls = 0` and increment it once per `embed_documents` invocation. Add `test_second_unchanged_scan_performs_no_document_embedding`: create one Markdown file, scan once, record the positive call count and active snapshot, scan again, then assert the call count and active snapshot are unchanged. This supplies an automated content-free proof that a reused index does not re-embed unchanged documents.

- [ ] **Step 14: Run Task 1 regression and commit**

```bash
swift test --package-path native/Packages/MeetingCopilotKit \
  --filter KnowledgeRootIdentityControllerTests
cd python-service
.venv/bin/pytest tests/unit/knowledge/test_root_identity.py tests/unit/test_config.py -q
.venv/bin/pytest \
  tests/integration/knowledge/test_indexer.py::test_second_unchanged_scan_performs_no_document_embedding -q
cd ..
git diff --check
git add native/Packages/MeetingCopilotKit/Sources/CopilotPlatform/KnowledgeRootIdentityController.swift \
  native/Packages/MeetingCopilotKit/Tests/CopilotPlatformTests/KnowledgeRootIdentityControllerTests.swift \
  python-service/src/copilot_service/knowledge/root_identity.py \
  python-service/tests/unit/knowledge/test_root_identity.py \
  python-service/tests/integration/knowledge/test_indexer.py contracts/protocol-v1.md
git commit -m "fix: persist path-bound knowledge identity"
```

Expected: focused Swift and Python tests pass; commit contains only identity contract changes.

---

### Task 2: Add the Ordered Server-Acceptance Barrier

**Files:**
- Modify: `native/Packages/MeetingCopilotKit/Sources/CopilotIPC/WebSocketIPCClient.swift`
- Modify: `native/Packages/MeetingCopilotKit/Tests/CopilotIPCTests/WebSocketIPCClientTests.swift`
- Modify: `python-service/tests/integration/ipc/test_gateway.py`

**Interfaces:**
- Consumes: ordered `start_session`, `heartbeat`, `error`, and `heartbeat_ack` protocol messages.
- Produces: `WebSocketIPCClient.startSession(sessionID:meetingTitle:language:) async throws`; no local audio session activation.

- [ ] **Step 1: Add failing barrier tests**

Add tests named:

```swift
func testSessionStartRetriesReadinessAndAcceptsOnlyAfterMatchingAck() async throws
func testSessionStartIgnoresUnmatchedHeartbeatAck() async throws
func testSessionStartSurfacesNonTransientErrorImmediately() async throws
func testSessionStartTimeoutLeavesAudioInactive() async throws
func testCancelledSessionStartClearsBarrierAndLeavesAudioInactive() async throws
```

The primary retry test must:

```swift
let sessionID = UUID()
let transport = RecordingWebSocketTransport()
let sink = EventRecorder()
let client = WebSocketIPCClient(
    transport: transport,
    eventSink: { event in await sink.record(event) },
    sessionStartTimeout: .seconds(1),
    sessionStartPollInterval: .milliseconds(1),
    sessionStartRetryInterval: .milliseconds(1)
)
let start = Task {
    try await client.startSession(
        sessionID: sessionID,
        meetingTitle: "Daily",
        language: "auto"
    )
}
try await waitForSentCount(2, transport: transport)
let first = try textObjects(await transport.sent)
let firstHeartbeat = try XCTUnwrap(first[1]["heartbeat_id"] as? String)
await client.handleIncoming(.text(serverError("knowledge_index_not_ready")))
await client.handleIncoming(.text(heartbeatAck(firstHeartbeat)))
try await waitForSentCount(4, transport: transport)
let second = try textObjects(await transport.sent)
let secondHeartbeat = try XCTUnwrap(second[3]["heartbeat_id"] as? String)
XCTAssertEqual(first[0]["session_id"] as? String, second[2]["session_id"] as? String)
XCTAssertNotEqual(firstHeartbeat, secondHeartbeat)
await client.handleIncoming(.text(heartbeatAck(secondHeartbeat)))
try await start.value
let forwarded = await sink.events
XCTAssertFalse(forwarded.contains { event in
    guard case let .error(value) = event else { return false }
    return value.code == "knowledge_index_not_ready"
})
```

Use a wrong heartbeat ID before the correct ID in the unmatched-ACK test. Inject `credential_unavailable` in the non-transient test, expect `.serverRejected("credential_unavailable")`, and assert the sink received that error exactly once. Use a 20 ms timeout with no incoming event in the timeout test, then assert `sendAudioFrame` throws `.sessionNotActive`. In the cancellation test, cancel and await the start task before injecting an old readiness error; assert the later error reaches the sink, proving the barrier was cleared. Add a transport-loss test that injects a binary protocol violation while start is pending and asserts `.serverRejected("session_start_transport_lost")`, no recovery-handler call, and inactive audio. Add a 120 ms retry-bound test with the production 50 ms retry interval and assert no more than three attempts (six control messages) are sent.

Add deterministic helpers `waitForSentCount`, `textObjects`, `heartbeatAck`, and `serverError` beside the existing test helpers.

- [ ] **Step 2: Run barrier tests and verify RED**

```bash
swift test --package-path native/Packages/MeetingCopilotKit \
  --filter WebSocketIPCClientTests/testSessionStart
```

Expected: compile failure because the initializer policy parameters and `startSession` do not exist.

- [ ] **Step 3: Add the bounded pending-start state**

Add:

```swift
private struct PendingSessionStart: Sendable {
    let sessionID: UUID
    let heartbeatID: String
    var acknowledged = false
    var errorCodes: [String] = []
    var transportLost = false
}

private let sessionStartTimeout: Duration
private let sessionStartPollInterval: Duration
private let sessionStartRetryInterval: Duration
private var pendingSessionStart: PendingSessionStart?
```

Extend the initializer with defaults `.seconds(60)`, `.milliseconds(10)`, and `.milliseconds(50)` so existing callers remain source-compatible.

- [ ] **Step 4: Implement the minimal ordered barrier**

Implement:

```swift
public func startSession(
    sessionID: UUID,
    meetingTitle: String,
    language: String
) async throws {
    let clock = ContinuousClock()
    let deadline = clock.now.advanced(by: sessionStartTimeout)
    defer { pendingSessionStart = nil }
    while clock.now < deadline {
        try Task.checkCancellation()
        let heartbeatID = UUID().uuidString.lowercased()
        pendingSessionStart = PendingSessionStart(
            sessionID: sessionID,
            heartbeatID: heartbeatID
        )
        do {
            try await send(.startSession(
                sessionID: sessionID,
                meetingTitle: meetingTitle,
                language: language
            ))
            try await send(.heartbeat(
                heartbeatID: heartbeatID,
                clientMonotonicNanos: DispatchTime.now().uptimeNanoseconds
            ))
        } catch {
            throw WebSocketIPCClientError.serverRejected(
                "session_start_transport_lost"
            )
        }
        while clock.now < deadline {
            try Task.checkCancellation()
            guard let pending = pendingSessionStart else {
                throw WebSocketIPCClientError.serverRejected(
                    "knowledge_index_start_timeout"
                )
            }
            if pending.transportLost {
                throw WebSocketIPCClientError.serverRejected(
                    "session_start_transport_lost"
                )
            }
            if let fatal = pending.errorCodes.first(where: {
                $0 != "knowledge_index_not_ready"
            }) {
                throw WebSocketIPCClientError.serverRejected(fatal)
            }
            if pending.acknowledged {
                if pending.errorCodes.isEmpty { return }
                break
            }
            try await Task.sleep(for: sessionStartPollInterval)
        }
        try await Task.sleep(for: sessionStartRetryInterval)
    }
    throw WebSocketIPCClientError.serverRejected("knowledge_index_start_timeout")
}
```

In `handle(.heartbeatAck)`, mark only the matching pending barrier acknowledged while preserving normal heartbeat bookkeeping. In `handle(.error)`, append to a pending barrier; return before the UI sink for `knowledge_index_not_ready`, but continue forwarding and set rejection state for every other code. In `requestRecovery`, when a start barrier exists, set its `transportLost` flag before setting `.recovering`; close the transport but skip `recoveryHandler` for that attempt. Ensure `connect`, `close`, success, failure, and cancellation clear `pendingSessionStart`.

- [ ] **Step 5: Add a Python ordered-stream contract test**

Extend `FakeGatewayApplication` in `python-service/tests/integration/ipc/test_gateway.py` with `command_errors: dict[str, str]` and raise `RuntimeConfigurationError(code)` before returning command events. Add `test_rejected_start_error_precedes_matching_heartbeat_ack`: after hello/configure, send `start_session` and heartbeat `start-barrier-1` back-to-back while `start_session` is configured to reject with `knowledge_index_not_ready`; assert the first received event is that error and the second is the matching ACK. Remove the injected error, resend the same session UUID followed by heartbeat `start-barrier-2`, assert the application receives the start and the only response is the matching ACK.

- [ ] **Step 6: Run focused IPC tests and verify GREEN**

```bash
swift test --package-path native/Packages/MeetingCopilotKit \
  --filter WebSocketIPCClientTests/testSessionStart
swift test --package-path native/Packages/MeetingCopilotKit \
  --filter WebSocketIPCClientTests
cd python-service
.venv/bin/pytest \
  tests/integration/ipc/test_gateway.py::test_rejected_start_error_precedes_matching_heartbeat_ack -q
cd ..
```

Expected: all new start tests and all existing IPC client tests pass.

- [ ] **Step 7: Commit the barrier**

```bash
git diff --check
git add native/Packages/MeetingCopilotKit/Sources/CopilotIPC/WebSocketIPCClient.swift \
  native/Packages/MeetingCopilotKit/Tests/CopilotIPCTests/WebSocketIPCClientTests.swift \
  python-service/tests/integration/ipc/test_gateway.py
git commit -m "fix: await meeting start acceptance"
```

---

### Task 3: Integrate the Barrier and Recover from Session Divergence

**Files:**
- Modify: `native/App/MeetingRuntimeController.swift`
- Modify: `native/App/DependencyContainer.swift`
- Create: `native/AppTests/MeetingServiceBridgeStartTests.swift`
- Modify: `native/UITests/MeetingCopilotUITests.swift`
- Modify: `native/Packages/MeetingCopilotKit/Sources/CopilotFeature/MeetingSessionController.swift`
- Modify: `native/Packages/MeetingCopilotKit/Tests/CopilotFeatureTests/MeetingSessionControllerTests.swift`
- Modify: `native/Packages/MeetingCopilotKit/Sources/CopilotIPC/WebSocketIPCClient.swift`
- Modify: `native/Packages/MeetingCopilotKit/Tests/CopilotIPCTests/WebSocketIPCClientTests.swift`

**Interfaces:**
- Consumes: Task 2 `WebSocketIPCClient.startSession`.
- Produces: bridge publication only after acceptance; `deactivateSession()`; `discardAfterServiceLoss()`; idempotent App teardown for terminal session errors.

- [ ] **Step 1: Add a failing App bridge acceptance test**

Create `native/AppTests/MeetingServiceBridgeStartTests.swift`:

```swift
import CopilotFeature
import CopilotIPC
import Foundation
import XCTest

@MainActor
final class MeetingServiceBridgeStartTests: XCTestCase {
    func testBridgePublishesSessionOnlyAfterServerAcceptance() async throws {
        let transport = BridgeRecordingTransport()
        let client = WebSocketIPCClient(
            transport: transport,
            sessionStartTimeout: .seconds(1),
            sessionStartPollInterval: .milliseconds(1),
            sessionStartRetryInterval: .milliseconds(1)
        )
        let bridge = MeetingServiceBridge(eventSink: { _ in })
        await bridge.attach(client)

        let start = Task {
            try await bridge.startSession(title: "Daily", language: .auto)
        }
        try await waitForSentCount(2, transport: transport)

        let beforeAcceptance = await bridge.activeSessionID()
        XCTAssertNil(beforeAcceptance)
        let objects = try textObjects(await transport.snapshot())
        let expectedSessionID = try XCTUnwrap(objects[0]["session_id"] as? String)
        let heartbeatID = try XCTUnwrap(objects[1]["heartbeat_id"] as? String)
        await client.handleIncoming(.text(
            #"{"protocol_version":1,"type":"heartbeat_ack","heartbeat_id":"\#(heartbeatID)","service_monotonic_ns":1}"#
        ))

        try await start.value
        let accepted = await bridge.activeSessionID()
        XCTAssertEqual(accepted?.uuidString.lowercased(), expectedSessionID)
    }

    func testBridgeRejectedStartNeverPublishesOrSendsAbortLifecycle() async throws {
        let transport = BridgeRecordingTransport()
        let client = WebSocketIPCClient(
            transport: transport,
            sessionStartTimeout: .seconds(1),
            sessionStartPollInterval: .milliseconds(1),
            sessionStartRetryInterval: .milliseconds(1)
        )
        let bridge = MeetingServiceBridge(eventSink: { _ in })
        await bridge.attach(client)
        let start = Task {
            try await bridge.startSession(title: "Daily", language: .auto)
        }
        try await waitForSentCount(2, transport: transport)
        await client.handleIncoming(.text(
            #"{"protocol_version":1,"type":"error","code":"credential_unavailable","message":"Command was rejected.","retryable":false}"#
        ))

        do {
            try await start.value
            XCTFail("rejected start must fail")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("credential_unavailable")
            )
        }
        await bridge.abortSession()
        let active = await bridge.activeSessionID()
        XCTAssertNil(active)
        let types = try textObjects(await transport.snapshot()).compactMap {
            $0["type"] as? String
        }
        XCTAssertFalse(types.contains("end_session"))
    }

    private func waitForSentCount(
        _ expected: Int,
        transport: BridgeRecordingTransport
    ) async throws {
        for _ in 0..<1_000 {
            if await transport.count() >= expected { return }
            try await Task.sleep(for: .milliseconds(1))
        }
        throw BridgeTestError.timeout
    }

    private func textObjects(
        _ messages: [WebSocketTransportMessage]
    ) throws -> [[String: Any]] {
        try messages.compactMap { message in
            guard case let .text(value) = message else { return nil }
            guard let object = try JSONSerialization.jsonObject(
                with: Data(value.utf8)
            ) as? [String: Any] else {
                throw BridgeTestError.invalidJSON
            }
            return object
        }
    }
}

private enum BridgeTestError: Error {
    case timeout
    case invalidJSON
}

private actor BridgeRecordingTransport: WebSocketTransporting {
    private var sent: [WebSocketTransportMessage] = []

    func connect(endpoint _: URL, sessionToken _: Data) async throws {}
    func send(_ message: WebSocketTransportMessage) async throws { sent.append(message) }
    func receive() async throws -> WebSocketTransportMessage {
        throw WebSocketTransportError.closed
    }
    func close() async {}
    func count() -> Int { sent.count }
    func snapshot() -> [WebSocketTransportMessage] { sent }
}
```

The file initially fails to compile because `MeetingServiceBridge` is private.

- [ ] **Step 2: Integrate the Task 2 barrier minimally**

Change `MeetingServiceBridge` from `private actor` to internal `actor`. Replace its start body with:

```swift
func startSession(title: String, language: AnswerLanguage) async throws {
    let client = try requireClient()
    let id = UUID()
    do {
        try await client.startSession(
            sessionID: id,
            meetingTitle: title,
            language: language.rawValue
        )
        await client.activateSession(id)
        sessionID = id
    } catch {
        sessionID = nil
        throw error
    }
}
```

Do not activate or store the ID before `startSession` returns.

- [ ] **Step 3: Run the App bridge test and verify GREEN**

```bash
xcodegen generate --spec native/project.yml --project native
xcodebuild test -project native/MeetingCopilot.xcodeproj \
  -scheme MeetingCopilotUnitTests -destination 'platform=macOS' \
  -only-testing:MeetingCopilotTests/MeetingServiceBridgeStartTests/testBridgePublishesSessionOnlyAfterServerAcceptance
```

Expected: the bridge test passes.

- [ ] **Step 4: Write failing capture-order and local-discard tests**

Add a `GatedMeetingService` beside the existing feature fakes. Its `startSession` records `start`, marks `entered = true`, and sleeps for 1 millisecond until `releaseStart()` sets `released = true`; its remaining protocol methods mirror `FakeMeetingService`. Add:

```swift
func testCaptureWaitsForServiceStartAcceptance() async throws {
    let capture = FakeCapture()
    let service = GatedMeetingService()
    let controller = MeetingSessionController(capture: capture, service: service)
    let start = Task { try await controller.start(title: "Weekly") }
    await service.waitUntilStartEntered()

    XCTAssertEqual(controller.state, .starting)
    let pendingCaptureStarts = await capture.startCount()
    XCTAssertEqual(pendingCaptureStarts, 0)

    await service.releaseStart()
    try await start.value
    XCTAssertEqual(controller.state, .active)
    let acceptedCaptureStarts = await capture.startCount()
    XCTAssertEqual(acceptedCaptureStarts, 1)
}
```

Add to `MeetingSessionControllerTests`:

```swift
func testDiscardAfterServiceLossStopsCaptureWithoutRemoteLifecycleCommand() async throws {
    let capture = FakeCapture()
    let service = FakeMeetingService()
    let controller = MeetingSessionController(capture: capture, service: service)
    try await controller.start(title: "Weekly")

    await controller.discardAfterServiceLoss()
    await controller.discardAfterServiceLoss()

    XCTAssertEqual(controller.state, .idle)
    let captureEvents = await capture.recordedEvents()
    let serviceEvents = await service.recordedEvents()
    XCTAssertEqual(captureEvents, ["start", "stop", "clear"])
    XCTAssertEqual(serviceEvents, ["start"])
}
```

Add to `WebSocketIPCClientTests`:

```swift
func testDeactivateSessionClearsAudioWindow() async throws {
    let sessionID = UUID()
    let client = WebSocketIPCClient(transport: RecordingWebSocketTransport())
    await client.activateSession(sessionID)

    await client.deactivateSession()

    do {
        try await client.sendAudioFrame(frame(sequence: 1, timestamp: 1))
        XCTFail("deactivated session must reject audio")
    } catch {
        XCTAssertEqual(error as? WebSocketIPCClientError, .sessionNotActive)
    }
}
```

- [ ] **Step 5: Run discard tests and verify RED**

```bash
swift test --package-path native/Packages/MeetingCopilotKit \
  --filter MeetingSessionControllerTests/testDiscardAfterServiceLoss
swift test --package-path native/Packages/MeetingCopilotKit \
  --filter WebSocketIPCClientTests/testDeactivateSession
```

Expected: compile failure because both methods are absent.

- [ ] **Step 6: Implement local capture and IPC discard**

Add:

```swift
public func discardAfterServiceLoss() async {
    guard state != .idle else { return }
    await capture.stop()
    await capture.clearReplay()
    state = .idle
}
```

Add to `WebSocketIPCClient`:

```swift
public func deactivateSession() async {
    activeSessionID = nil
    await sendWindow?.clear()
    sendWindow = nil
    currentRequestID = nil
    pendingResetID = nil
    pendingResume = nil
    sessionPaused = false
}
```

Call `deactivateSession()` from `close()`. Replace the successful cleanup in `abortSession()` and `finishSession()` with `await client.deactivateSession()`. Add:

```swift
func discardSession() async {
    sessionID = nil
    await client?.deactivateSession()
}
```

- [ ] **Step 7: Run the terminal-code classification test and verify RED**

Add to `MeetingServiceBridgeStartTests`:

```swift
func testTerminalSessionErrorClassificationIsExact() {
    XCTAssertTrue(MeetingRuntimeController.isTerminalSessionError("session_mismatch"))
    XCTAssertTrue(MeetingRuntimeController.isTerminalSessionError("session_not_active"))
    XCTAssertFalse(MeetingRuntimeController.isTerminalSessionError(
        "knowledge_index_not_ready"
    ))
    XCTAssertFalse(MeetingRuntimeController.isTerminalSessionError(
        "credential_unavailable"
    ))
}
```

```bash
xcodebuild test -project native/MeetingCopilot.xcodeproj \
  -scheme MeetingCopilotUnitTests -destination 'platform=macOS' \
  -only-testing:MeetingCopilotTests/MeetingServiceBridgeStartTests/testTerminalSessionErrorClassificationIsExact
```

Expected RED: the internal static method does not exist.

- [ ] **Step 8: Implement one idempotent App recovery task**

Add this single-flight gate above `MeetingRuntimeController`:

```swift
@MainActor
final class SessionDesynchronizationRecoveryGate {
    private var task: Task<Void, Never>?

    var isInProgress: Bool { task != nil }

    func begin(_ operation: @escaping @MainActor @Sendable () async -> Void) {
        guard task == nil else { return }
        task = Task { @MainActor [weak self] in
            await operation()
            self?.task = nil
        }
    }

    func waitForCompletion() async {
        await task?.value
    }
}
```

Add `private let sessionDesynchronization = SessionDesynchronizationRecoveryGate()` to `MeetingRuntimeController`, then add:

```swift
nonisolated static func isTerminalSessionError(_ code: String) -> Bool {
    code == "session_mismatch" || code == "session_not_active"
}

static func performSessionDesynchronizationRecovery(
    activeAction: Task<Void, Never>?,
    discardLocal: @escaping @MainActor @Sendable () async -> Void,
    discardBridge: @escaping @MainActor @Sendable () async -> Void,
    teardown: @escaping @MainActor @Sendable () async -> Void,
    publishIdle: @escaping @MainActor @Sendable () -> Void
) async {
    activeAction?.cancel()
    await activeAction?.value
    await discardLocal()
    await discardBridge()
    await teardown()
    publishIdle()
}

private func recoverFromSessionDesynchronization(_ code: String) {
    let action = sessionActionTask
    sessionDesynchronization.begin { @MainActor [weak self] in
        guard let self else { return }
        await Self.performSessionDesynchronizationRecovery(
            activeAction: action,
            discardLocal: { [weak self] in
                guard let session = self?.sessionController else { return }
                await session.discardAfterServiceLoss()
            },
            discardBridge: { [weak self] in
                guard let bridge = self?.bridge else { return }
                await bridge.discardSession()
            },
            teardown: { [weak self] in
                guard let self else { return }
                await self.teardownRuntime()
            },
            publishIdle: { [weak self] in
                guard let self else { return }
                let finalCode = self.statusCode == "service_cleanup_failed"
                    ? "service_cleanup_failed" : code
                self.overlayModel.send(.cleared)
                self.overlayModel.captureStatus = .idle
                self.overlayModel.controlStatus = .idle
                self.statusCode = finalCode
            }
        )
    }
}
```

In `.error`, branch before `.failed` UI delivery:

```swift
case let .error(value):
    if Self.isTerminalSessionError(value.code) {
        recoverFromSessionDesynchronization(value.code)
        return
    }
    overlayModel.send(.failed(requestID: nil, code: value.code))
    lastRuntimeErrorCode = value.code
    statusCode = value.code
}
```

Add `sessionDesynchronization.isInProgress` to `canStartMeeting`, `canPauseOrResumeMeeting`, `canEndMeeting`, `canForceGenerate`, and `isConfigurationLocked`; add the same negative guard to language/recovery/archive actions. At the beginning of `shutdown()`, await `sessionDesynchronization.waitForCompletion()`. This prevents MainActor reentrancy during cleanup from admitting a new action.

Make `handle(_:)` internal and add an internal `waitForSessionDesynchronization()` that awaits the gate. Add tests in `MeetingServiceBridgeStartTests` for:

- `performSessionDesynchronizationRecovery`, asserting the exact order `discard_local`, `discard_bridge`, `teardown`, `publish_idle`;
- `SessionDesynchronizationRecoveryGate`, asserting two `begin` calls while the first is blocked run only the first operation and keep `isInProgress == true` until release;
- a real `MeetingRuntimeController` with isolated `UserDefaults`, first seeded with `.failed(code: "llm_timeout")`, then sent two decoded `session_mismatch` error events: after `waitForSessionDesynchronization()`, controls/capture are idle, status is `session_mismatch`, and the suggestion state is cleared rather than degraded.

Do not mark the suggestion state degraded for either terminal code.

- [ ] **Step 9: Characterize the Starting controls**

Map `--ui-state starting` to `captureStatus: .idle` and `controlStatus: .starting` in `DependencyContainer`. Add `testStartingShowsOnlyDisabledStartingControl` to `MeetingCopilotUITests`: launch that state, assert `Starting` exists and is disabled, and assert `Pause`, `Draft now`, `End`, and `Start` do not exist.

- [ ] **Step 10: Run Task 3 focused and aggregate tests, then commit**

```bash
swift test --package-path native/Packages/MeetingCopilotKit \
  --filter 'MeetingSessionControllerTests|WebSocketIPCClientTests'
xcodegen generate --spec native/project.yml --project native
xcodebuild test -project native/MeetingCopilot.xcodeproj \
  -scheme MeetingCopilotUnitTests -destination 'platform=macOS' \
  -only-testing:MeetingCopilotTests/MeetingServiceBridgeStartTests
xcodebuild test -project native/MeetingCopilot.xcodeproj \
  -scheme MeetingCopilot -destination 'platform=macOS' \
  -only-testing:MeetingCopilotUITests/MeetingCopilotUITests/testStartingShowsOnlyDisabledStartingControl
git diff --check
git add native/App/MeetingRuntimeController.swift \
  native/App/DependencyContainer.swift \
  native/AppTests/MeetingServiceBridgeStartTests.swift \
  native/UITests/MeetingCopilotUITests.swift \
  native/Packages/MeetingCopilotKit/Sources/CopilotFeature/MeetingSessionController.swift \
  native/Packages/MeetingCopilotKit/Tests/CopilotFeatureTests/MeetingSessionControllerTests.swift \
  native/Packages/MeetingCopilotKit/Sources/CopilotIPC/WebSocketIPCClient.swift \
  native/Packages/MeetingCopilotKit/Tests/CopilotIPCTests/WebSocketIPCClientTests.swift
git commit -m "fix: recover from meeting session divergence"
```

Expected: focused package and App tests pass; terminal errors leave controls idle.

---

### Task 4: Rebuild the Debug App and Validate the Real Local Flow

**Files:**
- Create: `scripts/dev/stage-local-debug-runtime.py`
- Create: `python-service/tests/unit/test_stage_local_debug_runtime.py`
- Modify: `scripts/dev/package-local-debug-app.py`
- Modify: `python-service/tests/unit/test_package_local_debug_app.py`
- Modify: `docs/runbook.md`
- Modify: `docs/limitations.md`
- Modify: `docs/目录说明与知识库导入.md`
- Modify: `docs/development-history/specs/2026-07-19-session-start-readiness-design.md`
- Create: `docs/reports/2026-07-19-session-start-readiness-validation.md`
- Replace recoverably: `MeetingCopilot-Debug.app`
- Move to Trash only after all retained-index verification: stale index directory for the superseded duplicate root UUID.

**Interfaces:**
- Consumes: Tasks 1-3 and the existing local E5/Qdrant profile.
- Produces: one directly launchable Debug App at the repository root and fresh end-to-end evidence.

- [ ] **Step 1: Update operator documentation**

Document that Start may show `Starting` for up to 60 seconds while the mandatory scan completes; audio is not captured during this state. Document that local fallback identity is path-bound, so a move or cross-volume transfer rebuilds the index, while replacement at the same path is reconciled by scanning.

Keep the corrected design statement: transient `knowledge_index_not_ready` may appear in content-free service metrics, but must never reach the UI or precede rejected audio frames.

- [ ] **Step 2: Run the full source verification**

```bash
swift test --package-path native/Packages/MeetingCopilotKit
cd python-service
.venv/bin/pytest -q
.venv/bin/ruff check .
.venv/bin/mypy src
cd ..
xcodegen generate --spec native/project.yml --project native
xcodebuild test -project native/MeetingCopilot.xcodeproj \
  -scheme MeetingCopilotUnitTests -destination 'platform=macOS'
xcodebuild build -project native/MeetingCopilot.xcodeproj \
  -scheme MeetingCopilot -configuration Debug -destination 'platform=macOS' \
  -derivedDataPath /tmp/meeting-copilot-session-readiness
git diff --check
```

Expected: all Swift/Python tests, lint, types, App tests, and Debug build pass.

- [ ] **Step 3: Replace the existing App recoverably**

Quit only `com.tzwkb.meetingcopilot`, wait for its Python child to exit, and package the built App:

```bash
backup_root="$(mktemp -d "/Users/spellbook/.Trash/AI-Meeting-Copilot-session-readiness.XXXXXX")"
python-service/.venv/bin/python -I -B scripts/dev/stage-local-debug-runtime.py \
  --repository-root /Users/spellbook/Desktop/AI-Meeting-Copilot \
  --destination "/Users/spellbook/Library/Application Support/AI Meeting Copilot/DebugRuntime" \
  --backup-root "$backup_root"
python-service/.venv/bin/python -I -B scripts/dev/package-local-debug-app.py \
  --source-app /tmp/meeting-copilot-session-readiness/Build/Products/Debug/MeetingCopilot.app \
  --repository-root /Users/spellbook/Desktop/AI-Meeting-Copilot \
  --runtime-root "/Users/spellbook/Library/Application Support/AI Meeting Copilot/DebugRuntime" \
  --delivery-directory /Users/spellbook/Desktop/AI-Meeting-Copilot \
  --backup-root "$backup_root"
codesign --verify --deep --strict MeetingCopilot-Debug.app
```

Expected: one JSON packaging record, valid signature, and the prior App preserved under the exact Trash backup directory. Record that absolute directory in the validation report.

- [ ] **Step 4: Verify identity migration without deleting either index**

Launch the rebuilt App, let it reopen `我的知识库`, then verify `knowledge-roots.json` contains one fallback record for the selected canonical path. Record that retained UUID and verify its index directory is not a symlink. Before touching the other UUID, query the retained SQLite file read-only:

```bash
sqlite3 "file:/absolute/retained/index-state.sqlite3?mode=ro" '
SELECT COUNT(*) AS active_documents,
       COALESCE(SUM(json_array_length(revisions.chunk_ids_json)), 0) AS active_chunks
FROM active_revisions
JOIN revisions USING(index_version, document_id, revision)
JOIN index_versions USING(index_version)
WHERE index_versions.active = 1;
'
```

Expected before knowledge edits: `12|119`. Also record the active index version and the ordered `(document_id, revision, chunk_ids_json)` digest. Do not delete or move any index yet. The automated `test_second_unchanged_scan_performs_no_document_embedding` is the zero-document-embedding proof; the real restart must preserve the same UUID, active index version, digest, and counts.

- [ ] **Step 5: Run the real UI meeting smoke**

Press Start immediately after a fresh launch. Verify:

- controls remain `Starting` until server acceptance;
- no audio is sent while the service reports transient readiness;
- controls become Pause / Draft now / End only after acceptance;
- a spoken or injected WorldQuant submission-threshold question retrieves `WorldQuant-BRAIN-个人知识库/08-提交测试与阈值.md`;
- the displayed completed-draft latency is at most 2,000 ms; if it is higher, record a failed latency gap rather than calling the smoke passed;
- End returns to Start and saves a Markdown meeting record;
- the latest service interval has no `session_not_active` audio rejection and no `session_mismatch` lifecycle rejection.

Quit and relaunch once more. Verify the same root UUID/index directory, active index version, ordered revision/chunk digest, and `12|119` counts are reused. The second run must not create a third root record or index directory.

- [ ] **Step 6: Move the proven stale index to Trash, then reverify**

Only after Step 5 passes, quit `com.tzwkb.meetingcopilot`, wait for its Python child to exit, and confirm no process has the stale directory open. Resolve the exact profile directory and stale UUID from the observations—never from a glob. Validate that the candidate exists, is not a symlink, its parent equals the exact profile directory, its basename is a lowercase UUID, and it differs from the retained UUID. Move it recoverably:

```bash
stale_backup="$(mktemp -d "/Users/spellbook/.Trash/AI-Meeting-Copilot-stale-index.XXXXXX")"
mv "/exact/profile/directory/<stale-uuid>" \
  "$stale_backup/<stale-uuid>"
```

Record the Trash path, relaunch once, and repeat the retained UUID plus `12|119` read-only verification. Do not use `rm`, a glob, or move the profile/retained directory.

- [ ] **Step 7: Write evidence and commit documentation**

Create `docs/reports/2026-07-19-session-start-readiness-validation.md` with: exact commands and test counts; retained/stale UUIDs; active index version and revision/chunk digest before/after restart; `12|119`; automated zero-document-embedding test result; first complete draft latency; the metrics time interval and absence of audio `session_not_active`/lifecycle `session_mismatch`; App backup path; stale-index Trash path; final App signature result. Do not include API keys, transcript text, knowledge contents, or meeting contents.

```bash
git add docs/runbook.md docs/limitations.md \
  docs/目录说明与知识库导入.md \
  docs/development-history/specs/2026-07-19-session-start-readiness-design.md \
  docs/reports/2026-07-19-session-start-readiness-validation.md \
  scripts/dev/stage-local-debug-runtime.py \
  scripts/dev/package-local-debug-app.py \
  python-service/tests/unit/test_stage_local_debug_runtime.py \
  python-service/tests/unit/test_package_local_debug_app.py
git commit -m "docs: document reliable meeting startup"
git status --short --branch
git log --oneline -6
```

Expected: tracked worktree clean, rebuilt App present as an ignored local artifact, and the four implementation/documentation commits visible.
