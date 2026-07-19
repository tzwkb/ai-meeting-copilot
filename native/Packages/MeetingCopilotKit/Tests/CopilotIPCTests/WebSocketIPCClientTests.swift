import CopilotAudio
import CopilotCore
import Foundation
import XCTest
@testable import CopilotIPC

final class WebSocketIPCClientTests: XCTestCase {
    func testSessionStartRetriesReadinessAndAcceptsOnlyAfterMatchingAck() async throws {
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
    }

    func testSessionStartIgnoresUnmatchedHeartbeatAck() async throws {
        let transport = RecordingWebSocketTransport()
        let client = WebSocketIPCClient(
            transport: transport,
            sessionStartTimeout: .seconds(1),
            sessionStartPollInterval: .milliseconds(1),
            sessionStartRetryInterval: .milliseconds(1)
        )
        let start = Task {
            try await client.startSession(
                sessionID: UUID(),
                meetingTitle: "Daily",
                language: "auto"
            )
        }
        try await waitForSentCount(2, transport: transport)
        let sent = await transport.sent
        let heartbeatID = try XCTUnwrap(
            textObjects(sent)[1]["heartbeat_id"] as? String
        )

        await client.handleIncoming(.text(heartbeatAck("periodic-heartbeat")))
        try await Task.sleep(for: .milliseconds(10))
        let sentAfterWrongAck = await transport.sent
        XCTAssertEqual(sentAfterWrongAck.count, 2)

        await client.handleIncoming(.text(heartbeatAck(heartbeatID)))
        try await start.value
    }

