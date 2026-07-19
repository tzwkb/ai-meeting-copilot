import CopilotAudio
import CopilotFeature
import CopilotIPC
import CopilotUI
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
        XCTAssertEqual(accepted?.uuidString.lowercased(), expectedSessionID.lowercased())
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

    func testDiscardSessionClearsBridgeAndIPCWithoutRemoteLifecycle() async throws {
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
        let objects = try textObjects(await transport.snapshot())
        let heartbeatID = try XCTUnwrap(objects[1]["heartbeat_id"] as? String)
        await client.handleIncoming(.text(
            #"{"protocol_version":1,"type":"heartbeat_ack","heartbeat_id":"\#(heartbeatID)","service_monotonic_ns":1}"#
        ))
        try await start.value

        await bridge.discardSession()
        await bridge.discardSession()

        let active = await bridge.activeSessionID()
        XCTAssertNil(active)
        do {
            try await client.sendAudioFrame(BridgeTestFrames.frame())
            XCTFail("discarded bridge session must reject audio")
        } catch {
            XCTAssertEqual(error as? WebSocketIPCClientError, .sessionNotActive)
        }
        let types = try textObjects(await transport.snapshot()).compactMap {
            $0["type"] as? String
        }
        XCTAssertFalse(types.contains("end_session"))
    }

    func testCancelledBridgeStartAfterAcceptanceLeavesSessionAndAudioInactive() async throws {
        let transport = BridgeRecordingTransport()
        let client = WebSocketIPCClient(
            transport: transport,
            sessionStartTimeout: .seconds(1),
            sessionStartPollInterval: .milliseconds(10),
            sessionStartRetryInterval: .milliseconds(1)
        )
        let bridge = MeetingServiceBridge(eventSink: { _ in })
        await bridge.attach(client)
        let start = Task {
            try await bridge.startSession(title: "Daily", language: .auto)
        }
        try await waitForSentCount(2, transport: transport)
        let objects = try textObjects(await transport.snapshot())
        let heartbeatID = try XCTUnwrap(objects[1]["heartbeat_id"] as? String)
        await client.handleIncoming(.text(
            #"{"protocol_version":1,"type":"heartbeat_ack","heartbeat_id":"\#(heartbeatID)","service_monotonic_ns":1}"#
        ))
        start.cancel()

        do {
            try await start.value
            XCTFail("cancelled bridge start must fail")
        } catch {
            XCTAssertTrue(error is CancellationError)
        }
        let active = await bridge.activeSessionID()
        XCTAssertNil(active)
        do {
            try await client.sendAudioFrame(BridgeTestFrames.frame())
            XCTFail("cancelled bridge start must reject audio")
        } catch {
            XCTAssertEqual(error as? WebSocketIPCClientError, .sessionNotActive)
        }
    }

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

    func testSessionDesynchronizationRecoveryRunsInExactOrder() async {
        let recorder = RecoveryOrderRecorder()

        await MeetingRuntimeController.performSessionDesynchronizationRecovery(
            activeAction: nil,
            discardLocal: { recorder.record("discard_local") },
            discardBridge: { recorder.record("discard_bridge") },
            teardown: { recorder.record("teardown") },
            publishIdle: { recorder.record("publish_idle") }
        )

        XCTAssertEqual(
            recorder.values,
            ["discard_local", "discard_bridge", "teardown", "publish_idle"]
        )
    }

    func testSessionDesynchronizationRecoveryGateRunsOnlyFirstOperation() async {
        let gate = SessionDesynchronizationRecoveryGate()
        let blocker = RecoveryBlocker()
        let recorder = RecoveryOrderRecorder()

        gate.begin {
            recorder.record("first")
            await blocker.wait()
        }
        await blocker.waitUntilEntered()
        gate.begin { recorder.record("second") }

        XCTAssertTrue(gate.isInProgress)
        XCTAssertEqual(recorder.values, ["first"])

        blocker.release()
        await gate.waitForCompletion()

        XCTAssertFalse(gate.isInProgress)
        XCTAssertEqual(recorder.values, ["first"])
    }

    func testTerminalSessionErrorClearsFailedSuggestionAndPublishesIdle() async throws {
        let suiteName = "MeetingServiceBridgeStartTests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        defaults.removePersistentDomain(forName: suiteName)
        defer { defaults.removePersistentDomain(forName: suiteName) }
        let overlay = SuggestionOverlayModel(
            state: SuggestionState(suggestion: "stale suggestion"),
            captureStatus: .listening,
            controlStatus: .active
        )
        overlay.send(.failed(requestID: nil, code: "llm_timeout"))
        let controller = MeetingRuntimeController(
            overlayModel: overlay,
            defaults: defaults
        )
        let terminal = try ControlMessageCodec().decodeServerEvent(
            #"{"protocol_version":1,"type":"error","code":"session_mismatch","message":"Session diverged.","retryable":false}"#
        )

        controller.handle(terminal)
        controller.handle(terminal)
        await controller.waitForSessionDesynchronization()

        XCTAssertEqual(overlay.captureStatus, .idle)
        XCTAssertEqual(overlay.controlStatus, .idle)
        XCTAssertEqual(controller.statusCode, "session_mismatch")
        XCTAssertNil(overlay.state.suggestion)
        XCTAssertFalse(overlay.state.degraded)
        XCTAssertNil(overlay.state.normalizedErrorCode)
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

private enum BridgeTestFrames {
    static func frame() -> AudioFrame {
        AudioFrame(
            channel: .remote,
            sequence: 1,
            captureMonotonicNanos: 1,
            flags: 0,
            pcmS16LE: Data(repeating: 0, count: 640)
        )
    }
}

@MainActor
private final class RecoveryOrderRecorder {
    private(set) var values: [String] = []

    func record(_ value: String) {
        values.append(value)
    }
}

@MainActor
private final class RecoveryBlocker {
    private var entered = false
    private var released = false
    private var continuation: CheckedContinuation<Void, Never>?

    func wait() async {
        entered = true
        guard !released else { return }
        await withCheckedContinuation { continuation = $0 }
    }

    func waitUntilEntered() async {
        while !entered {
            await Task.yield()
        }
    }

    func release() {
        released = true
        let continuation = continuation
        self.continuation = nil
        continuation?.resume()
    }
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
