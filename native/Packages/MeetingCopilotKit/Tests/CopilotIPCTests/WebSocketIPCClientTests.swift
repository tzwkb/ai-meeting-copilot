import CopilotAudio
import CopilotCore
import Foundation
import XCTest
@testable import CopilotIPC

final class WebSocketIPCClientTests: XCTestCase {
    func testFreshClientRejectsExternalWorkBeforeConnectionAndConfiguration() async throws {
        let sessionID = UUID()
        let transport = RecordingWebSocketTransport()
        let recovery = RecoveryRecorder()
        let client = WebSocketIPCClient(
            transport: transport,
            recoveryHandler: { reason in await recovery.record(reason) }
        )
        await client.activateSession(sessionID)

        do {
            _ = try await client.resumeRecoveredMeeting(meetingID: "before-connect")
            XCTFail("restore requires a connected epoch")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("checkpoint_restore_reconnect_required")
            )
        }
        do {
            try await client.sendAudioFrame(frame(sequence: 1, timestamp: 0))
            XCTFail("audio requires a configured transport")
        } catch is CancellationError {}
        await client.heartbeatTick(nowNanos: 0)

        let sent = await transport.sent
        let reasons = await recovery.reasons
        XCTAssertTrue(sent.isEmpty)
        XCTAssertTrue(reasons.isEmpty)
    }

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
        try await establishConfiguredConnection(client, transport: transport)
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
        try await establishConfiguredConnection(client, transport: transport)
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
        let completion = CompletionRecorder()
        let completionObserver = Task {
            do {
                try await start.value
            } catch {}
            await completion.record()
        }

        await client.handleIncoming(.text(heartbeatAck("periodic-heartbeat")))
        try await Task.sleep(for: .milliseconds(10))
        let sentAfterWrongAck = await transport.sent
        let completedAfterWrongAck = await completion.completed
        XCTAssertEqual(sentAfterWrongAck.count, 2)
        XCTAssertFalse(completedAfterWrongAck)

        await client.handleIncoming(.text(heartbeatAck(heartbeatID)))
        try await start.value
        await completionObserver.value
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
        try await establishConfiguredConnection(client, transport: transport)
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
            sessionStartRetryInterval: .seconds(1)
        )
        try await establishConfiguredConnection(client, transport: transport)
        let clock = ContinuousClock()
        let startedAt = clock.now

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
        XCTAssertLessThan(startedAt.duration(to: clock.now), .milliseconds(200))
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
        try await establishConfiguredConnection(client, transport: transport)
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
        try await establishConfiguredConnection(client, transport: transport)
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
        try await establishConfiguredConnection(client, transport: transport)
        let start = Task {
            try await client.startSession(
                sessionID: UUID(),
                meetingTitle: "Daily",
                language: "auto"
            )
        }
        let responder = Task {
            var nextHeartbeatIndex = 1
            var responseCount = 0
            while true {
                let sent = await transport.sent
                while nextHeartbeatIndex < sent.count {
                    guard case let .text(value) = sent[nextHeartbeatIndex],
                          let object = try? JSONSerialization.jsonObject(
                            with: Data(value.utf8)
                          ) as? [String: Any],
                          let heartbeatID = object["heartbeat_id"] as? String else {
                        return -1
                    }
                    await client.handleIncoming(.text(
                        #"{"protocol_version":1,"type":"error","code":"knowledge_index_not_ready","message":"Command was rejected.","retryable":false}"#
                    ))
                    await client.handleIncoming(.text(
                        #"{"protocol_version":1,"type":"heartbeat_ack","heartbeat_id":"\#(heartbeatID)","service_monotonic_ns":1}"#
                    ))
                    responseCount += 1
                    nextHeartbeatIndex += 2
                }
                if Task.isCancelled { return responseCount }
                await Task.yield()
            }
        }

        do {
            try await start.value
            XCTFail("repeated transient rejection should time out")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("knowledge_index_start_timeout")
            )
        }
        responder.cancel()
        let responseCount = await responder.value
        let sentCount = await transport.sent.count
        XCTAssertEqual(responseCount, sentCount / 2)
        XCTAssertLessThanOrEqual(sentCount, 6)
    }

    func testSessionStartCapsReadinessRetrySleepToRemainingDeadline() async throws {
        let transport = RecordingWebSocketTransport()
        let client = WebSocketIPCClient(
            transport: transport,
            sessionStartTimeout: .milliseconds(40),
            sessionStartPollInterval: .milliseconds(1),
            sessionStartRetryInterval: .seconds(1)
        )
        try await establishConfiguredConnection(client, transport: transport)
        let clock = ContinuousClock()
        let startedAt = clock.now
        let start = Task {
            try await client.startSession(
                sessionID: UUID(),
                meetingTitle: "Daily",
                language: "auto"
            )
        }
        try await waitForSentCount(2, transport: transport)
        let messages = try textObjects(await transport.sent)
        let heartbeatID = try XCTUnwrap(
            messages[1]["heartbeat_id"] as? String
        )
        await client.handleIncoming(.text(serverError("knowledge_index_not_ready")))
        await client.handleIncoming(.text(heartbeatAck(heartbeatID)))

        do {
            try await start.value
            XCTFail("readiness rejection should time out")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("knowledge_index_start_timeout")
            )
        }
        XCTAssertLessThan(startedAt.duration(to: clock.now), .milliseconds(200))
    }

    func testSessionStartPreservesCancellationThrownBySend() async throws {
        let transport = EpochControlledWebSocketTransport()
        let client = WebSocketIPCClient(
            transport: transport,
            sessionStartTimeout: .seconds(1),
            sessionStartPollInterval: .milliseconds(1),
            sessionStartRetryInterval: .milliseconds(1)
        )
        try await establishConfiguredConnection(client, transport: transport)
        await transport.cancelNextSend()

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
        await client.close()
    }

    func testSessionStartTranslatesTransportSendFailure() async throws {
        let transport = EpochControlledWebSocketTransport()
        let client = WebSocketIPCClient(
            transport: transport,
            sessionStartTimeout: .seconds(1),
            sessionStartPollInterval: .milliseconds(1),
            sessionStartRetryInterval: .milliseconds(1)
        )
        try await establishConfiguredConnection(client, transport: transport)
        await transport.failNextSend()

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
        await client.close()
    }

    func testSessionStartSendFailureSuppressesLaterReceiveRecoveryUntilLifecycleReset() async throws {
        let transport = SendFailureThenReceiveFailureTransport()
        let recovery = RecoveryRecorder()
        let client = WebSocketIPCClient(
            transport: transport,
            recoveryHandler: { reason in await recovery.record(reason) },
            sessionStartTimeout: .seconds(1),
            sessionStartPollInterval: .milliseconds(1),
            sessionStartRetryInterval: .milliseconds(1)
        )
        try await client.connect(
            endpoint: try XCTUnwrap(URL(string: "ws://127.0.0.1:8765")),
            sessionToken: Data([1])
        )
        let configuration = try runtimeConfigurationCommand()
        let configure = Task {
            try await client.configure(configuration)
        }
        try await transport.waitForSentCount(2)
        let configurationMessages = await transport.sentMessages()
        let configurationMessage = try XCTUnwrap(configurationMessages.last)
        let configurationObject = try XCTUnwrap(
            textObjects([configurationMessage]).first
        )
        XCTAssertEqual(configurationObject["type"] as? String, "configure_runtime")
        await client.handleIncoming(.text(
            #"{"protocol_version":1,"type":"config_applied","config_revision":1}"#
        ))
        try await configure.value
        await transport.waitForBlockedReceive()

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

        await transport.failReceive()
        await transport.waitForDeliveredReceiveFailure()
        try await Task.sleep(for: .milliseconds(10))
        let beforeReset = await recovery.reasons
        XCTAssertTrue(beforeReset.isEmpty)

        await client.close()
        await client.handleIncoming(.binary(Data([1])))
        let afterReset = await recovery.reasons
        XCTAssertEqual(afterReset, [.protocolViolation])
    }

    func testSessionStartRejectsConcurrentStartWithoutReplacingOwner() async throws {
        let transport = RecordingWebSocketTransport()
        let client = WebSocketIPCClient(
            transport: transport,
            sessionStartTimeout: .milliseconds(200),
            sessionStartPollInterval: .milliseconds(1),
            sessionStartRetryInterval: .milliseconds(1)
        )
        try await establishConfiguredConnection(client, transport: transport)
        let first = Task {
            try await client.startSession(
                sessionID: UUID(),
                meetingTitle: "First",
                language: "auto"
            )
        }
        try await waitForSentCount(2, transport: transport)
        let firstMessages = try textObjects(await transport.sent)
        let firstHeartbeat = try XCTUnwrap(
            firstMessages[1]["heartbeat_id"] as? String
        )

        do {
            try await client.startSession(
                sessionID: UUID(),
                meetingTitle: "Second",
                language: "auto"
            )
            XCTFail("a concurrent start should be rejected")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("session_start_already_pending")
            )
        }
        let sentAfterSecond = await transport.sent
        XCTAssertEqual(sentAfterSecond.count, 2)

        await client.handleIncoming(.text(heartbeatAck(firstHeartbeat)))
        try await first.value
    }

    func testSessionStartCloseInvalidatesOwnerBeforeLateMatchingAck() async throws {
        let transport = BlockingCloseWebSocketTransport()
        let client = WebSocketIPCClient(
            transport: transport,
            sessionStartTimeout: .seconds(1),
            sessionStartPollInterval: .milliseconds(1),
            sessionStartRetryInterval: .milliseconds(1)
        )
        try await establishConfiguredConnection(client, transport: transport)
        let start = Task {
            try await client.startSession(
                sessionID: UUID(),
                meetingTitle: "Daily",
                language: "auto"
            )
        }
        try await transport.waitForSentCount(2)
        let messages = try textObjects(await transport.sent)
        let heartbeatID = try XCTUnwrap(
            messages[1]["heartbeat_id"] as? String
        )

        let closing = Task { await client.close() }
        await transport.waitForCloseStarted()
        await client.handleIncoming(.text(heartbeatAck(heartbeatID)))
        do {
            try await start.value
            XCTFail("late ACK must not accept a start invalidated by close")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("knowledge_index_start_timeout")
            )
        }

        await transport.releaseClose()
        await closing.value
    }

    func testSessionStartRejectsNewStartsUntilEveryInFlightCloseCompletes() async throws {
        let transport = BlockingCloseWebSocketTransport()
        let client = WebSocketIPCClient(
            transport: transport,
            sessionStartTimeout: .seconds(1),
            sessionStartPollInterval: .milliseconds(1),
            sessionStartRetryInterval: .milliseconds(1)
        )
        let firstClose = Task { await client.close() }
        try await transport.waitForCloseCount(1)
        let secondClose = Task { await client.close() }
        try await transport.waitForCloseCount(2)

        let firstStart = Task {
            try await client.startSession(
                sessionID: UUID(),
                meetingTitle: "During two closes",
                language: "auto"
            )
        }
        try await Task.sleep(for: .milliseconds(10))
        var sent = await transport.sent
        var objects = try textObjects(sent)
        let firstInjectedHeartbeat = objects.last?["heartbeat_id"] as? String ?? "late-1"
        await client.handleIncoming(.text(heartbeatAck(firstInjectedHeartbeat)))
        do {
            try await firstStart.value
            XCTFail("start must fail while close is in flight")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("session_start_transport_lost")
            )
        }
        XCTAssertTrue(sent.isEmpty)

        await transport.releaseClose()
        await firstClose.value

        let secondStart = Task {
            try await client.startSession(
                sessionID: UUID(),
                meetingTitle: "During remaining close",
                language: "auto"
            )
        }
        try await Task.sleep(for: .milliseconds(10))
        sent = await transport.sent
        objects = try textObjects(sent)
        let secondInjectedHeartbeat = objects.last?["heartbeat_id"] as? String ?? "late-2"
        await client.handleIncoming(.text(heartbeatAck(secondInjectedHeartbeat)))
        do {
            try await secondStart.value
            XCTFail("one completed close must not clear another close's gate")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("session_start_transport_lost")
            )
        }
        XCTAssertTrue(sent.isEmpty)

        await transport.releaseClose()
        await secondClose.value
        let state = await client.state
        XCTAssertEqual(state, .disconnected)
    }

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

    func testCloseRejectsAudioBeforeTransportCloseCompletes() async throws {
        let transport = BlockingCloseWebSocketTransport()
        let client = WebSocketIPCClient(transport: transport)
        await client.activateSession(UUID())

        let closing = Task { await client.close() }
        await transport.waitForCloseStarted()
        let audioError: Error?
        do {
            try await client.sendAudioFrame(frame(sequence: 1, timestamp: 1))
            audioError = nil
        } catch {
            audioError = error
        }
        await transport.releaseClose()
        await closing.value

        XCTAssertEqual(audioError as? WebSocketIPCClientError, .sessionNotActive)
    }

    func testConfigurationSurfacesServerRejectionWithoutWaitingForTimeout() async throws {
        let transport = RecordingWebSocketTransport()
        let client = WebSocketIPCClient(transport: transport)
        try await establishAuthenticatedConnection(client, transport: transport)
        await transport.clearSent()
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
        try await establishConfiguredConnection(client, transport: transport)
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
        try await establishConfiguredConnection(
            heartbeatClient,
            transport: heartbeatTransport
        )
        await heartbeatClient.heartbeatTick(nowNanos: 0)
        await heartbeatClient.heartbeatTick(nowNanos: 2_000_000_000)
        await heartbeatClient.heartbeatTick(nowNanos: 4_000_000_000)
        let heartbeatReasons = await heartbeatRecovery.reasons
        let heartbeatCloseCount = await heartbeatTransport.closeCount
        XCTAssertEqual(heartbeatReasons, [.heartbeatTimeout])
        XCTAssertEqual(heartbeatCloseCount, 1)
    }

    func testRejectedHeartbeatsDoNotAccumulateDuringConfigurationGate() async throws {
        let transport = EpochControlledWebSocketTransport()
        let recovery = RecoveryRecorder()
        let client = WebSocketIPCClient(
            transport: transport,
            recoveryHandler: { reason in await recovery.record(reason) }
        )
        let connect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 1, count: 32)
            )
        }
        try await transport.waitForReceiver(generation: 1)
        await transport.deliver(.text(ready()), generation: 1)
        try await connect.value

        await client.heartbeatTick(nowNanos: 0)
        await client.heartbeatTick(nowNanos: 2_000_000_000)
        await client.heartbeatTick(nowNanos: 4_000_000_000)

        let reasons = await recovery.reasons
        XCTAssertTrue(reasons.isEmpty)
        await client.close()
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

    func testImmediateFinalFlushesQueuedSuggestionDeltaBeforeFinal() async throws {
        let sessionID = UUID()
        let sink = EventRecorder()
        let client = WebSocketIPCClient(
            transport: RecordingWebSocketTransport(),
            eventSink: { event in await sink.record(event) }
        )
        await client.activateSession(sessionID)
        await client.setCurrentRequestID("request-1")
        let delta = SuggestionEvent.v1(
            type: "suggestion_delta",
            sessionID: sessionID,
            utteranceID: "u1",
            revision: 1,
            requestID: "request-1",
            serviceEmittedMonotonicNanos: 1,
            text: "usable prefix",
            evidenceStatus: .noKnowledgeEvidence,
            endSequence: 3
        )
        let final = SuggestionEvent.v1(
            type: "suggestion_final",
            sessionID: sessionID,
            utteranceID: "u1",
            revision: 1,
            requestID: "request-1",
            serviceEmittedMonotonicNanos: 2,
            text: "usable prefix completed.",
            evidenceStatus: .noKnowledgeEvidence,
            endSequence: 3
        )

        await client.handleIncoming(.text(String(decoding: try JSONEncoder().encode(
            ServerEvent.suggestionDelta(delta)
        ), as: UTF8.self)))
        await client.handleIncoming(.text(String(decoding: try JSONEncoder().encode(
            ServerEvent.suggestionFinal(final)
        ), as: UTF8.self)))
        try await Task.sleep(for: .milliseconds(30))

        let events = await sink.events
        XCTAssertEqual(events.count, 2)
        guard case let .suggestionDelta(receivedDelta) = try XCTUnwrap(events.first),
              case let .suggestionFinal(receivedFinal) = try XCTUnwrap(events.last) else {
            XCTFail("queued delta must be delivered before its final")
            return
        }
        XCTAssertEqual(receivedDelta.text, "usable prefix")
        XCTAssertEqual(receivedFinal.text, "usable prefix completed.")
    }

    func testStreamingPrefixIsNotCoalescedAwayByCompleteDeltaAndImmediateFinal() async throws {
        let sessionID = UUID()
        let sink = EventRecorder()
        let client = WebSocketIPCClient(
            transport: RecordingWebSocketTransport(),
            eventSink: { event in await sink.record(event) }
        )
        await client.activateSession(sessionID)
        await client.setCurrentRequestID("request-1")
        let prefix = SuggestionEvent.v1(
            type: "suggestion_delta",
            sessionID: sessionID,
            utteranceID: "u1",
            revision: 1,
            requestID: "request-1",
            serviceEmittedMonotonicNanos: 1,
            text: "usable prefix…",
            evidenceStatus: .noKnowledgeEvidence,
            generationOrigin: .cloudStreaming,
            llmSucceeded: false,
            endSequence: 3
        )
        let complete = SuggestionEvent.v1(
            type: "suggestion_delta",
            sessionID: sessionID,
            utteranceID: "u1",
            revision: 1,
            requestID: "request-1",
            serviceEmittedMonotonicNanos: 2,
            text: "usable prefix completed.",
            evidenceStatus: .noKnowledgeEvidence,
            endSequence: 3
        )
        let final = SuggestionEvent.v1(
            type: "suggestion_final",
            sessionID: sessionID,
            utteranceID: "u1",
            revision: 1,
            requestID: "request-1",
            serviceEmittedMonotonicNanos: 3,
            text: "usable prefix completed.",
            evidenceStatus: .noKnowledgeEvidence,
            endSequence: 3
        )

        for event in [
            ServerEvent.suggestionDelta(prefix),
            ServerEvent.suggestionDelta(complete),
            ServerEvent.suggestionFinal(final),
        ] {
            await client.handleIncoming(.text(String(decoding: try JSONEncoder().encode(
                event
            ), as: UTF8.self)))
        }
        try await Task.sleep(for: .milliseconds(30))

        let events = await sink.events
        XCTAssertEqual(events.count, 3)
        guard events.count == 3 else { return }
        guard case let .suggestionDelta(receivedPrefix) = try XCTUnwrap(events.first),
              case let .suggestionDelta(receivedComplete) = events[1],
              case let .suggestionFinal(receivedFinal) = try XCTUnwrap(events.last) else {
            XCTFail("streaming prefix, complete delta, and final must retain arrival order")
            return
        }
        XCTAssertEqual(receivedPrefix.generationOrigin, .cloudStreaming)
        XCTAssertEqual(receivedPrefix.text, "usable prefix…")
        XCTAssertEqual(receivedComplete.text, "usable prefix completed.")
        XCTAssertEqual(receivedFinal.text, "usable prefix completed.")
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

    func testFilteredRemoteNoiseKeepsCurrentRequestAndQueuedSuggestion() async throws {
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
            text: "group rank draft",
            evidenceStatus: .noKnowledgeEvidence,
            endSequence: 0
        )
        await client.handleIncoming(.text(String(decoding: try JSONEncoder().encode(
            ServerEvent.suggestionDelta(delta)
        ), as: UTF8.self)))
        await client.handleIncoming(.text(transcriptPartial(
            sessionID: sessionID,
            interruptsCurrentRequest: false
        )))
        await client.flushCoalescedEvents()

        let currentRequestID = await client.currentRequestID
        XCTAssertEqual(currentRequestID, "request-old")
        let events = await sink.events
        XCTAssertEqual(events.count, 2)
        XCTAssertTrue(events.contains {
            if case .suggestionDelta = $0 { return true }
            return false
        })
        XCTAssertTrue(events.contains {
            if case let .transcriptPartial(value) = $0 {
                return value.interruptsCurrentRequest == false
            }
            return false
        })
    }

    func testClockDiscontinuityBlocksPostWakeFrameUntilExactResetAck() async throws {
        let sessionID = UUID()
        let transport = EpochControlledWebSocketTransport()
        let client = WebSocketIPCClient(transport: transport)
        try await establishConfiguredConnection(client, transport: transport)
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

        let beforeAck = await transport.sentMessages()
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
        let pendingDepth = await client.currentResourceQueueDepth()

        await client.handleIncoming(.text(resetAck(
            resetID: "stale", sessionID: sessionID, resumeFromSequence: 6
        )))
        await assertResetRemainsPending(
            client: client,
            transport: transport,
            expectedDepth: pendingDepth,
            expectedBinaryCount: 1
        )

        await client.handleIncoming(.text(resetAck(
            resetID: resetID, sessionID: UUID(), resumeFromSequence: 6
        )))
        await assertResetRemainsPending(
            client: client,
            transport: transport,
            expectedDepth: pendingDepth,
            expectedBinaryCount: 1
        )
        await client.handleIncoming(.text(resetAck(
            resetID: resetID, sessionID: sessionID, resumeFromSequence: 7
        )))
        await assertResetRemainsPending(
            client: client,
            transport: transport,
            expectedDepth: pendingDepth,
            expectedBinaryCount: 1
        )

        await client.handleIncoming(.text(resetAck(
            resetID: resetID, sessionID: sessionID, resumeFromSequence: 6
        )))
        let afterExactAck = await transport.sentMessages()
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
        await client.close()
    }

    func testLiveResetAckDrainKeepsFreshAudioBehindReleasedBatch() async throws {
        let sessionID = UUID()
        let transport = BlockedReplayReconnectTransport(
            binarySendCountBeforeBlocking: 0
        )
        let client = WebSocketIPCClient(transport: transport)
        try await establishConfiguredConnection(client, transport: transport)
        await client.activateSession(sessionID)
        try await client.requestAudioReset(
            reason: .clockDiscontinuity,
            droppedAfterSequence: 5,
            resumeFromSequence: 6
        )
        try await client.sendAudioFrame(frame(sequence: 6, timestamp: 6_000_000_000))
        try await client.sendAudioFrame(frame(sequence: 7, timestamp: 6_020_000_000))

        let beforeAck = await transport.sentMessages()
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
        let exactResetAck = resetAck(
            resetID: resetID,
            sessionID: sessionID,
            resumeFromSequence: 6
        )

        let resetAckHandler = Task {
            await client.handleIncoming(.text(exactResetAck))
        }
        try await transport.waitUntilReplayBlocked()
        let freshFrame = frame(sequence: 8, timestamp: 6_040_000_000)
        let freshSend = Task {
            try await client.sendAudioFrame(freshFrame)
        }
        try await waitForBinaryPermitWaiterCount(1, client: client)
        await transport.releaseReplay()
        try await freshSend.value
        await resetAckHandler.value

        let sequences = try await transport.sentMessages().compactMap { message -> UInt64? in
            guard case let .binary(data) = message else { return nil }
            return try BinaryAudioCodec.decodeFrame(data).0.sequence
        }
        XCTAssertEqual(sequences, [6, 7, 8])
        await client.close()
    }

    func testLiveResetAckOwnsOrderingBeforeWindowLeavesQuarantine() async throws {
        let sessionID = UUID()
        let transport = EpochControlledWebSocketTransport()
        let client = WebSocketIPCClient(transport: transport)
        let preparedBatchGate = SuspensionGate()
        try await establishConfiguredConnection(client, transport: transport)
        await client.activateSession(sessionID)
        await client.installAudioResetBatchPreparedHookForTesting {
            await preparedBatchGate.wait()
        }
        try await client.requestAudioReset(
            reason: .clockDiscontinuity,
            droppedAfterSequence: 5,
            resumeFromSequence: 6
        )
        try await client.sendAudioFrame(frame(sequence: 6, timestamp: 6_000_000_000))
        try await client.sendAudioFrame(frame(sequence: 7, timestamp: 6_020_000_000))

        let beforeAck = await transport.sentMessages()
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
        let exactResetAck = resetAck(
            resetID: resetID,
            sessionID: sessionID,
            resumeFromSequence: 6
        )
        let resetAckHandler = Task {
            await client.handleIncoming(.text(exactResetAck))
        }
        try await preparedBatchGate.waitUntilEntered()

        let freshFrame = frame(sequence: 8, timestamp: 6_040_000_000)
        let freshSend = Task {
            try await client.sendAudioFrame(freshFrame)
        }
        var freshAudioReachedGap = false
        for _ in 0..<1_000 {
            let binaryCount = await transport.sentMessages().filter(\.isBinary).count
            let waiterCount = await client.binarySendPermitWaiterCountForTesting()
            if binaryCount == 1 || waiterCount == 1 {
                freshAudioReachedGap = true
                break
            }
            try await Task.sleep(for: .milliseconds(1))
        }
        XCTAssertTrue(freshAudioReachedGap)
        await preparedBatchGate.release()
        await resetAckHandler.value
        try await freshSend.value

        let sequences = try await transport.sentMessages().compactMap { message -> UInt64? in
            guard case let .binary(data) = message else { return nil }
            return try BinaryAudioCodec.decodeFrame(data).0.sequence
        }
        XCTAssertEqual(sequences, [6, 7, 8])
        await client.close()
    }

    func testCancelledBinaryPermitWaiterCompletesBeforeHolderRelease() async throws {
        let sessionID = UUID()
        let transport = BlockedReplayReconnectTransport(
            binarySendCountBeforeBlocking: 0
        )
        let client = WebSocketIPCClient(transport: transport)
        try await establishConfiguredConnection(client, transport: transport)
        await client.activateSession(sessionID)

        let holderFrame = frame(sequence: 0, timestamp: 0)
        let holder = Task {
            try await client.sendAudioFrame(holderFrame)
        }
        try await transport.waitUntilReplayBlocked()

        let canceledCompletion = CompletionRecorder()
        let canceledFrame = frame(sequence: 1, timestamp: AudioFrame.durationNanos)
        let canceledWaiter = Task {
            _ = try? await client.sendAudioFrame(canceledFrame)
            await canceledCompletion.record()
        }
        for _ in 0..<1_000 {
            if await client.binarySendPermitWaiterCountForTesting() == 1 { break }
            try await Task.sleep(for: .milliseconds(1))
        }
        let queuedWaiterCount = await client.binarySendPermitWaiterCountForTesting()
        XCTAssertEqual(queuedWaiterCount, 1)

        canceledWaiter.cancel()
        for _ in 0..<50 {
            if await canceledCompletion.completed { break }
            try await Task.sleep(for: .milliseconds(1))
        }
        let canceledBeforeRelease = await canceledCompletion.completed
        XCTAssertTrue(canceledBeforeRelease)
        let waiterCountBeforeSuccessor = await client.binarySendPermitWaiterCountForTesting()

        let successorFrame = frame(sequence: 2, timestamp: 2 * AudioFrame.durationNanos)
        let successor = Task {
            try await client.sendAudioFrame(successorFrame)
        }
        for _ in 0..<1_000 {
            let count = await client.binarySendPermitWaiterCountForTesting()
            if count > waiterCountBeforeSuccessor { break }
            try await Task.sleep(for: .milliseconds(1))
        }
        let waiterCountWithSuccessor = await client.binarySendPermitWaiterCountForTesting()
        XCTAssertGreaterThan(waiterCountWithSuccessor, waiterCountBeforeSuccessor)
        await transport.releaseReplay()
        try await holder.value
        await canceledWaiter.value
        try await successor.value

        let sequences = try await transport.sentMessages().compactMap { message -> UInt64? in
            guard case let .binary(data) = message else { return nil }
            return try BinaryAudioCodec.decodeFrame(data).0.sequence
        }
        XCTAssertEqual(sequences, [0, 2])
        let finalWaiterCount = await client.binarySendPermitWaiterCountForTesting()
        XCTAssertEqual(finalWaiterCount, 0)
        await client.close()
    }

    func testBinaryPermitHandsOffToMultipleWaitersInFIFOOrder() async throws {
        let sessionID = UUID()
        let transport = BlockedReplayReconnectTransport(
            binarySendCountBeforeBlocking: 0
        )
        let client = WebSocketIPCClient(transport: transport)
        try await establishConfiguredConnection(client, transport: transport)
        await client.activateSession(sessionID)

        let holderFrame = frame(sequence: 0, timestamp: 0)
        let holder = Task {
            try await client.sendAudioFrame(holderFrame)
        }
        try await transport.waitUntilReplayBlocked()

        let firstFrame = frame(sequence: 1, timestamp: AudioFrame.durationNanos)
        let first = Task { try await client.sendAudioFrame(firstFrame) }
        try await waitForBinaryPermitWaiterCount(1, client: client)

        let secondFrame = frame(sequence: 2, timestamp: 2 * AudioFrame.durationNanos)
        let second = Task { try await client.sendAudioFrame(secondFrame) }
        try await waitForBinaryPermitWaiterCount(2, client: client)

        let thirdFrame = frame(sequence: 3, timestamp: 3 * AudioFrame.durationNanos)
        let third = Task { try await client.sendAudioFrame(thirdFrame) }
        try await waitForBinaryPermitWaiterCount(3, client: client)

        await transport.releaseReplay()
        try await holder.value
        try await first.value
        try await second.value
        try await third.value

        let sequences = try await transport.sentMessages().compactMap { message -> UInt64? in
            guard case let .binary(data) = message else { return nil }
            return try BinaryAudioCodec.decodeFrame(data).0.sequence
        }
        XCTAssertEqual(sequences, [0, 1, 2, 3])
        await client.close()
    }

    func testBinaryPermitHandsOffAfterHolderSendFailure() async throws {
        let sessionID = UUID()
        let transport = BlockedReplayReconnectTransport(
            binarySendCountBeforeBlocking: 0,
            failFirstBlockedBinaryOnRelease: true
        )
        let client = WebSocketIPCClient(transport: transport)
        try await establishConfiguredConnection(client, transport: transport)
        await client.activateSession(sessionID)

        let holderFrame = frame(sequence: 0, timestamp: 0)
        let holder = Task {
            try await client.sendAudioFrame(holderFrame)
        }
        try await transport.waitUntilReplayBlocked()
        let successorFrame = frame(sequence: 1, timestamp: AudioFrame.durationNanos)
        let successor = Task {
            try await client.sendAudioFrame(successorFrame)
        }
        try await waitForBinaryPermitWaiterCount(1, client: client)

        await transport.releaseReplay()
        do {
            try await holder.value
            XCTFail("the configured holder send must fail")
        } catch {
            XCTAssertEqual(error as? WebSocketTransportError, .closed)
        }
        try await successor.value

        let sequences = try await transport.sentMessages().compactMap { message -> UInt64? in
            guard case let .binary(data) = message else { return nil }
            return try BinaryAudioCodec.decodeFrame(data).0.sequence
        }
        XCTAssertEqual(sequences, [0, 1])
        await client.close()
    }

    func testQueuedBinaryPermitWaiterCannotCrossConnectionGeneration() async throws {
        let sessionID = UUID()
        let transport = BlockedReplayReconnectTransport(
            binarySendCountBeforeBlocking: 0
        )
        let client = WebSocketIPCClient(transport: transport)
        try await establishConfiguredConnection(client, transport: transport)
        await client.activateSession(sessionID)

        let holderFrame = frame(sequence: 0, timestamp: 0)
        let holder = Task {
            try await client.sendAudioFrame(holderFrame)
        }
        try await transport.waitUntilReplayBlocked()
        let queuedFrame = frame(sequence: 1, timestamp: AudioFrame.durationNanos)
        let queued = Task {
            try await client.sendAudioFrame(queuedFrame)
        }
        try await waitForBinaryPermitWaiterCount(1, client: client)

        let reconnect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 2, count: 32)
            )
        }
        try await Task.sleep(for: .milliseconds(5))
        let connectsWhileBlocked = await transport.connectCountValue()
        XCTAssertEqual(connectsWhileBlocked, 0)

        await transport.releaseReplay()
        do {
            try await holder.value
            XCTFail("the old-generation holder must be invalidated")
        } catch is CancellationError {}
        do {
            try await queued.value
            XCTFail("the queued old-generation frame must be invalidated")
        } catch is CancellationError {}
        try await reconnect.value

        let sequences = try await transport.sentMessages().compactMap { message -> UInt64? in
            guard case let .binary(data) = message else { return nil }
            return try BinaryAudioCodec.decodeFrame(data).0.sequence
        }
        let binaryGenerations = await transport.recordedBinaryGenerations()
        XCTAssertEqual(sequences, [0])
        XCTAssertEqual(binaryGenerations, [1])
        await client.close()
    }

    func testAudioResetSendFailureForcesTransportRecovery() async throws {
        let sessionID = UUID()
        let transport = EpochControlledWebSocketTransport()
        let recovery = RecoveryRecorder()
        let client = WebSocketIPCClient(
            transport: transport,
            recoveryHandler: { reason in await recovery.record(reason) }
        )
        try await establishConfiguredConnection(client, transport: transport)
        await client.activateSession(sessionID)
        await transport.failNextSend()

        do {
            try await client.requestAudioReset(
                reason: .captureOverrun,
                droppedAfterSequence: 9,
                resumeFromSequence: 10
            )
            XCTFail("reset send failure should be surfaced")
        } catch {
            XCTAssertEqual(error as? WebSocketTransportError, .closed)
        }
        let state = await client.state
        let reasons = await recovery.reasons
        XCTAssertEqual(state, .recovering)
        XCTAssertEqual(reasons, [.transportClosed])
        do {
            try await client.requestAudioReset(
                reason: .captureOverrun,
                droppedAfterSequence: 19,
                resumeFromSequence: 20
            )
            XCTFail("failed reset must keep external sends closed until reconnect")
        } catch is CancellationError {}
        await client.close()
    }

    func testServerErrorDuringAudioResetClearsQuarantineAndRecovers() async throws {
        let sessionID = UUID()
        let transport = EpochControlledWebSocketTransport()
        let recovery = RecoveryRecorder()
        let client = WebSocketIPCClient(
            transport: transport,
            recoveryHandler: { reason in await recovery.record(reason) }
        )
        try await establishConfiguredConnection(client, transport: transport)
        await client.activateSession(sessionID)
        try await client.requestAudioReset(
            reason: .captureOverrun,
            droppedAfterSequence: 9,
            resumeFromSequence: 10
        )
        try await client.sendAudioFrame(frame(
            sequence: 10,
            timestamp: 10 * AudioFrame.durationNanos
        ))

        await client.handleIncoming(.text(serverError("audio_reset_rejected")))

        let state = await client.state
        let reasons = await recovery.reasons
        let depth = await client.currentResourceQueueDepth()
        XCTAssertEqual(state, .recovering)
        XCTAssertEqual(reasons, [.transportClosed])
        XCTAssertEqual(depth, 0)
        await client.close()
    }

    func testCheckpointRestoreSendsOverflowResetBeforeReplayBinary() async throws {
        let sessionID = UUID()
        let transport = RecordingWebSocketTransport()
        let client = WebSocketIPCClient(transport: transport)
        try await establishConfiguredConnection(client, transport: transport)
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
        let token = try await client.resumeCheckpoint(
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
        let completion = CompletionRecorder()
        let wait = Task {
            try await client.waitForCheckpointRestore(
                token,
                timeout: .seconds(1),
                pollInterval: .milliseconds(1)
            )
            await completion.record()
        }
        try await Task.sleep(for: .milliseconds(5))
        let completedBeforeAck = await completion.completed
        let checkpointBeforeAck = await client.checkpoint
        XCTAssertFalse(completedBeforeAck)
        XCTAssertNil(checkpointBeforeAck)

        await client.handleIncoming(.text(resetAck(
            resetID: resetID,
            sessionID: sessionID,
            resumeFromSequence: 60
        )))
        try await wait.value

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
        let completedAfterAck = await completion.completed
        let checkpointAfterAck = await client.checkpoint
        XCTAssertTrue(completedAfterAck)
        XCTAssertEqual(checkpointAfterAck?.ledgerGeneration, 2)
    }

    func testOverflowCheckpointRestoreTimesOutWithoutResetAck() async throws {
        let sessionID = UUID()
        let transport = EpochControlledWebSocketTransport()
        let client = WebSocketIPCClient(transport: transport)
        try await establishConfiguredConnection(client, transport: transport)
        let command = try ClientCommand.resumeCheckpoint(
            meetingID: "meeting-overflow",
            ledgerGeneration: 1,
            lastAudioAck: .v1(sessionID: sessionID, sequence: 10),
            latestSilence: .v1(sessionID: sessionID, sequence: 60),
            lastContextFinal: nil,
            lastSuggestion: nil
        )
        let token = try await client.resumeCheckpoint(
            command,
            sessionID: sessionID,
            retainedFrames: (50...100).map {
                frame(
                    sequence: UInt64($0),
                    timestamp: UInt64($0) * AudioFrame.durationNanos
                )
            }
        )
        await client.handleIncoming(.text(checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )))

        do {
            try await client.waitForCheckpointRestore(
                token,
                timeout: .milliseconds(5),
                pollInterval: .milliseconds(1)
            )
            XCTFail("missing reset ack must not complete checkpoint restore")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("checkpoint_restore_timeout")
            )
        }
        let checkpoint = await client.checkpoint
        let depth = await client.currentResourceQueueDepth()
        XCTAssertNil(checkpoint)
        XCTAssertEqual(depth, 0)
        await client.close()
    }

    func testDeactivateSessionDropsLateCheckpointRestoreFromCancelledResume() async throws {
        let sessionID = UUID()
        let sink = EventRecorder()
        let transport = RecordingWebSocketTransport()
        let client = WebSocketIPCClient(
            transport: transport,
            eventSink: { event in await sink.record(event) }
        )
        try await establishConfiguredConnection(client, transport: transport)
        let command = try ClientCommand.resumeCheckpoint(
            meetingID: "meeting-overflow",
            ledgerGeneration: 1,
            lastAudioAck: .v1(sessionID: sessionID, sequence: 10),
            latestSilence: nil,
            lastContextFinal: nil,
            lastSuggestion: nil
        )
        try await client.resumeCheckpoint(
            command,
            sessionID: sessionID,
            retainedFrames: []
        )

        await client.deactivateSession()
        await client.handleIncoming(.text(checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )))

        let checkpoint = await client.checkpoint
        let restoredEvents = await sink.events.filter {
            if case .checkpointRestored = $0 { return true }
            return false
        }
        XCTAssertNil(checkpoint)
        XCTAssertTrue(restoredEvents.isEmpty)
        do {
            _ = try await client.resumeRecoveredMeeting(meetingID: "meeting-overflow")
            XCTFail("deactivated restore should require reconnect")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("checkpoint_restore_reconnect_required")
            )
        }
    }

    func testExplicitRecoveredMeetingResumeOwnsCheckpointRestore() async throws {
        let sessionID = UUID()
        let sink = EventRecorder()
        let transport = RecordingWebSocketTransport()
        let client = WebSocketIPCClient(
            transport: transport,
            eventSink: { event in await sink.record(event) }
        )
        try await establishConfiguredConnection(client, transport: transport)

        try await client.resumeRecoveredMeeting(meetingID: "meeting-overflow")
        await client.handleIncoming(.text(checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )))

        let checkpoint = await client.checkpoint
        let restoredEvents = await sink.events.filter {
            if case .checkpointRestored = $0 { return true }
            return false
        }
        XCTAssertEqual(checkpoint?.meetingID, "meeting-overflow")
        XCTAssertEqual(restoredEvents.count, 1)
    }

    func testCancelledRecoveredMeetingResumeDropsLateCheckpointRestore() async throws {
        let sessionID = UUID()
        let sink = EventRecorder()
        let transport = RecordingWebSocketTransport()
        let client = WebSocketIPCClient(
            transport: transport,
            eventSink: { event in await sink.record(event) }
        )
        try await establishConfiguredConnection(client, transport: transport)
        let token = try await client.resumeRecoveredMeeting(meetingID: "meeting-overflow")

        await client.cancelCheckpointRestore(token)
        await client.handleIncoming(.text(checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )))

        let checkpoint = await client.checkpoint
        let restoredEvents = await sink.events.filter {
            if case .checkpointRestored = $0 { return true }
            return false
        }
        XCTAssertNil(checkpoint)
        XCTAssertTrue(restoredEvents.isEmpty)
        do {
            _ = try await client.resumeRecoveredMeeting(meetingID: "meeting-overflow")
            XCTFail("cancelled restore should require reconnect")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("checkpoint_restore_reconnect_required")
            )
        }
    }

    func testRecoveredMeetingServerErrorDropsLateCheckpointRestore() async throws {
        let sessionID = UUID()
        let transport = RecordingWebSocketTransport()
        let sink = EventRecorder()
        let client = WebSocketIPCClient(
            transport: transport,
            eventSink: { event in await sink.record(event) }
        )
        try await establishConfiguredConnection(client, transport: transport)
        try await client.resumeRecoveredMeeting(meetingID: "meeting-overflow")

        await client.handleIncoming(.text(serverError("checkpoint_unavailable")))
        for meetingID in ["meeting-overflow", "different-meeting"] {
            do {
                _ = try await client.resumeRecoveredMeeting(meetingID: meetingID)
                XCTFail("restore failure should require reconnect")
            } catch {
                XCTAssertEqual(
                    error as? WebSocketIPCClientError,
                    .serverRejected("checkpoint_restore_reconnect_required")
                )
            }
        }
        let eventCountAfterError = await sink.events.count
        let binaryCountAfterError = await transport.sent.filter(\.isBinary).count
        await client.handleIncoming(.text(checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )))

        let checkpoint = await client.checkpoint
        let events = await sink.events
        let binaryCount = await transport.sent.filter(\.isBinary).count
        XCTAssertNil(checkpoint)
        XCTAssertEqual(events.count, eventCountAfterError)
        XCTAssertEqual(binaryCount, binaryCountAfterError)
    }

    func testAutomaticCheckpointResumeServerErrorDropsLateRestoreWithoutReplay() async throws {
        let sessionID = UUID()
        let transport = RecordingWebSocketTransport()
        let sink = EventRecorder()
        let client = WebSocketIPCClient(
            transport: transport,
            eventSink: { event in await sink.record(event) }
        )
        try await establishConfiguredConnection(client, transport: transport)
        let command = try ClientCommand.resumeCheckpoint(
            meetingID: "meeting-overflow",
            ledgerGeneration: 1,
            lastAudioAck: .v1(sessionID: sessionID, sequence: 10),
            latestSilence: nil,
            lastContextFinal: nil,
            lastSuggestion: nil
        )
        try await client.resumeCheckpoint(
            command,
            sessionID: sessionID,
            retainedFrames: [frame(
                sequence: 11,
                timestamp: 11 * AudioFrame.durationNanos
            )]
        )

        await client.handleIncoming(.text(serverError("checkpoint_unavailable")))
        let eventCountAfterError = await sink.events.count
        let binaryCountAfterError = await transport.sent.filter(\.isBinary).count
        await client.handleIncoming(.text(checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )))

        let checkpoint = await client.checkpoint
        let events = await sink.events
        let binaryCount = await transport.sent.filter(\.isBinary).count
        XCTAssertNil(checkpoint)
        XCTAssertEqual(events.count, eventCountAfterError)
        XCTAssertEqual(binaryCount, binaryCountAfterError)
    }

    func testAutomaticCheckpointResumeTimeoutDropsLateRestoreWithoutReplay() async throws {
        let sessionID = UUID()
        let transport = RecordingWebSocketTransport()
        let sink = EventRecorder()
        let client = WebSocketIPCClient(
            transport: transport,
            eventSink: { event in await sink.record(event) }
        )
        try await establishConfiguredConnection(client, transport: transport)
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
            retainedFrames: [frame(
                sequence: 11,
                timestamp: 11 * AudioFrame.durationNanos
            )]
        )

        do {
            try await client.waitForCheckpointRestore(
                token,
                timeout: .milliseconds(5),
                pollInterval: .milliseconds(1)
            )
            XCTFail("missing checkpoint restore should time out")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("checkpoint_restore_timeout")
            )
        }
        for meetingID in ["meeting-overflow", "different-meeting"] {
            do {
                _ = try await client.resumeRecoveredMeeting(meetingID: meetingID)
                XCTFail("timed-out restore should require reconnect")
            } catch {
                XCTAssertEqual(
                    error as? WebSocketIPCClientError,
                    .serverRejected("checkpoint_restore_reconnect_required")
                )
            }
        }
        await client.handleIncoming(.text(checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )))

        let checkpoint = await client.checkpoint
        let restoredEvents = await sink.events.filter {
            if case .checkpointRestored = $0 { return true }
            return false
        }
        let binaryCount = await transport.sent.filter(\.isBinary).count
        XCTAssertNil(checkpoint)
        XCTAssertTrue(restoredEvents.isEmpty)
        XCTAssertEqual(binaryCount, 0)
    }

    func testAutomaticCheckpointResumeSendFailureDropsLateRestoreWithoutReplay() async throws {
        let sessionID = UUID()
        let sink = EventRecorder()
        let transport = EpochControlledWebSocketTransport()
        let client = WebSocketIPCClient(
            transport: transport,
            eventSink: { event in await sink.record(event) }
        )
        try await establishConfiguredConnection(client, transport: transport)
        await transport.failNextSend()
        let command = try ClientCommand.resumeCheckpoint(
            meetingID: "meeting-overflow",
            ledgerGeneration: 1,
            lastAudioAck: .v1(sessionID: sessionID, sequence: 10),
            latestSilence: nil,
            lastContextFinal: nil,
            lastSuggestion: nil
        )

        do {
            _ = try await client.resumeCheckpoint(
                command,
                sessionID: sessionID,
                retainedFrames: [frame(
                    sequence: 11,
                    timestamp: 11 * AudioFrame.durationNanos
                )]
            )
            XCTFail("resume send failure should be surfaced")
        } catch WebSocketTransportError.closed {}
        await client.handleIncoming(.text(checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )))

        let checkpoint = await client.checkpoint
        let restoredEvents = await sink.events.filter {
            if case .checkpointRestored = $0 { return true }
            return false
        }
        XCTAssertNil(checkpoint)
        XCTAssertTrue(restoredEvents.isEmpty)
        do {
            _ = try await client.resumeRecoveredMeeting(meetingID: "meeting-overflow")
            XCTFail("restore send failure should require reconnect")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("checkpoint_restore_reconnect_required")
            )
        }
        await client.close()
    }

    func testConnectResetDropsLateAutomaticCheckpointRestore() async throws {
        let sessionID = UUID()
        let transport = RecordingWebSocketTransport()
        let sink = EventRecorder()
        let client = WebSocketIPCClient(
            transport: transport,
            eventSink: { event in await sink.record(event) }
        )
        try await establishConfiguredConnection(client, transport: transport)
        let command = try ClientCommand.resumeCheckpoint(
            meetingID: "meeting-overflow",
            ledgerGeneration: 1,
            lastAudioAck: .v1(sessionID: sessionID, sequence: 10),
            latestSilence: nil,
            lastContextFinal: nil,
            lastSuggestion: nil
        )
        _ = try await client.resumeCheckpoint(
            command,
            sessionID: sessionID,
            retainedFrames: []
        )

        let reconnect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 1, count: 32)
            )
        }
        try await transport.waitForSentCount(2)
        await transport.deliver(.text(ready()))
        try await reconnect.value
        await client.handleIncoming(.text(checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )))

        let checkpoint = await client.checkpoint
        let restoredEvents = await sink.events.filter {
            if case .checkpointRestored = $0 { return true }
            return false
        }
        XCTAssertNil(checkpoint)
        XCTAssertTrue(restoredEvents.isEmpty)
        await client.close()
    }

    func testSecondRestoreIsRejectedWhileFirstTokenWaits() async throws {
        let sessionID = UUID()
        let transport = RecordingWebSocketTransport()
        let client = WebSocketIPCClient(transport: transport)
        try await establishConfiguredConnection(client, transport: transport)
        let oldToken = try await client.resumeRecoveredMeeting(
            meetingID: "meeting-overflow"
        )
        let wait = Task {
            try await client.waitForCheckpointRestore(
                oldToken,
                timeout: .seconds(1),
                pollInterval: .milliseconds(1)
            )
        }
        try await Task.sleep(for: .milliseconds(5))

        do {
            _ = try await client.resumeRecoveredMeeting(meetingID: "meeting-overflow")
            XCTFail("a replacement restore must not overwrite the waiting owner")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("checkpoint_restore_in_progress")
            )
        }
        await client.handleIncoming(.text(checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )))
        try await wait.value

        let checkpoint = await client.checkpoint
        XCTAssertEqual(checkpoint?.meetingID, "meeting-overflow")
    }

    func testCompletedUnclaimedRestoreBlocksNewAttemptUntilExactTokenClaimsIt() async throws {
        let sessionID = UUID()
        let transport = RecordingWebSocketTransport()
        let client = WebSocketIPCClient(transport: transport)
        try await establishConfiguredConnection(client, transport: transport)
        let token = try await client.resumeRecoveredMeeting(
            meetingID: "meeting-overflow"
        )
        await client.handleIncoming(.text(checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )))

        do {
            _ = try await client.resumeRecoveredMeeting(meetingID: "different-meeting")
            XCTFail("an unclaimed completed restore must keep exclusive ownership")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("checkpoint_restore_in_progress")
            )
        }
        try await client.waitForCheckpointRestore(
            token,
            timeout: .milliseconds(20),
            pollInterval: .milliseconds(1)
        )
        do {
            _ = try await client.resumeRecoveredMeeting(meetingID: "meeting-overflow")
            XCTFail("a consumed restore epoch must require reconnect")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("checkpoint_restore_reconnect_required")
            )
        }

        let checkpoint = await client.checkpoint
        XCTAssertEqual(checkpoint?.meetingID, "meeting-overflow")
    }

    func testCheckpointWaitCompletesOnlyAfterRestoreEventSinkFinishes() async throws {
        let sessionID = UUID()
        let sink = BlockingEventSink()
        let transport = RecordingWebSocketTransport()
        let client = WebSocketIPCClient(
            transport: transport,
            eventSink: { event in
                if case .checkpointRestored = event {
                    await sink.wait()
                }
            }
        )
        try await establishConfiguredConnection(client, transport: transport)
        let token = try await client.resumeRecoveredMeeting(
            meetingID: "meeting-overflow"
        )
        let restored = checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )
        let incoming = Task {
            await client.handleIncoming(.text(restored))
        }
        await sink.waitUntilEntered()
        let completion = CompletionRecorder()
        let wait = Task {
            try await client.waitForCheckpointRestore(
                token,
                timeout: .seconds(1),
                pollInterval: .milliseconds(1)
            )
            await completion.record()
        }

        try await Task.sleep(for: .milliseconds(5))
        let completedBeforeSink = await completion.completed
        XCTAssertFalse(completedBeforeSink)
        await sink.release()
        await incoming.value
        try await wait.value
        let completedAfterSink = await completion.completed
        XCTAssertTrue(completedAfterSink)
    }

    func testReconnectWaitsForRestoreEventSinkBeforeOpeningNewTransport() async throws {
        let sessionID = UUID()
        let transport = BlockedReplayReconnectTransport()
        let sink = BlockingEventSink()
        let client = WebSocketIPCClient(
            transport: transport,
            eventSink: { event in
                if case .checkpointRestored = event {
                    await sink.wait()
                }
            }
        )
        try await establishConfiguredConnection(client, transport: transport)
        _ = try await client.resumeRecoveredMeeting(meetingID: "meeting-overflow")
        let restored = checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )
        let incoming = Task {
            await client.handleIncoming(.text(restored))
        }
        await sink.waitUntilEntered()

        let reconnect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 2, count: 32)
            )
        }
        try await Task.sleep(for: .milliseconds(5))
        let connectCountWhileSinkBlocked = await transport.connectCountValue()
        XCTAssertEqual(connectCountWhileSinkBlocked, 0)

        await sink.release()
        await incoming.value
        try await reconnect.value
        let checkpoint = await client.checkpoint
        XCTAssertNil(checkpoint)
        await client.close()
    }

    func testDeactivateDuringRestoreEventSinkCannotCompleteExpiredToken() async throws {
        let sessionID = UUID()
        let sink = BlockingEventSink()
        let transport = RecordingWebSocketTransport()
        let client = WebSocketIPCClient(
            transport: transport,
            eventSink: { event in
                if case .checkpointRestored = event {
                    await sink.wait()
                }
            }
        )
        try await establishConfiguredConnection(client, transport: transport)
        let token = try await client.resumeRecoveredMeeting(
            meetingID: "meeting-overflow"
        )
        let restored = checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )
        let incoming = Task {
            await client.handleIncoming(.text(restored))
        }
        await sink.waitUntilEntered()

        await client.deactivateSession()
        await sink.release()
        await incoming.value
        do {
            try await client.waitForCheckpointRestore(
                token,
                timeout: .milliseconds(20),
                pollInterval: .milliseconds(1)
            )
            XCTFail("deactivated processing token must not complete")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("checkpoint_restore_reconnect_required")
            )
        }

        let checkpoint = await client.checkpoint
        XCTAssertNil(checkpoint)
    }

    func testReconnectStartsNewRestoreEpochAndDropsOldReceiveLoopRestore() async throws {
        let sessionID = UUID()
        let transport = EpochControlledWebSocketTransport()
        let sink = EventRecorder()
        let client = WebSocketIPCClient(
            transport: transport,
            eventSink: { event in await sink.record(event) }
        )
        let firstConnect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 1, count: 32)
            )
        }
        try await transport.waitForReceiver(generation: 1)
        await transport.deliver(.text(ready()), generation: 1)
        try await firstConnect.value
        let configuration = try runtimeConfigurationCommand()
        let firstConfigureBaseline = await transport.sentCountValue()
        let firstConfigure = Task {
            try await client.configure(configuration)
        }
        try await assertConfigureRuntimeSent(
            after: firstConfigureBaseline,
            transport: transport
        )
        await transport.deliver(
            .text(#"{"protocol_version":1,"type":"config_applied","config_revision":1}"#),
            generation: 1
        )
        try await firstConfigure.value
        try await transport.waitForReceiver(generation: 1)
        let expiredToken = try await client.resumeRecoveredMeeting(
            meetingID: "meeting-overflow"
        )
        do {
            try await client.waitForCheckpointRestore(
                expiredToken,
                timeout: .milliseconds(5),
                pollInterval: .milliseconds(1)
            )
            XCTFail("first connection restore should time out")
        } catch {}

        let reconnect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 2, count: 32)
            )
        }
        try await transport.waitForReceiver(generation: 2)
        await transport.deliver(.text(ready()), generation: 2)
        try await reconnect.value
        let secondConfigureBaseline = await transport.sentCountValue()
        let secondConfigure = Task {
            try await client.configure(configuration)
        }
        try await assertConfigureRuntimeSent(
            after: secondConfigureBaseline,
            transport: transport
        )
        await transport.deliver(
            .text(#"{"protocol_version":1,"type":"config_applied","config_revision":2}"#),
            generation: 2
        )
        try await secondConfigure.value
        let currentToken = try await client.resumeRecoveredMeeting(
            meetingID: "meeting-overflow"
        )
        let currentWait = Task {
            try await client.waitForCheckpointRestore(
                currentToken,
                timeout: .seconds(1),
                pollInterval: .milliseconds(1)
            )
        }

        await transport.deliver(.text(checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )), generation: 1)
        try await Task.sleep(for: .milliseconds(5))
        let checkpointAfterOldResponse = await client.checkpoint
        XCTAssertNil(checkpointAfterOldResponse)
        await transport.deliver(.text(checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 3
        )), generation: 2)
        try await currentWait.value

        let checkpoint = await client.checkpoint
        let restoredEvents = await sink.events.filter {
            if case .checkpointRestored = $0 { return true }
            return false
        }
        XCTAssertEqual(checkpoint?.ledgerGeneration, 3)
        XCTAssertEqual(restoredEvents.count, 1)
        await client.close()
    }

    func testCloseInvalidatesBlockedConnectBeforeLateCompletion() async throws {
        let transport = BlockedConnectWebSocketTransport()
        let client = WebSocketIPCClient(transport: transport)
        let connect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 1, count: 32)
            )
        }
        await transport.waitUntilConnectEntered()

        await client.close()
        await transport.releaseConnect()
        do {
            try await connect.value
            XCTFail("a closed client must not be revived by late connect completion")
        } catch is CancellationError {}

        let state = await client.state
        let sendCount = await transport.sentCount()
        XCTAssertEqual(state, .disconnected)
        XCTAssertEqual(sendCount, 0)
        do {
            _ = try await client.resumeRecoveredMeeting(meetingID: "meeting-overflow")
            XCTFail("close should require a fresh successful reconnect")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("checkpoint_restore_reconnect_required")
            )
        }

        try await client.connect(
            endpoint: URL(string: "ws://127.0.0.1:1")!,
            sessionToken: Data(repeating: 2, count: 32)
        )
        let connectCount = await transport.connectCountValue()
        XCTAssertEqual(connectCount, 2)
        await client.close()
    }

    func testConcurrentConnectWaitsForStaleOwnerCleanup() async throws {
        let transport = BlockedConnectWebSocketTransport()
        let client = WebSocketIPCClient(transport: transport)
        let first = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 1, count: 32)
            )
        }
        await transport.waitUntilConnectEntered()

        let second = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 2, count: 32)
            )
        }
        try await Task.sleep(for: .milliseconds(5))
        let callsWhileFirstBlocked = await transport.connectCountValue()
        XCTAssertEqual(callsWhileFirstBlocked, 1)

        await transport.releaseConnect()
        do {
            try await first.value
            XCTFail("the superseded connect must not become current")
        } catch is CancellationError {}
        try await second.value
        let finalConnectCount = await transport.connectCountValue()
        XCTAssertEqual(finalConnectCount, 2)
        await client.close()
    }

    func testReplaySendFailureDoesNotCommitRestoredCheckpoint() async throws {
        let sessionID = UUID()
        let transport = ReplayFailureWebSocketTransport()
        let sink = EventRecorder()
        let client = WebSocketIPCClient(
            transport: transport,
            eventSink: { event in await sink.record(event) }
        )
        try await establishConfiguredConnection(client, transport: transport)
        let command = try ClientCommand.resumeCheckpoint(
            meetingID: "meeting-overflow",
            ledgerGeneration: 1,
            lastAudioAck: .v1(sessionID: sessionID, sequence: 10),
            latestSilence: nil,
            lastContextFinal: nil,
            lastSuggestion: nil
        )
        _ = try await client.resumeCheckpoint(
            command,
            sessionID: sessionID,
            retainedFrames: [frame(
                sequence: 11,
                timestamp: 11 * AudioFrame.durationNanos
            )]
        )

        await client.handleIncoming(.text(checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )))

        let checkpoint = await client.checkpoint
        let restoredEvents = await sink.events.filter {
            if case .checkpointRestored = $0 { return true }
            return false
        }
        XCTAssertNil(checkpoint)
        XCTAssertTrue(restoredEvents.isEmpty)
    }

    func testReconnectWaitsForOldReplaySoBinaryCannotCrossConnectionEpoch() async throws {
        let sessionID = UUID()
        let transport = BlockedReplayReconnectTransport()
        let client = WebSocketIPCClient(transport: transport)
        try await establishConfiguredConnection(client, transport: transport)
        let command = try ClientCommand.resumeCheckpoint(
            meetingID: "meeting-overflow",
            ledgerGeneration: 1,
            lastAudioAck: .v1(sessionID: sessionID, sequence: 10),
            latestSilence: nil,
            lastContextFinal: nil,
            lastSuggestion: nil
        )
        _ = try await client.resumeCheckpoint(
            command,
            sessionID: sessionID,
            retainedFrames: [
                frame(
                    sequence: 11,
                    timestamp: 11 * AudioFrame.durationNanos
                ),
                frame(
                    sequence: 12,
                    timestamp: 12 * AudioFrame.durationNanos
                ),
            ]
        )
        let restored = checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )
        let incoming = Task {
            await client.handleIncoming(.text(restored))
        }
        try await transport.waitUntilReplayBlocked()

        let reconnect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 2, count: 32)
            )
        }
        try await Task.sleep(for: .milliseconds(5))
        let connectCountWhileReplayBlocked = await transport.connectCountValue()
        XCTAssertEqual(connectCountWhileReplayBlocked, 0)
        await transport.releaseReplay()
        await incoming.value
        try await reconnect.value

        let binaryGenerations = await transport.recordedBinaryGenerations()
        XCTAssertEqual(binaryGenerations, [1])
        await client.close()
    }

    func testOverflowResetAckReplayCannotCrossConnectionEpoch() async throws {
        let sessionID = UUID()
        let transport = BlockedReplayReconnectTransport()
        let client = WebSocketIPCClient(transport: transport)
        try await establishConfiguredConnection(client, transport: transport)
        let command = try ClientCommand.resumeCheckpoint(
            meetingID: "meeting-overflow",
            ledgerGeneration: 1,
            lastAudioAck: .v1(sessionID: sessionID, sequence: 10),
            latestSilence: .v1(sessionID: sessionID, sequence: 60),
            lastContextFinal: nil,
            lastSuggestion: nil
        )
        _ = try await client.resumeCheckpoint(
            command,
            sessionID: sessionID,
            retainedFrames: (50...100).map {
                frame(
                    sequence: UInt64($0),
                    timestamp: UInt64($0) * AudioFrame.durationNanos
                )
            }
        )
        await client.handleIncoming(.text(checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )))
        let sentMessages = await transport.sentMessages()
        let resetText = try XCTUnwrap(sentMessages.compactMap { message -> String? in
            guard case let .text(value) = message,
                  value.contains("reset_audio_stream") else { return nil }
            return value
        }.last)
        let resetObject = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(resetText.utf8)) as? [String: Any]
        )
        let resetID = try XCTUnwrap(resetObject["reset_id"] as? String)
        let resetAckMessage = resetAck(
            resetID: resetID,
            sessionID: sessionID,
            resumeFromSequence: 60
        )
        let resetAckHandling = Task {
            await client.handleIncoming(.text(resetAckMessage))
        }
        try await transport.waitUntilReplayBlocked()

        let reconnect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 2, count: 32)
            )
        }
        try await Task.sleep(for: .milliseconds(5))
        let connectCountWhileReplayBlocked = await transport.connectCountValue()
        XCTAssertEqual(connectCountWhileReplayBlocked, 0)
        await transport.releaseReplay()
        await resetAckHandling.value
        try await reconnect.value

        let binaryGenerations = await transport.recordedBinaryGenerations()
        XCTAssertEqual(binaryGenerations, [1])
        await client.close()
    }

    func testOverflowWaitCompletesOnlyAfterResetAckReplayFlushes() async throws {
        let sessionID = UUID()
        let transport = BlockedReplayReconnectTransport()
        let client = WebSocketIPCClient(transport: transport)
        try await establishConfiguredConnection(client, transport: transport)
        let command = try ClientCommand.resumeCheckpoint(
            meetingID: "meeting-overflow",
            ledgerGeneration: 1,
            lastAudioAck: .v1(sessionID: sessionID, sequence: 10),
            latestSilence: .v1(sessionID: sessionID, sequence: 60),
            lastContextFinal: nil,
            lastSuggestion: nil
        )
        let token = try await client.resumeCheckpoint(
            command,
            sessionID: sessionID,
            retainedFrames: (50...100).map {
                frame(
                    sequence: UInt64($0),
                    timestamp: UInt64($0) * AudioFrame.durationNanos
                )
            }
        )
        await client.handleIncoming(.text(checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )))
        let messages = await transport.sentMessages()
        let resetText = try XCTUnwrap(messages.compactMap { message -> String? in
            guard case let .text(value) = message,
                  value.contains("reset_audio_stream") else { return nil }
            return value
        }.last)
        let resetObject = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(resetText.utf8)) as? [String: Any]
        )
        let resetID = try XCTUnwrap(resetObject["reset_id"] as? String)
        let resetAckMessage = resetAck(
            resetID: resetID,
            sessionID: sessionID,
            resumeFromSequence: 60
        )
        let ack = Task {
            await client.handleIncoming(.text(resetAckMessage))
        }
        try await transport.waitUntilReplayBlocked()
        let completion = CompletionRecorder()
        let wait = Task {
            try await client.waitForCheckpointRestore(
                token,
                timeout: .seconds(1),
                pollInterval: .milliseconds(1)
            )
            await completion.record()
        }

        try await Task.sleep(for: .milliseconds(5))
        let completedWhileReplayBlocked = await completion.completed
        let checkpointWhileReplayBlocked = await client.checkpoint
        XCTAssertFalse(completedWhileReplayBlocked)
        XCTAssertNil(checkpointWhileReplayBlocked)

        await transport.releaseReplay()
        await ack.value
        try await wait.value
        let checkpoint = await client.checkpoint
        XCTAssertEqual(checkpoint?.ledgerGeneration, 2)
        await client.close()
    }

    func testReconnectFailsClosedWhenCheckpointReplayDoesNotDrain() async throws {
        let sessionID = UUID()
        let transport = BlockedReplayReconnectTransport()
        let client = WebSocketIPCClient(
            transport: transport,
            connectionDrainTimeout: .milliseconds(5)
        )
        try await establishConfiguredConnection(client, transport: transport)
        let command = try ClientCommand.resumeCheckpoint(
            meetingID: "meeting-overflow",
            ledgerGeneration: 1,
            lastAudioAck: .v1(sessionID: sessionID, sequence: 10),
            latestSilence: nil,
            lastContextFinal: nil,
            lastSuggestion: nil
        )
        _ = try await client.resumeCheckpoint(
            command,
            sessionID: sessionID,
            retainedFrames: [
                frame(sequence: 11, timestamp: 11 * AudioFrame.durationNanos),
                frame(sequence: 12, timestamp: 12 * AudioFrame.durationNanos),
            ]
        )
        let restoredMessage = checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )
        let incoming = Task {
            await client.handleIncoming(.text(restoredMessage))
        }
        try await transport.waitUntilReplayBlocked()

        let clock = ContinuousClock()
        let start = clock.now
        do {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 2, count: 32)
            )
            XCTFail("a stuck checkpoint replay must fail closed")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("connection_drain_timeout")
            )
        }
        XCTAssertLessThan(start.duration(to: clock.now), .milliseconds(100))
        let connectCount = await transport.connectCountValue()
        XCTAssertEqual(connectCount, 0)

        await transport.releaseReplay()
        await incoming.value
        await client.close()
    }

    func testAudioAckReplayStopsAtCapturedConnectionGeneration() async throws {
        let sessionID = UUID()
        let transport = BlockedReplayReconnectTransport(
            binarySendCountBeforeBlocking: 1
        )
        let client = WebSocketIPCClient(transport: transport)
        try await establishConfiguredConnection(client, transport: transport)
        await client.activateSession(sessionID)
        try await client.sendAudioFrame(frame(sequence: 1, timestamp: 0))
        try await client.sendAudioFrame(frame(
            sequence: 2,
            timestamp: 3 * AudioFrame.durationNanos * 100
        ))
        try await client.sendAudioFrame(frame(
            sequence: 3,
            timestamp: 3 * AudioFrame.durationNanos * 100 + AudioFrame.durationNanos
        ))
        let ackMessage = audioAck(sessionID: sessionID, acknowledged: 1)
        let ack = Task {
            await client.handleIncoming(.text(ackMessage))
        }
        try await transport.waitUntilReplayBlocked()

        let reconnect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 2, count: 32)
            )
        }
        try await Task.sleep(for: .milliseconds(5))
        let connectCountWhileBinaryBlocked = await transport.connectCountValue()
        XCTAssertEqual(connectCountWhileBinaryBlocked, 0)
        await transport.releaseReplay()
        await ack.value
        try await reconnect.value

        let binaryGenerations = await transport.recordedBinaryGenerations()
        XCTAssertEqual(binaryGenerations, [1, 1])
        await client.close()
    }

    func testReconnectFailsClosedWhenAudioSendDoesNotDrain() async throws {
        let sessionID = UUID()
        let transport = BlockedReplayReconnectTransport()
        let client = WebSocketIPCClient(
            transport: transport,
            connectionDrainTimeout: .milliseconds(5)
        )
        try await establishConfiguredConnection(client, transport: transport)
        await client.activateSession(sessionID)
        let audioFrame = frame(sequence: 1, timestamp: 0)
        let send = Task {
            try await client.sendAudioFrame(audioFrame)
        }
        try await transport.waitUntilReplayBlocked()

        do {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 2, count: 32)
            )
            XCTFail("a stuck audio send must fail closed")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("connection_drain_timeout")
            )
        }
        let connectCount = await transport.connectCountValue()
        XCTAssertEqual(connectCount, 0)

        do {
            try await client.send(.heartbeat(
                heartbeatID: "after-drain-timeout",
                clientMonotonicNanos: 2
            ))
            XCTFail("a timed-out connection generation must stay closed to sends")
        } catch is CancellationError {}
        let messagesAfterTimeout = await transport.sentMessages()
        XCTAssertEqual(messagesAfterTimeout.count, 1)

        await transport.releaseReplay()
        _ = try? await send.value
        try await client.connect(
            endpoint: URL(string: "ws://127.0.0.1:1")!,
            sessionToken: Data(repeating: 3, count: 32)
        )
        let reconnectCount = await transport.connectCountValue()
        let cleanupCloseCount = await transport.closeCountValue()
        XCTAssertEqual(reconnectCount, 1)
        XCTAssertEqual(cleanupCloseCount, 1)
        await client.close()
    }

    func testReconnectFailsClosedWhenControlSendDoesNotDrain() async throws {
        let transport = BlockedReplayReconnectTransport(
            textSendCountBeforeBlocking: 0
        )
        let client = WebSocketIPCClient(
            transport: transport,
            connectionDrainTimeout: .milliseconds(5)
        )
        try await establishConfiguredConnection(client, transport: transport)
        let heartbeat = ClientCommand.heartbeat(
            heartbeatID: "blocked-heartbeat",
            clientMonotonicNanos: 1
        )
        let send = Task {
            try await client.send(heartbeat)
        }
        try await transport.waitUntilReplayBlocked()

        do {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 2, count: 32)
            )
            XCTFail("a stuck control send must fail closed")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("connection_drain_timeout")
            )
        }
        let connectCount = await transport.connectCountValue()
        XCTAssertEqual(connectCount, 0)

        await transport.releaseReplay()
        _ = try? await send.value
        await client.close()
    }

    func testResetErrorFromOldGenerationDoesNotRejectReconnect() async throws {
        let sessionID = UUID()
        let transport = FirstCloseBlockingEpochTransport()
        let client = WebSocketIPCClient(transport: transport)
        addTeardownBlock {
            await transport.releaseFirstClose()
            await client.close()
        }
        let firstConnect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 1, count: 32)
            )
        }
        try await transport.waitForSentCount(1)
        await transport.deliver(.text(ready()), generation: 1)
        try await firstConnect.value
        let configuration = try runtimeConfigurationCommand()
        let configure = Task { try await client.configure(configuration) }
        try await transport.waitForSentCount(2)
        await transport.deliver(
            .text(#"{"protocol_version":1,"type":"config_applied","config_revision":1}"#),
            generation: 1
        )
        try await configure.value
        await transport.clearSent()
        await client.activateSession(sessionID)
        let reconnectPollMilestone = EventBarrier()
        await client.installConnectPollCompletedHookForTesting {
            await reconnectPollMilestone.signal()
        }
        try await client.requestAudioReset(
            reason: .captureOverrun,
            droppedAfterSequence: 9,
            resumeFromSequence: 10
        )

        let staleError = #"{"protocol_version":1,"type":"error","code":"stale_reset_error","message":"Old reset failed.","retryable":false}"#
        let oldHandler = Task {
            await client.handleIncoming(.text(staleError))
        }
        try await transport.waitForFirstCloseStarted()
        let reconnect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 2, count: 32)
            )
        }
        for _ in 0..<1_000 {
            if await client.state == .connecting { break }
            try await Task.sleep(for: .milliseconds(1))
        }
        let connectingState = await client.state
        XCTAssertEqual(connectingState, .connecting)

        await transport.releaseFirstClose()
        await oldHandler.value
        try await transport.waitForConnectCount(2)
        for _ in 0..<1_000 {
            if await reconnectPollMilestone.hasSignaled { break }
            if await transport.closeCountValue() >= 3 { break }
            try await Task.sleep(for: .milliseconds(1))
        }
        let staleErrorClosedReconnect = await transport.closeCountValue() >= 3
        if staleErrorClosedReconnect {
            _ = try? await reconnect.value
            XCTFail("an old-generation reset error rejected the new connection")
            return
        }
        let reconnectCompletedCleanPoll = await reconnectPollMilestone.hasSignaled
        guard reconnectCompletedCleanPoll else {
            XCTFail("reconnect did not complete a rejection-free poll")
            return
        }

        await transport.deliver(.text(ready()), generation: 2)
        try await reconnect.value
        let reconnectedState = await client.state
        XCTAssertEqual(reconnectedState, .authenticated)
        await client.close()
    }

    func testReconnectDrainTimeoutStillCancelsInterruptedAudioReset() async throws {
        let sessionID = UUID()
        let transport = BlockedReplayReconnectTransport(
            textSendCountBeforeBlocking: 1
        )
        let client = WebSocketIPCClient(
            transport: transport,
            connectionDrainTimeout: .milliseconds(5)
        )
        try await establishConfiguredConnection(client, transport: transport)
        await client.activateSession(sessionID)
        try await client.requestAudioReset(
            reason: .captureOverrun,
            droppedAfterSequence: 9,
            resumeFromSequence: 10
        )
        try await client.sendAudioFrame(frame(
            sequence: 10,
            timestamp: 10 * AudioFrame.durationNanos
        ))
        let blocked = Task {
            try await client.send(.heartbeat(
                heartbeatID: "blocked-after-reset",
                clientMonotonicNanos: 1
            ))
        }
        try await transport.waitUntilReplayBlocked()

        do {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 2, count: 32)
            )
            XCTFail("a reconnect must fail while the prior send is blocked")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("connection_drain_timeout")
            )
        }
        let depth = await client.currentResourceQueueDepth()
        XCTAssertEqual(depth, 0, "drain timeout must not orphan the reset quarantine")

        await transport.releaseReplay()
        do {
            try await blocked.value
            XCTFail("the superseded transport send must not become current")
        } catch is CancellationError {}
        await client.close()
    }

    func testConnectDrainRejectsNewControlSendBeforeTransportSwitch() async throws {
        let transport = BlockedReplayReconnectTransport(
            textSendCountBeforeBlocking: 0
        )
        let client = WebSocketIPCClient(transport: transport)
        try await establishConfiguredConnection(client, transport: transport)
        let blocked = Task {
            try await client.send(.heartbeat(
                heartbeatID: "old-heartbeat",
                clientMonotonicNanos: 1
            ))
        }
        try await transport.waitUntilReplayBlocked()

        let reconnect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 2, count: 32)
            )
        }
        try await Task.sleep(for: .milliseconds(5))
        do {
            try await client.send(.heartbeat(
                heartbeatID: "new-heartbeat",
                clientMonotonicNanos: 2
            ))
            XCTFail("a connecting generation must not send through the old transport")
        } catch is CancellationError {}
        let messagesBeforeDrain = await transport.sentMessages()
        XCTAssertEqual(messagesBeforeDrain.count, 1)

        await transport.releaseReplay()
        _ = try? await blocked.value
        try await reconnect.value
        await client.close()
    }

    func testConnectAwaitingTransportRejectsExternalSend() async throws {
        let transport = BlockedConnectWebSocketTransport()
        let client = WebSocketIPCClient(transport: transport)
        let connect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 1, count: 32)
            )
        }
        await transport.waitUntilConnectEntered()

        do {
            try await client.send(.heartbeat(
                heartbeatID: "during-connect",
                clientMonotonicNanos: 1
            ))
            XCTFail("an unbound transport generation must reject external sends")
        } catch is CancellationError {}
        let sentBeforeConnectCompleted = await transport.sentCount()
        XCTAssertEqual(sentBeforeConnectCompleted, 0)

        await transport.releaseConnect()
        try await connect.value
        await client.close()
    }

    func testHelloFailureClosesTransportBeforeDirectReconnect() async throws {
        let transport = HelloFailureThenSuccessTransport()
        let client = WebSocketIPCClient(transport: transport)
        do {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 1, count: 32)
            )
            XCTFail("the first hello must fail")
        } catch {
            XCTAssertEqual(error as? WebSocketTransportError, .closed)
        }
        let closeCountAfterFailure = await transport.closeCountValue()
        XCTAssertEqual(closeCountAfterFailure, 1)

        try await client.connect(
            endpoint: URL(string: "ws://127.0.0.1:1")!,
            sessionToken: Data(repeating: 2, count: 32)
        )
        let connectCount = await transport.connectCountValue()
        XCTAssertEqual(connectCount, 2)
        await client.close()
    }

    func testOverflowRestoreIgnoresNonExactResetAck() async throws {
        let sessionID = UUID()
        let transport = RecordingWebSocketTransport()
        let sink = EventRecorder()
        let client = WebSocketIPCClient(
            transport: transport,
            eventSink: { event in await sink.record(event) }
        )
        try await establishConfiguredConnection(client, transport: transport)
        let command = try ClientCommand.resumeCheckpoint(
            meetingID: "meeting-overflow",
            ledgerGeneration: 1,
            lastAudioAck: .v1(sessionID: sessionID, sequence: 10),
            latestSilence: .v1(sessionID: sessionID, sequence: 60),
            lastContextFinal: nil,
            lastSuggestion: nil
        )
        let token = try await client.resumeCheckpoint(
            command,
            sessionID: sessionID,
            retainedFrames: (50...100).map {
                frame(
                    sequence: UInt64($0),
                    timestamp: UInt64($0) * AudioFrame.durationNanos
                )
            }
        )
        await client.handleIncoming(.text(checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )))
        let messages = await transport.sent
        let resetText = try XCTUnwrap(messages.compactMap { message -> String? in
            guard case let .text(value) = message,
                  value.contains("reset_audio_stream") else { return nil }
            return value
        }.last)
        let resetObject = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(resetText.utf8)) as? [String: Any]
        )
        let resetID = try XCTUnwrap(resetObject["reset_id"] as? String)
        let pendingDepth = await client.currentResourceQueueDepth()
        let completion = CompletionRecorder()
        let wait = Task {
            try await client.waitForCheckpointRestore(
                token,
                timeout: .seconds(1),
                pollInterval: .milliseconds(1)
            )
            await completion.record()
        }

        await client.handleIncoming(.text(resetAck(
            resetID: "stale",
            sessionID: sessionID,
            resumeFromSequence: 60
        )))
        await assertOverflowResetRemainsPending(
            client: client,
            transport: transport,
            completion: completion,
            expectedDepth: pendingDepth
        )
        await client.handleIncoming(.text(resetAck(
            resetID: resetID,
            sessionID: UUID(),
            resumeFromSequence: 60
        )))
        await assertOverflowResetRemainsPending(
            client: client,
            transport: transport,
            completion: completion,
            expectedDepth: pendingDepth
        )
        await client.handleIncoming(.text(resetAck(
            resetID: resetID,
            sessionID: sessionID,
            resumeFromSequence: 61
        )))
        await assertOverflowResetRemainsPending(
            client: client,
            transport: transport,
            completion: completion,
            expectedDepth: pendingDepth
        )

        await client.handleIncoming(.text(resetAck(
            resetID: resetID,
            sessionID: sessionID,
            resumeFromSequence: 60
        )))
        try await wait.value
        let checkpoint = await client.checkpoint
        let replayCount = await transport.sent.filter(\.isBinary).count
        let resetEventsAfterExactAck = await sink.events.filter {
            if case .audioResetAck = $0 { return true }
            return false
        }
        XCTAssertEqual(checkpoint?.ledgerGeneration, 2)
        XCTAssertGreaterThan(replayCount, 0)
        XCTAssertTrue(resetEventsAfterExactAck.isEmpty)
        await client.close()
    }

    func testExternalSendsWaitForConfigurationAndActiveSessionRestore() async throws {
        let sessionID = UUID()
        let transport = EpochControlledWebSocketTransport()
        let client = WebSocketIPCClient(transport: transport)
        await client.activateSession(sessionID)
        let connect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 1, count: 32)
            )
        }
        try await transport.waitForReceiver(generation: 1)
        await transport.deliver(.text(ready()), generation: 1)
        try await connect.value

        let configuration = try runtimeConfigurationCommand()
        let configureBaseline = await transport.sentCountValue()
        let configure = Task {
            try await client.configure(configuration)
        }
        do {
            try await client.sendAudioFrame(frame(sequence: 1, timestamp: 0))
            XCTFail("authenticated but unconfigured transport must reject capture")
        } catch is CancellationError {}
        try await assertConfigureRuntimeSent(
            after: configureBaseline,
            transport: transport
        )
        await transport.deliver(
            .text(#"{"protocol_version":1,"type":"config_applied","config_revision":1}"#),
            generation: 1
        )
        try await configure.value
        do {
            try await client.sendAudioFrame(frame(sequence: 1, timestamp: 0))
            XCTFail("active recovery must stay closed until checkpoint restore")
        } catch is CancellationError {}

        let token = try await client.resumeRecoveredMeeting(
            meetingID: "meeting-overflow"
        )
        await transport.deliver(.text(checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )), generation: 1)
        try await client.waitForCheckpointRestore(
            token,
            timeout: .seconds(1),
            pollInterval: .milliseconds(1)
        )
        try await client.sendAudioFrame(frame(sequence: 1, timestamp: 0))
        await client.close()
    }

    func testActiveSessionOverflowRestoreSendsResetThroughClosedExternalGate() async throws {
        let sessionID = UUID()
        let transport = EpochControlledWebSocketTransport()
        let client = WebSocketIPCClient(transport: transport)
        await client.activateSession(sessionID)

        let connect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 1, count: 32)
            )
        }
        try await transport.waitForReceiver(generation: 1)
        await transport.deliver(.text(ready()), generation: 1)
        try await connect.value
        let configuration = try runtimeConfigurationCommand()
        let configureBaseline = await transport.sentCountValue()
        let configure = Task { try await client.configure(configuration) }
        try await assertConfigureRuntimeSent(
            after: configureBaseline,
            transport: transport
        )
        await transport.deliver(
            .text(#"{"protocol_version":1,"type":"config_applied","config_revision":1}"#),
            generation: 1
        )
        try await configure.value

        let command = try ClientCommand.resumeCheckpoint(
            meetingID: "meeting-overflow",
            ledgerGeneration: 1,
            lastAudioAck: .v1(sessionID: sessionID, sequence: 10),
            latestSilence: .v1(sessionID: sessionID, sequence: 60),
            lastContextFinal: nil,
            lastSuggestion: nil
        )
        let token = try await client.resumeCheckpoint(
            command,
            sessionID: sessionID,
            retainedFrames: (50...100).map {
                frame(
                    sequence: UInt64($0),
                    timestamp: UInt64($0) * AudioFrame.durationNanos
                )
            }
        )
        await client.handleIncoming(.text(checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )))

        let messages = await transport.sentMessages()
        let resetText = try XCTUnwrap(messages.compactMap { message -> String? in
            guard case let .text(value) = message,
                  value.contains("reset_audio_stream") else { return nil }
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
        try await client.waitForCheckpointRestore(
            token,
            timeout: .seconds(1),
            pollInterval: .milliseconds(1)
        )

        let completedMessages = await transport.sentMessages()
        let firstReplay = try XCTUnwrap(completedMessages.compactMap { message -> Data? in
            guard case let .binary(data) = message else { return nil }
            return data
        }.first)
        let header = try BinaryAudioCodec.decodeFrame(firstReplay).0
        XCTAssertEqual(header.sequence, 60)
        XCTAssertTrue(header.flags & AudioFrameFlag.replay.rawValue != 0)
        XCTAssertTrue(header.flags & AudioFrameFlag.discontinuity.rawValue != 0)
        let restored = await client.checkpoint
        XCTAssertEqual(restored?.ledgerGeneration, 2)
        await client.close()
    }

    func testCancellingOverflowRestoreDuringResetPreparationClearsQuarantine() async throws {
        let sessionID = UUID()
        let transport = RecordingWebSocketTransport()
        let resetPreparationGate = SuspensionGate()
        let client = WebSocketIPCClient(transport: transport)
        await client.installCheckpointResetPreparationHookForTesting {
            await resetPreparationGate.wait()
        }
        try await establishConfiguredConnection(client, transport: transport)
        addTeardownBlock { await resetPreparationGate.release() }
        let command = try ClientCommand.resumeCheckpoint(
            meetingID: "meeting-overflow",
            ledgerGeneration: 1,
            lastAudioAck: .v1(sessionID: sessionID, sequence: 10),
            latestSilence: .v1(sessionID: sessionID, sequence: 60),
            lastContextFinal: nil,
            lastSuggestion: nil
        )
        let token = try await client.resumeCheckpoint(
            command,
            sessionID: sessionID,
            retainedFrames: (50...100).map {
                frame(
                    sequence: UInt64($0),
                    timestamp: UInt64($0) * AudioFrame.durationNanos
                )
            }
        )
        let restoredMessage = checkpointRestored(
            sessionID: sessionID,
            ledgerGeneration: 2
        )
        let incoming = Task {
            await client.handleIncoming(.text(restoredMessage))
        }
        try await resetPreparationGate.waitUntilEntered()

        await client.cancelCheckpointRestore(token)
        await resetPreparationGate.release()
        await incoming.value

        let depth = await client.currentResourceQueueDepth()
        XCTAssertEqual(depth, 0, "cancelled reset preparation must clear quarantine")
    }

    func testResourceDiagnosticsRemainAvailableAfterAuthenticationBeforeConfiguration() async throws {
        let transport = EpochControlledWebSocketTransport()
        let client = WebSocketIPCClient(transport: transport)
        let connect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 1, count: 32)
            )
        }
        try await transport.waitForReceiver(generation: 1)
        await transport.deliver(.text(ready()), generation: 1)
        try await connect.value

        try await client.send(.resourceSnapshot(snapshotID: "before-config"))
        try await client.send(.resourceCloseBarrier(barrierID: "before-config-close"))
        await client.close()
    }

    func testResourceDiagnosticsCannotOvertakeHelloAuthentication() async throws {
        let transport = EpochControlledWebSocketTransport()
        let client = WebSocketIPCClient(transport: transport)
        let connect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 1, count: 32)
            )
        }
        try await transport.waitForReceiver(generation: 1)

        do {
            try await client.send(.resourceCloseBarrier(barrierID: "before-hello-ack"))
            XCTFail("diagnostics require an authenticated connection")
        } catch is CancellationError {}

        await transport.deliver(.text(ready()), generation: 1)
        try await connect.value
        await client.close()
    }

    func testConfigurationCannotOvertakeHelloAuthentication() async throws {
        let transport = EpochControlledWebSocketTransport()
        let client = WebSocketIPCClient(transport: transport)
        let connect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 1, count: 32)
            )
        }
        try await transport.waitForReceiver(generation: 1)

        let configuration = try runtimeConfigurationCommand()
        let configure = Task {
            try await client.configure(configuration)
        }
        try await Task.sleep(for: .milliseconds(5))
        let sentBeforeAuthentication = await transport.sentCountValue()
        XCTAssertEqual(sentBeforeAuthentication, 1)

        await client.close()
        do {
            try await configure.value
            XCTFail("configuration must fail before authentication")
        } catch is CancellationError {}
        do {
            try await connect.value
            XCTFail("closing the handshake must cancel connect")
        } catch is CancellationError {}
    }

    func testCancellingConnectInterruptsHandshakePolling() async throws {
        let transport = EpochControlledWebSocketTransport()
        let client = WebSocketIPCClient(transport: transport)
        let connect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 1, count: 32)
            )
        }
        try await transport.waitForReceiver(generation: 1)

        connect.cancel()

        do {
            try await connect.value
            XCTFail("cancelled connect must not continue polling to timeout")
        } catch is CancellationError {}
        let stateAfterCancelledConnect = await client.state
        XCTAssertEqual(stateAfterCancelledConnect, .disconnected)
    }

    func testCancellingConfigureInterruptsConfigurationPolling() async throws {
        let transport = RecordingWebSocketTransport()
        let client = WebSocketIPCClient(transport: transport)
        try await establishAuthenticatedConnection(client, transport: transport)
        let baseline = await transport.sent.count
        let configuration = try runtimeConfigurationCommand()
        let configure = Task {
            try await client.configure(configuration)
        }
        try await transport.waitForSentCount(baseline + 1)

        configure.cancel()

        do {
            try await configure.value
            XCTFail("cancelled configure must not continue polling to timeout")
        } catch is CancellationError {}
        let stateAfterCancelledConfigure = await client.state
        XCTAssertEqual(stateAfterCancelledConfigure, .disconnected)
    }

    func testConnectCompletesWhenConfigurationFinishesBeforeHandshakePollResumes() async throws {
        let transport = EpochControlledWebSocketTransport()
        let readyBarrier = EventBarrier()
        let connectTerminalGate = SuspensionGate()
        let completion = CompletionRecorder()
        let client = WebSocketIPCClient(
            transport: transport,
            eventSink: { event in
                if case .ready = event { await readyBarrier.signal() }
            },
            sessionStartTimeout: .seconds(1),
            sessionStartPollInterval: .milliseconds(1),
            sessionStartRetryInterval: .milliseconds(1)
        )
        await client.installConnectTerminalSuccessHookForTesting {
            await connectTerminalGate.wait()
        }
        addTeardownBlock {
            await connectTerminalGate.release()
            await client.close()
        }
        let connect = Task(priority: .background) {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 1, count: 32)
            )
            await completion.record()
        }
        try await transport.waitForReceiver(generation: 1)
        await transport.deliver(.text(ready()), generation: 1)
        try await readyBarrier.waitUntilSignaled()
        try await connectTerminalGate.waitUntilEntered()
        let authenticatedState = await client.state
        let completedBeforeConfiguration = await completion.completed
        XCTAssertEqual(authenticatedState, .authenticated)
        XCTAssertFalse(
            completedBeforeConfiguration,
            "the race setup requires connect to still be polling"
        )

        let configuration = try runtimeConfigurationCommand()
        let sessionID = UUID()
        let configureBaseline = await transport.sentCountValue()
        let configureAndStart = Task(priority: .high) {
            try await client.configure(configuration)
            try await client.startSession(
                sessionID: sessionID,
                meetingTitle: "Race",
                language: "auto"
            )
        }
        try await assertConfigureRuntimeSent(
            after: configureBaseline,
            transport: transport
        )
        let completedBeforeConfigApplied = await completion.completed
        XCTAssertFalse(completedBeforeConfigApplied)
        await transport.deliver(
            .text(#"{"protocol_version":1,"type":"config_applied","config_revision":1}"#),
            generation: 1
        )
        let heartbeatMessage = try await transport.waitForSentMessage(
            after: configureBaseline + 2
        )
        let heartbeatObject = try XCTUnwrap(textObjects([heartbeatMessage]).first)
        XCTAssertEqual(heartbeatObject["type"] as? String, "heartbeat")
        let heartbeatID = try XCTUnwrap(heartbeatObject["heartbeat_id"] as? String)
        let completedWithPendingStart = await completion.completed
        XCTAssertFalse(
            completedWithPendingStart,
            "the race setup requires connect to finish after start owns its barrier"
        )
        await connectTerminalGate.release()
        try await connect.value
        await transport.deliver(
            .text(heartbeatAck(heartbeatID)),
            generation: 1
        )
        try await configureAndStart.value
        let completedAfterConfiguration = await completion.completed
        XCTAssertTrue(
            completedAfterConfiguration,
            "configured is also a successful handshake terminal state"
        )
        await client.close()
    }

    func testRecoveredMeetingRestoreRequiresCompletedConfiguration() async throws {
        let transport = EpochControlledWebSocketTransport()
        let client = WebSocketIPCClient(transport: transport)
        let connect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 1, count: 32)
            )
        }
        try await transport.waitForReceiver(generation: 1)
        await transport.deliver(.text(ready()), generation: 1)
        try await connect.value

        do {
            _ = try await client.resumeRecoveredMeeting(meetingID: "before-config")
            XCTFail("restore must not begin before configuration completes")
        } catch {
            XCTAssertEqual(
                error as? WebSocketIPCClientError,
                .serverRejected("checkpoint_restore_configuration_required")
            )
        }
        await client.close()
    }

    private func assertConfigureRuntimeSent(
        after sentCount: Int,
        transport: EpochControlledWebSocketTransport
    ) async throws {
        let message = try await transport.waitForSentMessage(after: sentCount)
        let object = try XCTUnwrap(textObjects([message]).first)
        XCTAssertEqual(object["type"] as? String, "configure_runtime")
    }

    private func assertResetRemainsPending(
        client: WebSocketIPCClient,
        transport: EpochControlledWebSocketTransport,
        expectedDepth: Int,
        expectedBinaryCount: Int
    ) async {
        let depth = await client.currentResourceQueueDepth()
        let binaryCount = await transport.sentMessages().filter(\.isBinary).count
        XCTAssertEqual(depth, expectedDepth, "a mismatched ACK must not consume the reset")
        XCTAssertEqual(binaryCount, expectedBinaryCount, "a mismatched ACK must not replay audio")
    }

    private func assertOverflowResetRemainsPending(
        client: WebSocketIPCClient,
        transport: RecordingWebSocketTransport,
        completion: CompletionRecorder,
        expectedDepth: Int
    ) async {
        let depth = await client.currentResourceQueueDepth()
        let checkpoint = await client.checkpoint
        let completed = await completion.completed
        let binaryCount = await transport.sent.filter(\.isBinary).count
        XCTAssertEqual(depth, expectedDepth, "a mismatched ACK must not consume the reset")
        XCTAssertNil(checkpoint, "a mismatched ACK must not publish the checkpoint")
        XCTAssertFalse(completed, "a mismatched ACK must not complete checkpoint restore")
        XCTAssertEqual(binaryCount, 0, "a mismatched ACK must not replay audio")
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

    private func waitForBinaryPermitWaiterCount(
        _ expected: Int,
        client: WebSocketIPCClient
    ) async throws {
        for _ in 0..<1_000 {
            if await client.binarySendPermitWaiterCountForTesting() == expected {
                return
            }
            try await Task.sleep(for: .milliseconds(1))
        }
        throw WebSocketTransportError.closed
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

    private func establishConfiguredConnection(
        _ client: WebSocketIPCClient,
        transport: RecordingWebSocketTransport
    ) async throws {
        try await establishAuthenticatedConnection(client, transport: transport)
        let configuration = try runtimeConfigurationCommand()
        let configureBaseline = await transport.sent.count
        let configure = Task { try await client.configure(configuration) }
        try await transport.waitForSentCount(configureBaseline + 1)
        let sentAfterConfigure = await transport.sent
        let configurationMessage = try XCTUnwrap(
            sentAfterConfigure.dropFirst(configureBaseline).first
        )
        let configurationObject = try XCTUnwrap(
            textObjects([configurationMessage]).first
        )
        XCTAssertEqual(configurationObject["type"] as? String, "configure_runtime")
        await transport.deliver(.text(
            #"{"protocol_version":1,"type":"config_applied","config_revision":1}"#
        ))
        try await configure.value
        await transport.clearSent()
    }

    private func establishConfiguredConnection(
        _ client: WebSocketIPCClient,
        transport: BlockingCloseWebSocketTransport
    ) async throws {
        let connect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 1, count: 32)
            )
        }
        try await transport.waitForSentCount(1)
        await transport.deliver(.text(ready()))
        try await connect.value
        let configuration = try runtimeConfigurationCommand()
        let configureBaseline = await transport.sent.count
        let configure = Task { try await client.configure(configuration) }
        try await transport.waitForSentCount(configureBaseline + 1)
        let sentAfterConfigure = await transport.sent
        let configurationMessage = try XCTUnwrap(
            sentAfterConfigure.dropFirst(configureBaseline).first
        )
        let configurationObject = try XCTUnwrap(
            textObjects([configurationMessage]).first
        )
        XCTAssertEqual(configurationObject["type"] as? String, "configure_runtime")
        await transport.deliver(.text(
            #"{"protocol_version":1,"type":"config_applied","config_revision":1}"#
        ))
        try await configure.value
        await transport.clearSent()
    }

    private func establishAuthenticatedConnection(
        _ client: WebSocketIPCClient,
        transport: RecordingWebSocketTransport
    ) async throws {
        addTeardownBlock {
            await client.close()
            let pendingReceiverCount = await transport.pendingReceiverCount()
            XCTAssertEqual(pendingReceiverCount, 0)
        }
        let connect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 1, count: 32)
            )
        }
        try await transport.waitForSentCount(1)
        await transport.deliver(.text(ready()))
        try await connect.value
    }

    private func establishConfiguredConnection(
        _ client: WebSocketIPCClient,
        transport: EpochControlledWebSocketTransport,
        generation: Int = 1
    ) async throws {
        let connect = Task {
            try await client.connect(
                endpoint: URL(string: "ws://127.0.0.1:1")!,
                sessionToken: Data(repeating: 1, count: 32)
            )
        }
        try await transport.waitForReceiver(generation: generation)
        await transport.deliver(.text(ready()), generation: generation)
        try await connect.value
        let configuration = try runtimeConfigurationCommand()
        let configureBaseline = await transport.sentCountValue()
        let configure = Task { try await client.configure(configuration) }
        try await assertConfigureRuntimeSent(
            after: configureBaseline,
            transport: transport
        )
        await transport.deliver(
            .text(#"{"protocol_version":1,"type":"config_applied","config_revision":1}"#),
            generation: generation
        )
        try await configure.value
    }

    private func establishConfiguredConnection(
        _ client: WebSocketIPCClient,
        transport _: ReplayFailureWebSocketTransport
    ) async throws {
        try await client.connect(
            endpoint: URL(string: "ws://127.0.0.1:1")!,
            sessionToken: Data(repeating: 1, count: 32)
        )
        try await client.configure(try runtimeConfigurationCommand())
    }

    private func establishConfiguredConnection(
        _ client: WebSocketIPCClient,
        transport: BlockedReplayReconnectTransport
    ) async throws {
        try await client.connect(
            endpoint: URL(string: "ws://127.0.0.1:1")!,
            sessionToken: Data(repeating: 1, count: 32)
        )
        try await client.configure(try runtimeConfigurationCommand())
        await transport.armForScenario()
    }

    private func resetAck(
        resetID: String,
        sessionID: UUID,
        resumeFromSequence: UInt64
    ) -> String {
        #"{"protocol_version":1,"type":"audio_reset_ack","reset_id":"\#(resetID)","session_id":"\#(sessionID.uuidString.lowercased())","resume_from_sequence":\#(resumeFromSequence)}"#
    }

    private func audioAck(sessionID: UUID, acknowledged: UInt64) -> String {
        #"{"protocol_version":1,"type":"audio_ack","acknowledged":{"session_id":"\#(sessionID.uuidString.lowercased())","sequence":\#(acknowledged)},"latest_silence":null}"#
    }

    private func checkpointRestored(
        sessionID: UUID,
        ledgerGeneration: UInt64
    ) -> String {
        #"{"protocol_version":1,"type":"checkpoint_restored","meeting_id":"meeting-overflow","ledger_generation":\#(ledgerGeneration),"last_audio_ack":{"session_id":"\#(sessionID.uuidString.lowercased())","sequence":10},"latest_silence":{"session_id":"\#(sessionID.uuidString.lowercased())","sequence":60},"last_context_final":null,"last_suggestion":{"session_id":"\#(sessionID.uuidString.lowercased())","trigger_utterance_id":"u1","trigger_revision":1,"end_sequence":70}}"#
    }

    private func transcriptPartial(
        sessionID: UUID,
        interruptsCurrentRequest: Bool? = nil
    ) -> String {
        let interruption = interruptsCurrentRequest.map {
            #","interrupts_current_request":\#($0)"#
        } ?? ""
        return #"{"protocol_version":1,"type":"transcript_partial","session_id":"\#(sessionID.uuidString.lowercased())","utterance_id":"remote:1:1","revision":1,"request_id":null,"service_emitted_monotonic_ns":2,"channel":"remote","start_sequence":1,"end_sequence":1,"capture_start_monotonic_ns":2,"capture_end_monotonic_ns":2,"text":"new speech","language":"en","confidence":1.0\#(interruption)}"#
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

    private func ready() -> String {
        #"{"protocol_version":1,"type":"ready","service_version":"test"}"#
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

private actor CompletionRecorder {
    private(set) var completed = false
    func record() { completed = true }
}

private actor EventBarrier {
    private var signaled = false

    var hasSignaled: Bool { signaled }

    func signal() {
        signaled = true
    }

    func waitUntilSignaled() async throws {
        for _ in 0..<1_000 {
            if signaled { return }
            try await Task.sleep(for: .milliseconds(1))
        }
        throw WebSocketTransportError.closed
    }
}

private actor SuspensionGate {
    private var entered = false
    private var released = false
    private var continuation: CheckedContinuation<Void, Never>?

    func wait() async {
        entered = true
        guard !released else { return }
        await withCheckedContinuation { continuation = $0 }
    }

    func waitUntilEntered() async throws {
        for _ in 0..<1_000 {
            if entered { return }
            try await Task.sleep(for: .milliseconds(1))
        }
        throw WebSocketTransportError.closed
    }

    func release() {
        released = true
        let continuation = continuation
        self.continuation = nil
        continuation?.resume()
    }
}

private actor BlockingEventSink {
    private var entered = false
    private var released = false
    private var continuation: CheckedContinuation<Void, Never>?

    func wait() async {
        entered = true
        guard !released else { return }
        await withCheckedContinuation { continuation = $0 }
    }

    func waitUntilEntered() async {
        while !entered { await Task.yield() }
    }

    func release() {
        released = true
        let continuation = continuation
        self.continuation = nil
        continuation?.resume()
    }
}

private actor EpochControlledWebSocketTransport: WebSocketTransporting {
    private var generation = 0
    private var receivers: [Int: [CheckedContinuation<WebSocketTransportMessage, Error>]] = [:]
    private var sent: [WebSocketTransportMessage] = []
    private var shouldFailNextSend = false
    private var shouldCancelNextSend = false

    func connect(endpoint _: URL, sessionToken _: Data) async throws {
        generation += 1
    }

    func send(_ message: WebSocketTransportMessage) async throws {
        if shouldCancelNextSend {
            shouldCancelNextSend = false
            throw CancellationError()
        }
        if shouldFailNextSend {
            shouldFailNextSend = false
            throw WebSocketTransportError.closed
        }
        sent.append(message)
    }

    func receive() async throws -> WebSocketTransportMessage {
        let receiveGeneration = generation
        return try await withCheckedThrowingContinuation { continuation in
            receivers[receiveGeneration, default: []].append(continuation)
        }
    }

    func close() async {
        let pending = receivers.values.flatMap { $0 }
        receivers.removeAll()
        pending.forEach { $0.resume(throwing: WebSocketTransportError.closed) }
    }

    func waitForReceiver(generation: Int) async throws {
        for _ in 0..<1_000 {
            if receivers[generation]?.isEmpty == false { return }
            try await Task.sleep(for: .milliseconds(1))
        }
        throw WebSocketTransportError.closed
    }

    func deliver(_ message: WebSocketTransportMessage, generation: Int) {
        guard var pending = receivers[generation], !pending.isEmpty else { return }
        let continuation = pending.removeFirst()
        receivers[generation] = pending
        continuation.resume(returning: message)
    }

    func sentCountValue() -> Int { sent.count }
    func sentMessages() -> [WebSocketTransportMessage] { sent }
    func waitForSentMessage(after sentCount: Int) async throws -> WebSocketTransportMessage {
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: .seconds(1))
        while clock.now < deadline {
            if sent.count > sentCount { return sent[sentCount] }
            try await Task.sleep(for: .microseconds(50))
        }
        throw WebSocketTransportError.closed
    }
    func failNextSend() { shouldFailNextSend = true }
    func cancelNextSend() { shouldCancelNextSend = true }
}

private actor FirstCloseBlockingEpochTransport: WebSocketTransporting {
    private var generation = 0
    private var connectCount = 0
    private var closeCount = 0
    private var sent: [WebSocketTransportMessage] = []
    private var incoming: [Int: [WebSocketTransportMessage]] = [:]
    private var receivers: [Int: [CheckedContinuation<WebSocketTransportMessage, Error>]] = [:]
    private var firstCloseStarted = false
    private var firstCloseReleased = false
    private var firstCloseContinuation: CheckedContinuation<Void, Never>?

    func connect(endpoint _: URL, sessionToken _: Data) async throws {
        generation += 1
        connectCount += 1
    }

    func send(_ message: WebSocketTransportMessage) async throws {
        sent.append(message)
    }

    func receive() async throws -> WebSocketTransportMessage {
        let receiveGeneration = generation
        if var queued = incoming[receiveGeneration], !queued.isEmpty {
            let message = queued.removeFirst()
            incoming[receiveGeneration] = queued
            return message
        }
        return try await withCheckedThrowingContinuation { continuation in
            receivers[receiveGeneration, default: []].append(continuation)
        }
    }

    func close() async {
        closeCount += 1
        let pending = receivers.values.flatMap { $0 }
        receivers.removeAll()
        pending.forEach { $0.resume(throwing: WebSocketTransportError.closed) }
        guard closeCount == 1 else { return }
        firstCloseStarted = true
        guard !firstCloseReleased else { return }
        await withCheckedContinuation { firstCloseContinuation = $0 }
    }

    func deliver(_ message: WebSocketTransportMessage, generation: Int) {
        guard var pending = receivers[generation], !pending.isEmpty else {
            incoming[generation, default: []].append(message)
            return
        }
        let continuation = pending.removeFirst()
        receivers[generation] = pending
        continuation.resume(returning: message)
    }

    func clearSent() { sent.removeAll(keepingCapacity: true) }

    func waitForSentCount(_ expected: Int) async throws {
        for _ in 0..<1_000 {
            if sent.count >= expected { return }
            try await Task.sleep(for: .milliseconds(1))
        }
        throw WebSocketTransportError.closed
    }

    func waitForConnectCount(_ expected: Int) async throws {
        for _ in 0..<1_000 {
            if connectCount >= expected { return }
            try await Task.sleep(for: .milliseconds(1))
        }
        throw WebSocketTransportError.closed
    }

    func waitForFirstCloseStarted() async throws {
        for _ in 0..<1_000 {
            if firstCloseStarted { return }
            try await Task.sleep(for: .milliseconds(1))
        }
        throw WebSocketTransportError.closed
    }

    func releaseFirstClose() {
        firstCloseReleased = true
        let continuation = firstCloseContinuation
        firstCloseContinuation = nil
        continuation?.resume()
    }

    func closeCountValue() -> Int { closeCount }
}

private actor BlockedConnectWebSocketTransport: WebSocketTransporting {
    private var connectEntered = false
    private var connectReleased = false
    private var connectContinuation: CheckedContinuation<Void, Never>?
    private var connectCount = 0
    private var opened = false
    private var sent: [WebSocketTransportMessage] = []

    func connect(endpoint _: URL, sessionToken _: Data) async throws {
        connectEntered = true
        connectCount += 1
        if connectCount == 1, !connectReleased {
            await withCheckedContinuation { connectContinuation = $0 }
        }
        guard !opened else { throw WebSocketTransportError.invalidEndpoint }
        opened = true
    }

    func send(_ message: WebSocketTransportMessage) async throws {
        guard opened else { throw WebSocketTransportError.notConnected }
        sent.append(message)
    }

    func receive() async throws -> WebSocketTransportMessage {
        .text(#"{"protocol_version":1,"type":"ready","service_version":"test"}"#)
    }

    func close() async { opened = false }

    func waitUntilConnectEntered() async {
        while !connectEntered { await Task.yield() }
    }

    func releaseConnect() {
        connectReleased = true
        let continuation = connectContinuation
        connectContinuation = nil
        continuation?.resume()
    }

    func sentCount() -> Int { sent.count }
    func connectCountValue() -> Int { connectCount }
}

private actor HelloFailureThenSuccessTransport: WebSocketTransporting {
    private var opened = false
    private var failNextHello = true
    private var connectCount = 0
    private var closeCount = 0

    func connect(endpoint _: URL, sessionToken _: Data) async throws {
        guard !opened else { throw WebSocketTransportError.invalidEndpoint }
        opened = true
        connectCount += 1
    }

    func send(_ message: WebSocketTransportMessage) async throws {
        guard opened else { throw WebSocketTransportError.notConnected }
        if failNextHello {
            failNextHello = false
            throw WebSocketTransportError.closed
        }
    }

    func receive() async throws -> WebSocketTransportMessage {
        .text(#"{"protocol_version":1,"type":"ready","service_version":"test"}"#)
    }

    func close() async {
        opened = false
        closeCount += 1
    }

    func connectCountValue() -> Int { connectCount }
    func closeCountValue() -> Int { closeCount }
}

private actor ReplayFailureWebSocketTransport: WebSocketTransporting {
    private var opened = false
    private var readyDelivered = false
    private var incoming: [WebSocketTransportMessage] = []
    private var receivers: [CheckedContinuation<WebSocketTransportMessage, Error>] = []

    func connect(endpoint _: URL, sessionToken _: Data) async throws {
        opened = true
        readyDelivered = false
    }

    func send(_ message: WebSocketTransportMessage) async throws {
        guard opened else { throw WebSocketTransportError.notConnected }
        if case let .text(value) = message,
           value.contains(#""type":"configure_runtime""#) {
            deliver(.text(
                #"{"protocol_version":1,"type":"config_applied","config_revision":1}"#
            ))
            return
        }
        if case .binary = message { throw WebSocketTransportError.closed }
    }

    func receive() async throws -> WebSocketTransportMessage {
        guard opened else { throw WebSocketTransportError.closed }
        if !readyDelivered {
            readyDelivered = true
            return .text(
                #"{"protocol_version":1,"type":"ready","service_version":"test"}"#
            )
        }
        if !incoming.isEmpty { return incoming.removeFirst() }
        return try await withCheckedThrowingContinuation { receivers.append($0) }
    }

    func close() async {
        opened = false
        let pending = receivers
        receivers.removeAll()
        pending.forEach { $0.resume(throwing: WebSocketTransportError.closed) }
    }

    private func deliver(_ message: WebSocketTransportMessage) {
        guard !receivers.isEmpty else {
            incoming.append(message)
            return
        }
        let receiver = receivers.removeFirst()
        receiver.resume(returning: message)
    }
}

private actor BlockedReplayReconnectTransport: WebSocketTransporting {
    private var generation = 0
    private var connectCount = 0
    private let binarySendCountBeforeBlocking: Int
    private let failFirstBlockedBinaryOnRelease: Bool
    private var binarySendCount = 0
    private let textSendCountBeforeBlocking: Int?
    private var textSendCount = 0
    private var replayBlocked = false
    private var replayReleased = false
    private var replayContinuation: CheckedContinuation<Void, Never>?
    private var binaryGenerations: [Int] = []
    private var sent: [WebSocketTransportMessage] = []
    private var closeCount = 0
    private var scenarioArmed = false
    private var readyDelivered: Set<Int> = []
    private var incoming: [WebSocketTransportMessage] = []
    private var receiveContinuations: [CheckedContinuation<WebSocketTransportMessage, Error>] = []

    init(
        binarySendCountBeforeBlocking: Int = 0,
        textSendCountBeforeBlocking: Int? = nil,
        failFirstBlockedBinaryOnRelease: Bool = false
    ) {
        self.binarySendCountBeforeBlocking = binarySendCountBeforeBlocking
        self.textSendCountBeforeBlocking = textSendCountBeforeBlocking
        self.failFirstBlockedBinaryOnRelease = failFirstBlockedBinaryOnRelease
    }

    func connect(endpoint _: URL, sessionToken _: Data) async throws {
        connectCount += 1
        generation += 1
    }

    func send(_ message: WebSocketTransportMessage) async throws {
        sent.append(message)
        if !scenarioArmed {
            if case let .text(value) = message,
               value.contains(#""type":"configure_runtime""#) {
                deliver(.text(
                    #"{"protocol_version":1,"type":"config_applied","config_revision":1}"#
                ))
            }
            return
        }
        let shouldBlock: Bool
        switch message {
        case .binary:
            binarySendCount += 1
            shouldBlock = binarySendCount > binarySendCountBeforeBlocking
        case .text:
            textSendCount += 1
            shouldBlock = textSendCountBeforeBlocking.map {
                textSendCount > $0
            } ?? false
        }
        let isFirstBlockedSend = shouldBlock && !replayBlocked
        if isFirstBlockedSend {
            replayBlocked = true
            if !replayReleased {
                await withCheckedContinuation { replayContinuation = $0 }
            }
        }
        if case .binary = message {
            binaryGenerations.append(generation)
        }
        if isFirstBlockedSend, failFirstBlockedBinaryOnRelease,
           case .binary = message {
            throw WebSocketTransportError.closed
        }
    }

    func receive() async throws -> WebSocketTransportMessage {
        if !readyDelivered.contains(generation) {
            readyDelivered.insert(generation)
            return .text(
                #"{"protocol_version":1,"type":"ready","service_version":"test"}"#
            )
        }
        if !incoming.isEmpty { return incoming.removeFirst() }
        return try await withCheckedThrowingContinuation {
            receiveContinuations.append($0)
        }
    }

    func close() async {
        closeCount += 1
        let pending = receiveContinuations
        receiveContinuations.removeAll()
        pending.forEach { $0.resume(throwing: WebSocketTransportError.closed) }
    }

    func waitUntilReplayBlocked() async throws {
        for _ in 0..<1_000 {
            if replayBlocked { return }
            try await Task.sleep(for: .milliseconds(1))
        }
        throw WebSocketTransportError.closed
    }

    func releaseReplay() {
        replayReleased = true
        let continuation = replayContinuation
        replayContinuation = nil
        continuation?.resume()
    }

    func armForScenario() {
        scenarioArmed = true
        connectCount = 0
        binarySendCount = 0
        textSendCount = 0
        replayBlocked = false
        replayReleased = false
        replayContinuation = nil
        binaryGenerations.removeAll()
        sent.removeAll()
        closeCount = 0
    }

    func connectCountValue() -> Int { connectCount }
    func closeCountValue() -> Int { closeCount }
    func recordedBinaryGenerations() -> [Int] { binaryGenerations }
    func sentMessages() -> [WebSocketTransportMessage] { sent }

    private func deliver(_ message: WebSocketTransportMessage) {
        guard !receiveContinuations.isEmpty else {
            incoming.append(message)
            return
        }
        let receiver = receiveContinuations.removeFirst()
        receiver.resume(returning: message)
    }
}

private actor RecordingWebSocketTransport: WebSocketTransporting {
    private(set) var sent: [WebSocketTransportMessage] = []
    private(set) var closeCount = 0
    private var incoming: [WebSocketTransportMessage] = []
    private var receivers: [CheckedContinuation<WebSocketTransportMessage, Error>] = []

    func connect(endpoint: URL, sessionToken: Data) async throws {}
    func send(_ message: WebSocketTransportMessage) async throws { sent.append(message) }
    func receive() async throws -> WebSocketTransportMessage {
        if !incoming.isEmpty { return incoming.removeFirst() }
        return try await withCheckedThrowingContinuation { receivers.append($0) }
    }

    func close() async {
        closeCount += 1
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

    func waitForSentCount(_ expected: Int) async throws {
        for _ in 0..<1_000 {
            if sent.count >= expected { return }
            try await Task.sleep(for: .milliseconds(1))
        }
        throw WebSocketTransportError.closed
    }

    func clearSent() { sent.removeAll(keepingCapacity: true) }
    func pendingReceiverCount() -> Int { receivers.count }
}

private actor SendFailureThenReceiveFailureTransport: WebSocketTransporting {
    private var sendCount = 0
    private var sent: [WebSocketTransportMessage] = []
    private var receiveCount = 0
    private var blockedReceive = false
    private var receiveContinuation: CheckedContinuation<WebSocketTransportMessage, Error>?
    private var receiveWaiters: [CheckedContinuation<Void, Never>] = []
    private var failureDelivered = false
    private var failureWaiters: [CheckedContinuation<Void, Never>] = []

    func connect(endpoint: URL, sessionToken: Data) async throws {}

    func send(_ message: WebSocketTransportMessage) async throws {
        sendCount += 1
        if sendCount > 2 { throw WebSocketTransportError.closed }
        sent.append(message)
    }

    func receive() async throws -> WebSocketTransportMessage {
        receiveCount += 1
        if receiveCount == 1 {
            return .text(
                #"{"protocol_version":1,"type":"ready","service_version":"test"}"#
            )
        }
        blockedReceive = true
        receiveWaiters.forEach { $0.resume() }
        receiveWaiters.removeAll()
        do {
            return try await withCheckedThrowingContinuation { continuation in
                receiveContinuation = continuation
            }
        } catch {
            failureDelivered = true
            failureWaiters.forEach { $0.resume() }
            failureWaiters.removeAll()
            throw error
        }
    }

    func close() async {}

    func waitForBlockedReceive() async {
        if blockedReceive { return }
        await withCheckedContinuation { receiveWaiters.append($0) }
    }

    func waitForSentCount(_ expected: Int) async throws {
        for _ in 0..<1_000 {
            if sendCount >= expected { return }
            try await Task.sleep(for: .milliseconds(1))
        }
        throw WebSocketTransportError.closed
    }

    func sentMessages() -> [WebSocketTransportMessage] { sent }

    func failReceive() {
        receiveContinuation?.resume(throwing: WebSocketTransportError.closed)
        receiveContinuation = nil
    }

    func waitForDeliveredReceiveFailure() async {
        if failureDelivered { return }
        await withCheckedContinuation { failureWaiters.append($0) }
    }
}

private actor BlockingCloseWebSocketTransport: WebSocketTransporting {
    private(set) var sent: [WebSocketTransportMessage] = []
    private(set) var closeCount = 0
    private var closeStartWaiters: [CheckedContinuation<Void, Never>] = []
    private var closeContinuations: [CheckedContinuation<Void, Never>] = []
    private var incoming: [WebSocketTransportMessage] = []
    private var receivers: [CheckedContinuation<WebSocketTransportMessage, Error>] = []

    func connect(endpoint: URL, sessionToken: Data) async throws {}
    func send(_ message: WebSocketTransportMessage) async throws { sent.append(message) }
    func receive() async throws -> WebSocketTransportMessage {
        if !incoming.isEmpty { return incoming.removeFirst() }
        return try await withCheckedThrowingContinuation { receivers.append($0) }
    }

    func close() async {
        closeCount += 1
        let pendingReceivers = receivers
        receivers.removeAll()
        pendingReceivers.forEach { $0.resume(throwing: WebSocketTransportError.closed) }
        closeStartWaiters.forEach { $0.resume() }
        closeStartWaiters.removeAll()
        await withCheckedContinuation { closeContinuations.append($0) }
    }

    func waitForSentCount(_ expectedCount: Int) async throws {
        for _ in 0..<1_000 {
            if sent.count >= expectedCount { return }
            try await Task.sleep(for: .milliseconds(1))
        }
        throw WebSocketTransportError.closed
    }

    func deliver(_ message: WebSocketTransportMessage) {
        guard !receivers.isEmpty else {
            incoming.append(message)
            return
        }
        receivers.removeFirst().resume(returning: message)
    }

    func clearSent() { sent.removeAll(keepingCapacity: true) }

    func waitForCloseStarted() async {
        if closeCount > 0 { return }
        await withCheckedContinuation { closeStartWaiters.append($0) }
    }

    func releaseClose() {
        guard !closeContinuations.isEmpty else { return }
        closeContinuations.removeFirst().resume()
    }

    func waitForCloseCount(_ expectedCount: Int) async throws {
        for _ in 0..<1_000 {
            if closeCount >= expectedCount { return }
            try await Task.sleep(for: .milliseconds(1))
        }
        throw WebSocketTransportError.closed
    }
}