    func testSessionStartSurfacesNonTransientErrorImmediately() async throws {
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
                sessionID: UUID(),
                meetingTitle: "Daily",
                language: "auto"
            )
        }
        try await waitForSentCount(2, transport: transport)
        await client.handleIncoming(.text(serverError("credential_unavailable")))

        do {
            try await start.value
            XCTFail("fatal start rejection should fail immediately")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("credential_unavailable")
            )
        }
        let forwarded = await sink.events.filter { event in
            guard case let .error(value) = event else { return false }
            return value.code == "credential_unavailable"
        }
        XCTAssertEqual(forwarded.count, 1)
    }

    func testSessionStartTimeoutLeavesAudioInactive() async throws {
        let transport = RecordingWebSocketTransport()
        let client = WebSocketIPCClient(
            transport: transport,
            sessionStartTimeout: .milliseconds(20),
            sessionStartPollInterval: .milliseconds(1),
            sessionStartRetryInterval: .milliseconds(1)
        )

        do {
            try await client.startSession(
                sessionID: UUID(),
                meetingTitle: "Daily",
                language: "auto"
            )
            XCTFail("unacknowledged start should time out")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("knowledge_index_start_timeout")
            )
        }
        do {
            try await client.sendAudioFrame(frame(sequence: 0, timestamp: 0))
            XCTFail("timed-out start must not activate audio")
        } catch {
            XCTAssertEqual(error as? WebSocketIPCClientError, .sessionNotActive)
        }
    }

    func testCancelledSessionStartClearsBarrierAndLeavesAudioInactive() async throws {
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
                sessionID: UUID(),
                meetingTitle: "Daily",
                language: "auto"
            )
        }
        try await waitForSentCount(2, transport: transport)
        start.cancel()
        do {
            try await start.value
            XCTFail("cancelled start should throw cancellation")
        } catch {
            XCTAssertTrue(error is CancellationError)
        }

        await client.handleIncoming(.text(serverError("knowledge_index_not_ready")))
        let forwarded = await sink.events
        XCTAssertEqual(forwarded.filter { event in
            guard case let .error(value) = event else { return false }
            return value.code == "knowledge_index_not_ready"
        }.count, 1)
        do {
            try await client.sendAudioFrame(frame(sequence: 0, timestamp: 0))
            XCTFail("cancelled start must not activate audio")
        } catch {
            XCTAssertEqual(error as? WebSocketIPCClientError, .sessionNotActive)
        }
    }

    func testSessionStartTransportLossSuppressesRecoveryAndLeavesAudioInactive() async throws {
        let transport = RecordingWebSocketTransport()
        let recovery = RecoveryRecorder()
        let client = WebSocketIPCClient(
            transport: transport,
            recoveryHandler: { reason in await recovery.record(reason) },
            sessionStartTimeout: .seconds(1),
            sessionStartPollInterval: .milliseconds(1),
            sessionStartRetryInterval: .milliseconds(1)
        )
        let start = Task {
            try await client.startSession(
                sessionID: UUID(),
                meetingTitle: "Daily",
                language: "auto"
            )
        }
        try await waitForSentCount(2, transport: transport)
        await client.handleIncoming(.binary(Data([1, 2, 3])))

        do {
            try await start.value
            XCTFail("transport loss should reject the pending start")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("session_start_transport_lost")
            )
        }
        let recoveryReasons = await recovery.reasons
        let closeCount = await transport.closeCount
        XCTAssertTrue(recoveryReasons.isEmpty)
        XCTAssertEqual(closeCount, 1)
        do {
            try await client.sendAudioFrame(frame(sequence: 0, timestamp: 0))
            XCTFail("transport loss must not activate audio")
        } catch {
            XCTAssertEqual(error as? WebSocketIPCClientError, .sessionNotActive)
        }
    }

    func testSessionStartRetryBoundUsesProductionInterval() async throws {
        let transport = RecordingWebSocketTransport()
        let client = WebSocketIPCClient(
            transport: transport,
            sessionStartTimeout: .milliseconds(120),
            sessionStartPollInterval: .milliseconds(1)
        )
        let start = Task {
            try await client.startSession(
                sessionID: UUID(),
                meetingTitle: "Daily",
                language: "auto"
            )
        }

        try await waitForSentCount(2, transport: transport)
        var messages = try textObjects(await transport.sent)
        await client.handleIncoming(.text(serverError("knowledge_index_not_ready")))
        await client.handleIncoming(.text(heartbeatAck(
            try XCTUnwrap(messages[1]["heartbeat_id"] as? String)
        )))
        try await waitForSentCount(4, transport: transport)
        messages = try textObjects(await transport.sent)
        await client.handleIncoming(.text(serverError("knowledge_index_not_ready")))
        await client.handleIncoming(.text(heartbeatAck(
            try XCTUnwrap(messages[3]["heartbeat_id"] as? String)
        )))

        do {
            try await start.value
            XCTFail("repeated transient rejection should time out")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("knowledge_index_start_timeout")
            )
        }
        let sentCount = await transport.sent.count
        XCTAssertLessThanOrEqual(sentCount, 6)
    }

    func testSessionStartPreservesCancellationThrownBySend() async throws {
        let client = WebSocketIPCClient(
            transport: CancellationOnSendWebSocketTransport(),
            sessionStartTimeout: .seconds(1),
            sessionStartPollInterval: .milliseconds(1),
            sessionStartRetryInterval: .milliseconds(1)
        )

        do {
            try await client.startSession(
                sessionID: UUID(),
                meetingTitle: "Daily",
                language: "auto"
            )
            XCTFail("send cancellation should remain cancellation")
        } catch {
            XCTAssertTrue(error is CancellationError)
        }
    }

    func testSessionStartTranslatesTransportSendFailure() async throws {
        let client = WebSocketIPCClient(
            transport: FailureOnSendWebSocketTransport(),
            sessionStartTimeout: .seconds(1),
            sessionStartPollInterval: .milliseconds(1),
            sessionStartRetryInterval: .milliseconds(1)
        )

        do {
            try await client.startSession(
                sessionID: UUID(),
                meetingTitle: "Daily",
                language: "auto"
            )
            XCTFail("transport send failure should reject the start")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("session_start_transport_lost")
            )
        }
    }

    func testConfigurationSurfacesServerRejectionWithoutWaitingForTimeout() async throws {
        let transport = RecordingWebSocketTransport()
        let client = WebSocketIPCClient(transport: transport)
        let modelRoot = NSHomeDirectory()
            + "/Library/Application Support/AI Meeting Copilot/tests/models"
        let command = try ClientCommand.configureRuntime(
            knowledgeRoot: "/tmp",
            knowledgeRootIdentity: KnowledgeRootIdentity(
                rootUUID: UUID(),
                volumeUUID: nil,
                identityKind: .launchFallback,
                identityProofSHA256: String(repeating: "a", count: 64),
                canonicalPathSHA256: String(repeating: "b", count: 64)
            ),
            meetingOutputRoot: "/tmp",
            modelRoot: modelRoot,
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

        let configure = Task { try await client.configure(command) }
        for _ in 0..<1_000 {
            if await !transport.sent.isEmpty { break }
            try await Task.sleep(for: .milliseconds(1))
        }
        let sentBeforeRejection = await transport.sent
        XCTAssertEqual(sentBeforeRejection.count, 1)
        await client.handleIncoming(.text(
            #"{"protocol_version":1,"type":"error","code":"knowledge_root_identity_mismatch","message":"Command was rejected.","retryable":false}"#
        ))

        do {
            try await configure.value
            XCTFail("configuration should surface the server rejection")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("knowledge_root_identity_mismatch")
            )
        }
        let closeCount = await transport.closeCount
        XCTAssertEqual(closeCount, 1)
    }

    func testPauseCommandCarriesCallerLifecycleCorrelationID() async throws {
        let sessionID = UUID()
        let transport = RecordingWebSocketTransport()
        let client = WebSocketIPCClient(transport: transport)
        await client.activateSession(sessionID)

        let paused = try await client.togglePause(
            sessionID: sessionID,
            operationID: "pause-client-test"
        )
        XCTAssertTrue(paused)

        let sent = await transport.sent
        let value = try XCTUnwrap(sent.compactMap { message -> String? in
            guard case let .text(value) = message else { return nil }
            return value
        }.last)
        let object = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(value.utf8)) as? [String: Any]
        )
        XCTAssertEqual(object["type"] as? String, "pause_session")
        XCTAssertEqual(object["operation_id"] as? String, "pause-client-test")
    }

    func testBinaryFromPythonIsRejectedAndThreeMissedHeartbeatsRecover() async throws {
        let protocolTransport = RecordingWebSocketTransport()
        let protocolRecovery = RecoveryRecorder()
        let protocolClient = WebSocketIPCClient(
            transport: protocolTransport,
            recoveryHandler: { reason in await protocolRecovery.record(reason) }
        )
        await protocolClient.handleIncoming(.binary(Data([1, 2, 3])))
        let protocolReasons = await protocolRecovery.reasons
        XCTAssertEqual(protocolReasons, [.protocolViolation])

        let heartbeatTransport = RecordingWebSocketTransport()
        let heartbeatRecovery = RecoveryRecorder()
        let heartbeatClient = WebSocketIPCClient(
            transport: heartbeatTransport,
            recoveryHandler: { reason in await heartbeatRecovery.record(reason) }
        )
        await heartbeatClient.heartbeatTick(nowNanos: 0)
        await heartbeatClient.heartbeatTick(nowNanos: 2_000_000_000)
        await heartbeatClient.heartbeatTick(nowNanos: 4_000_000_000)
        let heartbeatReasons = await heartbeatRecovery.reasons
        let heartbeatCloseCount = await heartbeatTransport.closeCount
        XCTAssertEqual(heartbeatReasons, [.heartbeatTimeout])
        XCTAssertEqual(heartbeatCloseCount, 1)
    }

    func testObsoleteSuggestionRequestIsDiscardedBeforeUISink() async throws {
        let transport = RecordingWebSocketTransport()
        let sink = EventRecorder()
        let client = WebSocketIPCClient(
            transport: transport,
            eventSink: { event in await sink.record(event) }
        )
        await client.setCurrentRequestID("current")
        let stale = SuggestionEvent.v1(
            type: "suggestion_final",
            sessionID: UUID(),
            utteranceID: "u1",
            revision: 1,
            requestID: "obsolete",
            serviceEmittedMonotonicNanos: 1,
            text: "stale",
            evidenceStatus: .noKnowledgeEvidence,
            endSequence: 3
        )
        let data = try JSONEncoder().encode(ServerEvent.suggestionFinal(stale))
        await client.handleIncoming(.text(String(decoding: data, as: UTF8.self)))
        let events = await sink.events
        XCTAssertTrue(events.isEmpty)
    }

    func testOnlyDeltaEventsAreCoalesced() async throws {
        let sessionID = UUID()
        let sink = EventRecorder()
        let client = WebSocketIPCClient(
            transport: RecordingWebSocketTransport(),
            eventSink: { event in await sink.record(event) }
        )
        await client.activateSession(sessionID)
        await client.setCurrentRequestID("request-1")
        for (timestamp, text) in [(UInt64(1), "first"), (UInt64(2), "latest")] {
            let delta = SuggestionEvent.v1(
                type: "suggestion_delta",
                sessionID: sessionID,
                utteranceID: "u1",
                revision: 1,
                requestID: "request-1",
                serviceEmittedMonotonicNanos: timestamp,
                text: text,
                evidenceStatus: .noKnowledgeEvidence,
                endSequence: 3
            )
            let data = try JSONEncoder().encode(ServerEvent.suggestionDelta(delta))
            await client.handleIncoming(.text(String(decoding: data, as: UTF8.self)))
        }
        await client.flushCoalescedEvents()
        let coalesced = await sink.events
        XCTAssertEqual(coalesced.count, 1)
        guard case let .suggestionDelta(value) = try XCTUnwrap(coalesced.first) else {
            XCTFail("latest suggestion delta expected")
            return
        }
        XCTAssertEqual(value.text, "latest")

        let final = SuggestionEvent.v1(
            type: "suggestion_final",
            sessionID: sessionID,
            utteranceID: "u1",
            revision: 1,
            requestID: "request-1",
            serviceEmittedMonotonicNanos: 3,
            text: "final",
            evidenceStatus: .noKnowledgeEvidence,
            endSequence: 3
        )
        let finalData = try JSONEncoder().encode(ServerEvent.suggestionFinal(final))
        await client.handleIncoming(.text(String(decoding: finalData, as: UTF8.self)))
        let withFinal = await sink.events
        XCTAssertEqual(withFinal.count, 2)
    }

    func testRemoteSpeechInvalidatesQueuedSuggestionAndStaleEvidence() async throws {
        let sessionID = UUID()
        let sink = EventRecorder()
        let client = WebSocketIPCClient(
            transport: RecordingWebSocketTransport(),
            eventSink: { event in await sink.record(event) }
        )
        await client.activateSession(sessionID)
        await client.setCurrentRequestID("request-old")
        let delta = SuggestionEvent.v1(
            type: "suggestion_delta",
            sessionID: sessionID,
            utteranceID: "remote:0:0",
            revision: 1,
            requestID: "request-old",
            serviceEmittedMonotonicNanos: 1,
            text: "old delta",
            evidenceStatus: .noKnowledgeEvidence,
            endSequence: 0
        )
        await client.handleIncoming(.text(String(decoding: try JSONEncoder().encode(
            ServerEvent.suggestionDelta(delta)
        ), as: UTF8.self)))
        await client.handleIncoming(.text(transcriptPartial(sessionID: sessionID)))
        await client.handleIncoming(.text(evidenceDetail(requestID: "request-old")))
        await client.flushCoalescedEvents()

        let currentRequestID = await client.currentRequestID
        XCTAssertNil(currentRequestID)
        let afterRemoteSpeech = await sink.events
        XCTAssertEqual(afterRemoteSpeech.count, 1)
        guard case .transcriptPartial = try XCTUnwrap(afterRemoteSpeech.first) else {
            XCTFail("only the new remote transcript may reach the sink")
            return
        }

        await client.handleIncoming(.text(retrievalStarted(requestID: "request-new")))
        await client.handleIncoming(.text(evidenceDetail(requestID: "request-new")))
        let adoptedRequestID = await client.currentRequestID
        XCTAssertEqual(adoptedRequestID, "request-new")
        let afterRetrieval = await sink.events
        XCTAssertEqual(afterRetrieval.count, 3)
        guard case .evidenceDetail = try XCTUnwrap(afterRetrieval.last) else {
            XCTFail("current-request evidence must reach the sink")
            return
        }
    }

    func testClockDiscontinuityBlocksPostWakeFrameUntilExactResetAck() async throws {
        let sessionID = UUID()
        let transport = RecordingWebSocketTransport()
        let client = WebSocketIPCClient(transport: transport)
        await client.activateSession(sessionID)
        try await client.sendAudioFrame(frame(sequence: 5, timestamp: 1_000_000_000))
        try await client.handleCaptureEvent(.discontinuity(
            reason: .clockDiscontinuity,
            droppedAfterSequence: 5,
            resumeFromSequence: 6
        ))
        try await client.handleCaptureEvent(.frame(frame(
            sequence: 6,
            timestamp: 3_601_000_000_000
        )))

        let beforeAck = await transport.sent
        let resetText = try XCTUnwrap(beforeAck.compactMap { message -> String? in
            guard case let .text(value) = message, value.contains("reset_audio_stream") else {
                return nil
            }
            return value
        }.last)
        let resetObject = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(resetText.utf8)) as? [String: Any]
        )
        let resetID = try XCTUnwrap(resetObject["reset_id"] as? String)
        XCTAssertEqual(beforeAck.filter(\.isBinary).count, 1)

        await client.handleIncoming(.text(resetAck(
            resetID: "stale", sessionID: sessionID, resumeFromSequence: 6
        )))
        let afterStaleAck = await transport.sent
        XCTAssertEqual(afterStaleAck.filter(\.isBinary).count, 1)

        await client.handleIncoming(.text(resetAck(
            resetID: resetID, sessionID: sessionID, resumeFromSequence: 6
        )))
        let afterExactAck = await transport.sent
        let binaryFrames = afterExactAck.compactMap { message -> Data? in
            guard case let .binary(value) = message else { return nil }
            return value
        }
        XCTAssertEqual(binaryFrames.count, 2)
        let postWakeHeader = try BinaryAudioCodec.decodeFrame(
            try XCTUnwrap(binaryFrames.last)
        ).0
        XCTAssertEqual(postWakeHeader.sequence, 6)
        XCTAssertTrue(postWakeHeader.flags & AudioFrameFlag.discontinuity.rawValue != 0)
    }

    func testCheckpointRestoreSendsOverflowResetBeforeReplayBinary() async throws {
        let sessionID = UUID()
        let transport = RecordingWebSocketTransport()
        let client = WebSocketIPCClient(transport: transport)
        let retained = (50...100).map {
            frame(sequence: UInt64($0), timestamp: UInt64($0) * AudioFrame.durationNanos)
        }
        let command = try ClientCommand.resumeCheckpoint(
            meetingID: "meeting-overflow",
            ledgerGeneration: 1,
            lastAudioAck: .v1(sessionID: sessionID, sequence: 10),
            latestSilence: .v1(sessionID: sessionID, sequence: 60),
            lastContextFinal: nil,
            lastSuggestion: .v1(
                sessionID: sessionID,
                triggerUtteranceID: "u1",
                triggerRevision: 1,
                endSequence: 70
            )
        )
        try await client.resumeCheckpoint(
            command,
            sessionID: sessionID,
            retainedFrames: retained
        )
        await client.handleIncoming(.text(checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )))

        let beforeResetAck = await transport.sent
        XCTAssertEqual(beforeResetAck.filter(\.isBinary).count, 0)
        let resetText = try XCTUnwrap(beforeResetAck.compactMap { message -> String? in
            guard case let .text(value) = message, value.contains("reset_audio_stream") else {
                return nil
            }
            return value
        }.last)
        let resetObject = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(resetText.utf8)) as? [String: Any]
        )
        let resetID = try XCTUnwrap(resetObject["reset_id"] as? String)
        await client.handleIncoming(.text(resetAck(
            resetID: resetID,
            sessionID: sessionID,
            resumeFromSequence: 60
        )))

        let afterResetAck = await transport.sent
        let binaries = afterResetAck.compactMap { message -> Data? in
            guard case let .binary(value) = message else { return nil }
            return value
        }
        let headers = try binaries.map { try BinaryAudioCodec.decodeFrame($0).0 }
        XCTAssertEqual(headers.first?.sequence, 60)
        XCTAssertTrue(headers.first.map {
            $0.flags & AudioFrameFlag.replay.rawValue != 0
                && $0.flags & AudioFrameFlag.discontinuity.rawValue != 0
        } == true)
        XCTAssertTrue(headers.first { $0.sequence == 70 }.map {
            $0.flags & AudioFrameFlag.noTrigger.rawValue != 0
        } == true)
        XCTAssertFalse(headers.first { $0.sequence == 71 }.map {
            $0.flags & AudioFrameFlag.noTrigger.rawValue != 0
        } == true)
    }

    private func frame(sequence: UInt64, timestamp: UInt64) -> AudioFrame {
        AudioFrame(
            channel: .remote,
            sequence: sequence,
            captureMonotonicNanos: timestamp,
            flags: 0,
            pcmS16LE: Data(repeating: 0, count: 640)
        )
    }

    private func resetAck(
        resetID: String,
        sessionID: UUID,
        resumeFromSequence: UInt64
    ) -> String {
        #"{"protocol_version":1,"type":"audio_reset_ack","reset_id":"\#(resetID)","session_id":"\#(sessionID.uuidString.lowercased())","resume_from_sequence":\#(resumeFromSequence)}"#
    }

    private func checkpointRestored(
        sessionID: UUID,
        ledgerGeneration: UInt64
    ) -> String {
        #"{"protocol_version":1,"type":"checkpoint_restored","meeting_id":"meeting-overflow","ledger_generation":\#(ledgerGeneration),"last_audio_ack":{"session_id":"\#(sessionID.uuidString.lowercased())","sequence":10},"latest_silence":{"session_id":"\#(sessionID.uuidString.lowercased())","sequence":60},"last_context_final":null,"last_suggestion":{"session_id":"\#(sessionID.uuidString.lowercased())","trigger_utterance_id":"u1","trigger_revision":1,"end_sequence":70}}"#
    }

    private func transcriptPartial(sessionID: UUID) -> String {
        #"{"protocol_version":1,"type":"transcript_partial","session_id":"\#(sessionID.uuidString.lowercased())","utterance_id":"remote:1:1","revision":1,"request_id":null,"service_emitted_monotonic_ns":2,"channel":"remote","start_sequence":1,"end_sequence":1,"capture_start_monotonic_ns":2,"capture_end_monotonic_ns":2,"text":"new speech","language":"en","confidence":1.0}"#
    }

    private func evidenceDetail(requestID: String) -> String {
        #"{"protocol_version":1,"type":"evidence_detail","request_id":"\#(requestID)","index_version":"fixture-v1","sources":[]}"#
    }

    private func retrievalStarted(requestID: String) -> String {
        #"{"protocol_version":1,"type":"retrieval_status","request_id":"\#(requestID)","status":"started","knowledge_source_ids":[]}"#
    }

    private func waitForSentCount(
        _ expectedCount: Int,
        transport: RecordingWebSocketTransport
    ) async throws {
        for _ in 0..<1_000 {
            if await transport.sent.count >= expectedCount { return }
            try await Task.sleep(for: .milliseconds(1))
        }
        XCTFail("timed out waiting for \(expectedCount) sent messages")
        throw WebSocketTransportError.closed
    }

    private func textObjects(
        _ messages: [WebSocketTransportMessage]
    ) throws -> [[String: Any]] {
        try messages.map { message in
            guard case let .text(value) = message else {
                throw WebSocketIPCClientError.invalidFrame
            }
            return try XCTUnwrap(
                JSONSerialization.jsonObject(with: Data(value.utf8)) as? [String: Any]
            )
        }
    }

    private func heartbeatAck(_ heartbeatID: String) -> String {
        #"{"protocol_version":1,"type":"heartbeat_ack","heartbeat_id":"\#(heartbeatID)","service_monotonic_ns":1}"#
    }

    private func serverError(_ code: String) -> String {
        #"{"protocol_version":1,"type":"error","code":"\#(code)","message":"Command was rejected.","retryable":false}"#
    }
}

