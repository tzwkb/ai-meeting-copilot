import CopilotAudio
import CopilotCore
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
        try await establishConfiguredConnection(client, transport: transport)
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
        try await establishConfiguredConnection(client, transport: transport)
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
        try await establishConfiguredConnection(client, transport: transport)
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
        try await establishConfiguredConnection(client, transport: transport)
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
        let lifecycleObjects = try textObjects(await transport.snapshot())
        let ends = lifecycleObjects.filter {
            $0["type"] as? String == "end_session"
        }
        XCTAssertEqual(ends.count, 1)
        let end = try XCTUnwrap(ends.first)
        XCTAssertEqual(
            end["session_id"] as? String,
            objects[0]["session_id"] as? String,
            "an accepted remote session must be ended when local Start is cancelled"
        )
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

    func testFirstVisibleSuggestionLatencyIsRecordedOncePerRequest() async throws {
        let suiteName = "MeetingServiceBridgeStartTests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        defaults.removePersistentDomain(forName: suiteName)
        defer { defaults.removePersistentDomain(forName: suiteName) }
        let overlay = SuggestionOverlayModel()
        let controller = MeetingRuntimeController(
            overlayModel: overlay,
            defaults: defaults
        )
        let sessionID = UUID()
        let codec = ControlMessageCodec()
        let firstCaptureEnd = ContinuousTime.system.nowNanoseconds() - 2_000_000_000
        controller.handle(try codec.decodeServerEvent(
            transcriptFinal(
                sessionID: sessionID,
                utteranceID: "remote:1:10",
                endSequence: 10,
                captureEnd: firstCaptureEnd
            )
        ))
        controller.handle(try codec.decodeServerEvent(retrievalStarted(requestID: "request-1")))
        controller.handle(.suggestionDelta(suggestion(
            type: "suggestion_delta",
            sessionID: sessionID,
            utteranceID: "remote:1:10",
            requestID: "request-1",
            endSequence: 10,
            text: "usable prefix"
        )))
        let firstLatency = try XCTUnwrap(overlay.state.latencyMilliseconds)

        try await Task.sleep(for: .milliseconds(25))
        controller.handle(.suggestionFinal(suggestion(
            type: "suggestion_final",
            sessionID: sessionID,
            utteranceID: "remote:1:10",
            requestID: "request-1",
            endSequence: 10,
            text: "usable prefix completed."
        )))
        controller.handle(.suggestionFinal(suggestion(
            type: "suggestion_final",
            sessionID: sessionID,
            utteranceID: "remote:1:10",
            requestID: "request-1",
            endSequence: 10,
            text: "quality replacement.",
            generationPass: .quality
        )))
        XCTAssertEqual(overlay.state.latencyMilliseconds, firstLatency)

        let secondCaptureEnd = ContinuousTime.system.nowNanoseconds() - 1_000_000
        controller.handle(try codec.decodeServerEvent(
            transcriptFinal(
                sessionID: sessionID,
                utteranceID: "remote:20:30",
                endSequence: 30,
                captureEnd: secondCaptureEnd
            )
        ))
        controller.handle(try codec.decodeServerEvent(retrievalStarted(requestID: "request-2")))
        controller.handle(.suggestionDelta(suggestion(
            type: "suggestion_delta",
            sessionID: sessionID,
            utteranceID: "remote:20:30",
            requestID: "request-2",
            endSequence: 30,
            text: "next prefix"
        )))
        let secondLatency = try XCTUnwrap(overlay.state.latencyMilliseconds)
        XCTAssertLessThan(secondLatency, firstLatency)
    }

    func testTerminalHandlerAwaitsTrackedRecoveryBeforeDiscardingActiveCapture() async throws {
        let suiteName = "MeetingServiceBridgeStartTests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        defaults.removePersistentDomain(forName: suiteName)
        defer { defaults.removePersistentDomain(forName: suiteName) }
        let capture = TerminalRecoveryCapture()
        let service = TerminalRecoveryService()
        let session = MeetingSessionController(capture: capture, service: service)
        try await session.start(title: "Weekly")
        let overlay = SuggestionOverlayModel(
            state: SuggestionState(suggestion: "stale suggestion"),
            captureStatus: .listening,
            controlStatus: .active
        )
        let controller = MeetingRuntimeController(
            overlayModel: overlay,
            defaults: defaults,
            initialSessionController: session
        )
        let blocker = CancellationIgnoringRecoveryBlocker()
        let runtimeEvents = controller.runtimeEventSink()
        let recovery = Task { @MainActor in
            await controller.runTrackedServiceRecovery {
                await blocker.wait()
                overlay.captureStatus = .recovering
                overlay.controlStatus = .error
                overlay.send(.failed(requestID: nil, code: "checkpoint_timeout"))
            }
        }
        await blocker.waitUntilEntered()
        let terminal = try ControlMessageCodec().decodeServerEvent(
            #"{"protocol_version":1,"type":"error","code":"session_not_active","message":"Session diverged.","retryable":false}"#
        )

        await runtimeEvents(terminal)
        await blocker.waitUntilCancellationObserved()
        try await waitForCaptureEventCount(3, capture: capture)
        let eventsBeforeRecoveryReleased = await capture.recordedEvents()
        XCTAssertEqual(eventsBeforeRecoveryReleased, ["start", "stop", "clear"])
        await blocker.release()
        await controller.waitForSessionDesynchronization()
        await recovery.value
        let staleRequest = try ControlMessageCodec().decodeServerEvent(
            #"{"protocol_version":1,"type":"retrieval_status","request_id":"stale-request","status":"started","knowledge_source_ids":[]}"#
        )
        let staleError = try ControlMessageCodec().decodeServerEvent(
            #"{"protocol_version":1,"type":"error","code":"credential_unavailable","message":"Old runtime error.","retryable":false}"#
        )
        await runtimeEvents(staleRequest)
        await runtimeEvents(staleError)

        let cancellationObserved = await blocker.didObserveCancellation()
        let captureEvents = await capture.recordedEvents()
        let serviceEvents = await service.recordedEvents()
        XCTAssertTrue(cancellationObserved)
        XCTAssertEqual(session.state, .idle)
        XCTAssertEqual(captureEvents, ["start", "stop", "clear"])
        XCTAssertEqual(serviceEvents, ["start"])
        XCTAssertEqual(overlay.captureStatus, .idle)
        XCTAssertEqual(overlay.controlStatus, .idle)
        XCTAssertNil(overlay.state.suggestion)
        XCTAssertNil(overlay.state.currentRequestID)
        XCTAssertFalse(overlay.state.degraded)
        XCTAssertEqual(controller.statusCode, "session_not_active")
    }

    func testTrackedServiceRecoveryIsSingleFlight() async throws {
        let suiteName = "MeetingServiceBridgeStartTests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        defaults.removePersistentDomain(forName: suiteName)
        defer { defaults.removePersistentDomain(forName: suiteName) }
        let controller = MeetingRuntimeController(
            overlayModel: SuggestionOverlayModel(),
            defaults: defaults
        )
        let blocker = CancellationIgnoringRecoveryBlocker()
        let recorder = RecoveryOrderRecorder()
        let first = Task { @MainActor in
            await controller.runTrackedServiceRecovery {
                recorder.record("first")
                await blocker.wait()
            }
        }
        await blocker.waitUntilEntered()

        await controller.runTrackedServiceRecovery {
            recorder.record("second")
        }

        XCTAssertEqual(recorder.values, ["first"])
        await blocker.release()
        await first.value
    }

    func testRecoveredMeetingTimeoutDropsLateCheckpointRestore() async throws {
        let sessionID = UUID()
        let transport = BridgeRecordingTransport()
        let recorder = BridgeEventRecorder()
        let client = WebSocketIPCClient(
            transport: transport,
            eventSink: { event in await recorder.record(event) }
        )
        try await establishConfiguredConnection(client, transport: transport)
        await recorder.clear()
        let bridge = MeetingServiceBridge(eventSink: { _ in })
        await bridge.attach(client)

        do {
            try await bridge.resumeRecoveredMeeting(id: "meeting-overflow")
            XCTFail("missing checkpoint restore should time out")
        } catch MeetingSessionError.checkpointDeadlineExceeded {}

        await client.handleIncoming(.text(checkpointRestored(sessionID: sessionID)))

        let checkpoint = await client.checkpoint
        let events = await recorder.recordedEvents()
        XCTAssertNil(checkpoint)
        XCTAssertTrue(events.isEmpty)
    }

    func testRecoveredMeetingCancellationDropsLateCheckpointRestore() async throws {
        let sessionID = UUID()
        let transport = BridgeRecordingTransport()
        let recorder = BridgeEventRecorder()
        let client = WebSocketIPCClient(
            transport: transport,
            eventSink: { event in await recorder.record(event) }
        )
        try await establishConfiguredConnection(client, transport: transport)
        await recorder.clear()
        let bridge = MeetingServiceBridge(eventSink: { _ in })
        await bridge.attach(client)
        let resume = Task {
            try await bridge.resumeRecoveredMeeting(id: "meeting-overflow")
        }
        try await waitForSentCount(1, transport: transport)

        resume.cancel()
        do {
            try await resume.value
            XCTFail("cancelled checkpoint wait should throw cancellation")
        } catch is CancellationError {}
        await client.handleIncoming(.text(checkpointRestored(sessionID: sessionID)))

        let checkpoint = await client.checkpoint
        let events = await recorder.recordedEvents()
        XCTAssertNil(checkpoint)
        XCTAssertTrue(events.isEmpty)
    }

    func testAutomaticCheckpointWaitTimeoutDropsLateRestoreWithoutReplay() async throws {
        let sessionID = UUID()
        let transport = BridgeRecordingTransport()
        let recorder = BridgeEventRecorder()
        let client = WebSocketIPCClient(
            transport: transport,
            eventSink: { event in await recorder.record(event) }
        )
        try await establishConfiguredConnection(client, transport: transport)
        await recorder.clear()
        let bridge = MeetingServiceBridge(eventSink: { _ in })
        await bridge.attach(client)
        let command = try ClientCommand.resumeCheckpoint(
            meetingID: "meeting-overflow",
            ledgerGeneration: 1,
            lastAudioAck: .v1(sessionID: sessionID, sequence: 10),
            latestSilence: nil,
            lastContextFinal: nil,
            lastSuggestion: nil
        )
        let token = try await client.resumeCheckpoint(
            command,
            sessionID: sessionID,
            retainedFrames: [AudioFrame(
                channel: .remote,
                sequence: 11,
                captureMonotonicNanos: 11 * AudioFrame.durationNanos,
                flags: 0,
                pcmS16LE: Data(repeating: 0, count: 640)
            )]
        )
        do {
            try await bridge.waitForCheckpointRestore(token)
            XCTFail("missing checkpoint restore should time out")
        } catch MeetingSessionError.checkpointDeadlineExceeded {}

        await client.handleIncoming(.text(checkpointRestored(sessionID: sessionID)))

        let checkpoint = await client.checkpoint
        let events = await recorder.recordedEvents()
        let binaryCount = await transport.snapshot().filter(\.isBinary).count
        XCTAssertNil(checkpoint)
        XCTAssertTrue(events.isEmpty)
        XCTAssertEqual(binaryCount, 0)
    }

    private func establishConfiguredConnection(
        _ client: WebSocketIPCClient,
        transport: BridgeRecordingTransport
    ) async throws {
        addTeardownBlock { await client.close() }
        let connect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 1, count: 32)
            )
        }
        try await waitForSentCount(1, transport: transport)
        await transport.deliver(.text(
            #"{"protocol_version":1,"type":"ready","service_version":"test"}"#
        ))
        try await connect.value

        let configuration = try runtimeConfigurationCommand()
        let configure = Task { try await client.configure(configuration) }
        try await waitForSentCount(2, transport: transport)
        await transport.deliver(.text(
            #"{"protocol_version":1,"type":"config_applied","config_revision":1}"#
        ))
        try await configure.value
        await transport.clear()
    }

    private func runtimeConfigurationCommand() throws -> ClientCommand {
        try ClientCommand.configureRuntime(
            knowledgeRoot: "/tmp",
            knowledgeRootIdentity: KnowledgeRootIdentity(
                rootUUID: UUID(),
                volumeUUID: nil,
                identityKind: .launchFallback,
                identityProofSHA256: String(repeating: "a", count: 64),
                canonicalPathSHA256: String(repeating: "b", count: 64)
            ),
            meetingOutputRoot: "/tmp",
            modelRoot: NSHomeDirectory()
                + "/Library/Application Support/AI Meeting Copilot/tests/models",
            llm: .v1(
                providerID: "fixture",
                baseURL: "https://fixture.invalid",
                modelID: "fixture",
                contextWindowTokens: 2_048,
                connectTimeoutMilliseconds: 100,
                totalTimeoutMilliseconds: 200,
                credentialReferenceID: "fixture"
            ),
            adaptiveQualityEnabled: false
        )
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

    private func transcriptFinal(
        sessionID: UUID,
        utteranceID: String,
        endSequence: UInt64,
        captureEnd: UInt64
    ) -> String {
        #"{"protocol_version":1,"type":"transcript_final","session_id":"\#(sessionID.uuidString.lowercased())","utterance_id":"\#(utteranceID)","revision":1,"request_id":null,"service_emitted_monotonic_ns":\#(captureEnd),"channel":"remote","start_sequence":1,"end_sequence":\#(endSequence),"capture_start_monotonic_ns":\#(captureEnd),"capture_end_monotonic_ns":\#(captureEnd),"text":"question","language":"en","confidence":1.0}"#
    }

    private func retrievalStarted(requestID: String) -> String {
        #"{"protocol_version":1,"type":"retrieval_status","request_id":"\#(requestID)","status":"started","knowledge_source_ids":[]}"#
    }

    private func suggestion(
        type: String,
        sessionID: UUID,
        utteranceID: String,
        requestID: String,
        endSequence: UInt64,
        text: String,
        generationPass: GenerationPass = .initial
    ) -> SuggestionEvent {
        SuggestionEvent.v1(
            type: type,
            sessionID: sessionID,
            utteranceID: utteranceID,
            revision: 1,
            requestID: requestID,
            serviceEmittedMonotonicNanos: ContinuousTime.system.nowNanoseconds(),
            text: text,
            evidenceStatus: .noKnowledgeEvidence,
            generationPass: generationPass,
            endSequence: endSequence
        )
    }

    private func waitForCaptureEventCount(
        _ expected: Int,
        capture: TerminalRecoveryCapture
    ) async throws {
        for _ in 0..<1_000 {
            if await capture.recordedEvents().count >= expected { return }
            try await Task.sleep(for: .milliseconds(1))
        }
        throw BridgeTestError.timeout
    }

    private func checkpointRestored(sessionID: UUID) -> String {
        #"{"protocol_version":1,"type":"checkpoint_restored","meeting_id":"meeting-overflow","ledger_generation":2,"last_audio_ack":{"session_id":"\#(sessionID.uuidString.lowercased())","sequence":10},"latest_silence":null,"last_context_final":null,"last_suggestion":null}"#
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
    private var incoming: [WebSocketTransportMessage] = []
    private var receivers: [CheckedContinuation<WebSocketTransportMessage, Error>] = []

    func connect(endpoint _: URL, sessionToken _: Data) async throws {}
    func send(_ message: WebSocketTransportMessage) async throws { sent.append(message) }
    func receive() async throws -> WebSocketTransportMessage {
        if !incoming.isEmpty {
            return incoming.removeFirst()
        }
        return try await withCheckedThrowingContinuation { continuation in
            receivers.append(continuation)
        }
    }
    func close() async {
        let pending = receivers
        receivers.removeAll()
        pending.forEach { $0.resume(throwing: WebSocketTransportError.closed) }
    }
    func deliver(_ message: WebSocketTransportMessage) {
        guard !receivers.isEmpty else {
            incoming.append(message)
            return
        }
        receivers.removeFirst().resume(returning: message)
    }
    func clear() { sent.removeAll(keepingCapacity: true) }
    func count() -> Int { sent.count }
    func snapshot() -> [WebSocketTransportMessage] { sent }
}

private actor BridgeEventRecorder {
    private var events: [ServerEvent] = []

    func record(_ event: ServerEvent) { events.append(event) }
    func clear() { events.removeAll(keepingCapacity: true) }
    func recordedEvents() -> [ServerEvent] { events }
}

private extension WebSocketTransportMessage {
    var isBinary: Bool {
        if case .binary = self { return true }
        return false
    }
}

private actor TerminalRecoveryCapture: MeetingCaptureControlling {
    private var events: [String] = []

    func start(scope _: CopilotFeature.CaptureScope) async throws { events.append("start") }
    func pause() async { events.append("pause") }
    func resume(scope _: CopilotFeature.CaptureScope) async throws { events.append("resume") }
    func stop() async { events.append("stop") }
    func clearReplay() async { events.append("clear") }
    func recordedEvents() -> [String] { events }
}

private actor TerminalRecoveryService: MeetingSessionServicing {
    private var events: [String] = []

    func startSession(title _: String, language _: AnswerLanguage) async throws {
        events.append("start")
    }
    func abortSession() async { events.append("abort") }
    func pauseInputAndCheckpoint() async throws { events.append("pause_checkpoint") }
    func resumeInput() async throws { events.append("resume") }
    func finishSession() async throws { events.append("finish") }
    func forceGenerate() async throws { events.append("force") }
    func regenerate(language _: AnswerLanguage) async throws { events.append("regenerate") }
    func listRecoverableMeetings() async throws -> [CopilotFeature.RecoverableMeeting] { [] }
    func resumeRecoveredMeeting(id _: String) async throws { events.append("recover") }
    func archiveRecoveredMeeting(id _: String) async throws { events.append("archive") }
    func recordedEvents() -> [String] { events }
}

private actor CancellationIgnoringRecoveryBlocker {
    private var entered = false
    private var released = false
    private var cancellationObserved = false
    private var continuation: CheckedContinuation<Void, Never>?

    func wait() async {
        entered = true
        await withTaskCancellationHandler {
            if !released {
                await withCheckedContinuation { continuation = $0 }
            }
        } onCancel: {
            Task { await self.recordCancellation() }
        }
        cancellationObserved = Task.isCancelled
    }

    func waitUntilEntered() async {
        while !entered { await Task.yield() }
    }

    func waitUntilCancellationObserved() async {
        while !cancellationObserved {
            await Task.yield()
        }
    }

    func release() {
        released = true
        let continuation = continuation
        self.continuation = nil
        continuation?.resume()
    }

    func didObserveCancellation() -> Bool { cancellationObserved }

    private func recordCancellation() {
        cancellationObserved = true
    }
}