private extension WebSocketTransportMessage {
    var isBinary: Bool {
        if case .binary = self { return true }
        return false
    }
}

private actor RecoveryRecorder {
    private(set) var reasons: [IPCRecoveryReason] = []
    func record(_ reason: IPCRecoveryReason) { reasons.append(reason) }
}

private actor EventRecorder {
    private(set) var events: [ServerEvent] = []
    func record(_ event: ServerEvent) { events.append(event) }
}

private actor RecordingWebSocketTransport: WebSocketTransporting {
    private(set) var sent: [WebSocketTransportMessage] = []
    private(set) var closeCount = 0
    func connect(endpoint: URL, sessionToken: Data) async throws {}
    func send(_ message: WebSocketTransportMessage) async throws { sent.append(message) }
    func receive() async throws -> WebSocketTransportMessage { throw WebSocketTransportError.closed }
    func close() async { closeCount += 1 }
}

private actor CancellationOnSendWebSocketTransport: WebSocketTransporting {
    func connect(endpoint: URL, sessionToken: Data) async throws {}
    func send(_ message: WebSocketTransportMessage) async throws {
        throw CancellationError()
    }
    func receive() async throws -> WebSocketTransportMessage { throw WebSocketTransportError.closed }
    func close() async {}
}

private actor FailureOnSendWebSocketTransport: WebSocketTransporting {
    func connect(endpoint: URL, sessionToken: Data) async throws {}
    func send(_ message: WebSocketTransportMessage) async throws {
        throw WebSocketTransportError.closed
    }
    func receive() async throws -> WebSocketTransportMessage { throw WebSocketTransportError.closed }
    func close() async {}
}
