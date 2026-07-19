import CopilotAudio
import CopilotCore
import Foundation

public enum IPCClientState: Sendable, Equatable {
    case disconnected
    case connecting
    case authenticated
    case configured(revision: UInt64)
    case recovering
}

public enum IPCRecoveryReason: Sendable, Equatable {
    case transportClosed
    case heartbeatTimeout
    case protocolViolation
}

public enum WebSocketIPCClientError: Error, Sendable, Equatable {
    case sessionNotActive
    case invalidFrame
    case resetAlreadyPending
    case handshakeTimeout
    case configurationTimeout
    case serverRejected(String)
}

public struct CheckpointRestoreToken: Sendable, Equatable, Hashable {
    fileprivate let id: UUID

    fileprivate init(id: UUID = UUID()) {
        self.id = id
    }
}

public typealias IPCEventSink = @Sendable (ServerEvent) async -> Void
public typealias IPCRecoveryHandler = @Sendable (IPCRecoveryReason) async -> Void

public actor WebSocketIPCClient {
    private struct PendingSessionStart: Sendable {
        let operationID: UUID
        let sessionID: UUID
        let heartbeatID: String
        var acknowledged = false
        var errorCodes: [String] = []
        var transportLost = false
    }

    private struct PendingResume: Sendable {
        let requested: CheckpointMessage
        let sessionID: UUID
        let retainedFrames: [AudioFrame]
    }

    private enum CheckpointRestoreKind: Sendable {
        case automatic(PendingResume)
        case recoveredMeeting
    }

    private struct CheckpointRestoreOwner: Sendable {
        let token: CheckpointRestoreToken
        let meetingID: String
        let kind: CheckpointRestoreKind
    }

    private let transport: any WebSocketTransporting
    private let codec: ControlMessageCodec
    private let eventSink: IPCEventSink
    private let recoveryHandler: IPCRecoveryHandler
    private let sessionStartTimeout: Duration
    private let sessionStartPollInterval: Duration
    private let sessionStartRetryInterval: Duration
    private var receiveTask: Task<Void, Never>?
    private var coalescingTask: Task<Void, Never>?
    private var coalescedEvents: [String: ServerEvent] = [:]
    private var sendWindow: AudioSendWindow?
    private var activeSessionID: UUID?
    private var outstandingHeartbeats: Set<String> = []
    private var pendingResetID: String?
    private var heartbeatRecoveryRequested = false
    private var checkpointRestoreOwner: CheckpointRestoreOwner?
    private var consumedCheckpointRestoreTokens: Set<CheckpointRestoreToken> = []
    private var pendingSessionStart: PendingSessionStart?
    private var closeOperations: Set<UUID> = []
    private var serverRejectionCode: String?

    private var isClosing: Bool { !closeOperations.isEmpty }

    public private(set) var state: IPCClientState = .disconnected
    public private(set) var checkpoint: CheckpointMessage?
    public private(set) var sessionPaused = false
    public private(set) var currentRequestID: String?

    public init(
        transport: any WebSocketTransporting = WebSocketTransport(),
        codec: ControlMessageCodec = ControlMessageCodec(),
        eventSink: @escaping IPCEventSink = { _ in },
        recoveryHandler: @escaping IPCRecoveryHandler = { _ in },
        sessionStartTimeout: Duration = .seconds(60),
        sessionStartPollInterval: Duration = .milliseconds(10),
        sessionStartRetryInterval: Duration = .milliseconds(50)
    ) {
        self.transport = transport
        self.codec = codec
        self.eventSink = eventSink
        self.recoveryHandler = recoveryHandler
        self.sessionStartTimeout = sessionStartTimeout
        self.sessionStartPollInterval = sessionStartPollInterval
        self.sessionStartRetryInterval = sessionStartRetryInterval
    }

    public func connect(endpoint: URL, sessionToken: Data) async throws {
        receiveTask?.cancel()
        receiveTask = nil
        outstandingHeartbeats.removeAll()
        heartbeatRecoveryRequested = false
        checkpointRestoreOwner = nil
        consumedCheckpointRestoreTokens.removeAll()
        pendingSessionStart = nil
        serverRejectionCode = nil
        state = .connecting
        do {
            try await transport.connect(endpoint: endpoint, sessionToken: sessionToken)
            try await send(.hello(clientName: "AI Meeting Copilot", clientVersion: "1"))
        } catch {
            state = .disconnected
            pendingSessionStart = nil
            throw error
        }
        receiveTask = Task { [weak self] in await self?.receiveLoop() }
        for _ in 0..<1_000 {
            if state == .authenticated {
                pendingSessionStart = nil
                return
            }
            if let serverRejectionCode {
                state = .recovering
                await transport.close()
                pendingSessionStart = nil
                throw WebSocketIPCClientError.serverRejected(serverRejectionCode)
            }
            if state == .recovering { break }
            try? await Task.sleep(for: .milliseconds(10))
        }
        state = .recovering
        await transport.close()
        pendingSessionStart = nil
        throw WebSocketIPCClientError.handshakeTimeout
    }

    public func configure(_ command: ClientCommand) async throws {
        guard case .configureRuntime = command else {
            throw ControlMessageCodecError.invalidControlMessage
        }
        serverRejectionCode = nil
        try await send(command)
        for _ in 0..<1_000 {
            if case .configured = state { return }
            if let serverRejectionCode {
                state = .recovering
                await transport.close()
                throw WebSocketIPCClientError.serverRejected(serverRejectionCode)
            }
            if state == .recovering { break }
            try? await Task.sleep(for: .milliseconds(10))
        }
        state = .recovering
        await transport.close()
        throw WebSocketIPCClientError.configurationTimeout
    }

    public func activateSession(_ sessionID: UUID) {
        activeSessionID = sessionID
        sendWindow = AudioSendWindow(sessionID: sessionID)
        currentRequestID = nil
        pendingResetID = nil
        checkpointRestoreOwner = nil
        consumedCheckpointRestoreTokens.removeAll()
        serverRejectionCode = nil
        checkpoint = nil
        coalescingTask?.cancel()
        coalescingTask = nil
        coalescedEvents.removeAll()
        sessionPaused = false
    }

    public func deactivateSession() async {
        activeSessionID = nil
        let oldWindow = sendWindow
        sendWindow = nil
        currentRequestID = nil
        pendingResetID = nil
        checkpointRestoreOwner = nil
        consumedCheckpointRestoreTokens.removeAll()
        checkpoint = nil
        coalescingTask?.cancel()
        coalescingTask = nil
        coalescedEvents.removeAll()
        sessionPaused = false
        await oldWindow?.clear()
    }

    public func send(_ command: ClientCommand) async throws {
        try await transport.send(.text(codec.encode(command)))
    }

    public func startSession(
        sessionID: UUID,
        meetingTitle: String,
        language: String
    ) async throws {
        guard !isClosing else {
            throw WebSocketIPCClientError.serverRejected(
                "session_start_transport_lost"
            )
        }
        guard pendingSessionStart == nil else {
            throw WebSocketIPCClientError.serverRejected(
                "session_start_already_pending"
            )
        }
        let operationID = UUID()
        pendingSessionStart = PendingSessionStart(
            operationID: operationID,
            sessionID: sessionID,
            heartbeatID: ""
        )
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: sessionStartTimeout)
        defer {
            if pendingSessionStart?.operationID == operationID {
                pendingSessionStart = nil
            }
        }
        while clock.now < deadline {
            try Task.checkCancellation()
            guard pendingSessionStart?.operationID == operationID else {
                throw WebSocketIPCClientError.serverRejected(
                    "knowledge_index_start_timeout"
                )
            }
            let heartbeatID = UUID().uuidString.lowercased()
            pendingSessionStart = PendingSessionStart(
                operationID: operationID,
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
            } catch let error as CancellationError {
                throw error
            } catch {
                await requestRecovery(.transportClosed)
                throw WebSocketIPCClientError.serverRejected(
                    "session_start_transport_lost"
                )
            }
            var retryAfterReadinessRejection = false
            while clock.now < deadline {
                try Task.checkCancellation()
                guard let pending = pendingSessionStart,
                      pending.operationID == operationID else {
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
                    retryAfterReadinessRejection = true
                    break
                }
                try await Task.sleep(for: sessionStartPollInterval)
            }
            guard retryAfterReadinessRejection else { break }
            let remaining = clock.now.duration(to: deadline)
            guard remaining > .zero else { break }
            try await Task.sleep(for: min(sessionStartRetryInterval, remaining))
        }
        throw WebSocketIPCClientError.serverRejected("knowledge_index_start_timeout")
    }

    public func sendAudioFrame(_ frame: AudioFrame) async throws {
        guard let sendWindow else { throw WebSocketIPCClientError.sessionNotActive }
        let frames = await sendWindow.enqueue(frame)
        try await sendBinaryFrames(frames)
    }

    public func handleCaptureEvent(_ event: AudioCaptureEvent) async throws {
        switch event {
        case let .frame(frame):
            try await sendAudioFrame(frame)
        case let .discontinuity(reason, droppedAfterSequence, resumeFromSequence):
            try await requestAudioReset(
                reason: reason,
                droppedAfterSequence: droppedAfterSequence,
                resumeFromSequence: resumeFromSequence
            )
        case .degraded:
            break
        }
    }

    @discardableResult
    public func resumeCheckpoint(
        _ command: ClientCommand,
        sessionID: UUID,
        retainedFrames: [AudioFrame]
    ) async throws -> CheckpointRestoreToken {
        guard case let .resumeCheckpoint(requested) = command else {
            throw ControlMessageCodecError.invalidControlMessage
        }
        activateSession(sessionID)
        let token = CheckpointRestoreToken()
        checkpointRestoreOwner = CheckpointRestoreOwner(
            token: token,
            meetingID: requested.meetingID,
            kind: .automatic(PendingResume(
                requested: requested,
                sessionID: sessionID,
                retainedFrames: retainedFrames
            ))
        )
        do {
            try await send(command)
            return token
        } catch {
            cancelCheckpointRestore(token)
            throw error
        }
    }

    @discardableResult
    public func resumeRecoveredMeeting(
        meetingID: String
    ) async throws -> CheckpointRestoreToken {
        let token = CheckpointRestoreToken()
        checkpointRestoreOwner = CheckpointRestoreOwner(
            token: token,
            meetingID: meetingID,
            kind: .recoveredMeeting
        )
        do {
            try await send(try .resumeRecoveredMeeting(meetingID: meetingID))
            return token
        } catch {
            cancelCheckpointRestore(token)
            throw error
        }
    }

    public func cancelCheckpointRestore(_ token: CheckpointRestoreToken) {
        if checkpointRestoreOwner?.token == token {
            checkpointRestoreOwner = nil
        }
        consumedCheckpointRestoreTokens.remove(token)
    }

    public func withCheckpointRestoreOwnership(
        _ token: CheckpointRestoreToken,
        operation: @Sendable () async throws -> Void
    ) async throws {
        guard checkpointRestoreOwner?.token == token
                || consumedCheckpointRestoreTokens.contains(token) else {
            throw WebSocketIPCClientError.serverRejected("checkpoint_restore_inactive")
        }
        defer { cancelCheckpointRestore(token) }
        try await operation()
    }

    public func requestAudioReset(
        reason: AudioResetReason,
        droppedAfterSequence: UInt64?,
        resumeFromSequence: UInt64
    ) async throws {
        guard let sessionID = activeSessionID, let sendWindow else {
            throw WebSocketIPCClientError.sessionNotActive
        }
        guard pendingResetID == nil else { throw WebSocketIPCClientError.resetAlreadyPending }
        let resetID = UUID().uuidString
        pendingResetID = resetID
        await sendWindow.beginReset(resetID: resetID, resumeFromSequence: resumeFromSequence)
        try await send(.resetAudioStream(
            resetID: resetID,
            sessionID: sessionID,
            droppedAfterSequence: droppedAfterSequence,
            resumeFromSequence: resumeFromSequence,
            reason: reason
        ))
    }

    public func setCurrentRequestID(_ requestID: String?) {
        if currentRequestID != requestID {
            invalidateCurrentRequest()
        }
        currentRequestID = requestID
    }

    @discardableResult
    public func togglePause(sessionID: UUID, operationID: String) async throws -> Bool {
        guard sessionID == activeSessionID else {
            throw WebSocketIPCClientError.sessionNotActive
        }
        try await send(try .pauseSession(
            sessionID: sessionID,
            operationID: operationID
        ))
        sessionPaused.toggle()
        return sessionPaused
    }

    public func heartbeatTick(nowNanos: UInt64) async {
        let heartbeatID = UUID().uuidString
        outstandingHeartbeats.insert(heartbeatID)
        try? await send(.heartbeat(
            heartbeatID: heartbeatID,
            clientMonotonicNanos: nowNanos
        ))
        if outstandingHeartbeats.count >= 3, !heartbeatRecoveryRequested {
            heartbeatRecoveryRequested = true
            await requestRecovery(.heartbeatTimeout)
        }
    }

    public func handleIncoming(_ message: WebSocketTransportMessage) async {
        switch message {
        case .binary:
            await requestRecovery(.protocolViolation)
        case let .text(value):
            do {
                try await handle(codec.decodeServerEvent(value))
            } catch {
                await requestRecovery(.protocolViolation)
            }
        }
    }

    public func close() async {
        let closeOperationID = UUID()
        closeOperations.insert(closeOperationID)
        defer { closeOperations.remove(closeOperationID) }
        receiveTask?.cancel()
        receiveTask = nil
        pendingSessionStart = nil
        await deactivateSession()
        await transport.close()
        state = .disconnected
        outstandingHeartbeats.removeAll()
        heartbeatRecoveryRequested = false
        serverRejectionCode = nil
    }

    public func currentResourceQueueDepth() async -> Int {
        let audioDepth = await sendWindow?.currentDepth ?? 0
        let resetDepth = pendingResetID == nil ? 0 : 1
        let resumeDepth: Int
        if case let .automatic(pending)? = checkpointRestoreOwner?.kind {
            resumeDepth = pending.retainedFrames.count
        } else {
            resumeDepth = 0
        }
        return audioDepth + coalescedEvents.count + outstandingHeartbeats.count
            + resetDepth + resumeDepth
    }

    private func receiveLoop() async {
        while !Task.isCancelled {
            do {
                await handleIncoming(try await transport.receive())
            } catch {
                guard !Task.isCancelled else { return }
                guard state != .recovering else { return }
                await requestRecovery(.transportClosed)
                return
            }
        }
    }

    private func requestRecovery(_ reason: IPCRecoveryReason) async {
        guard state != .recovering else { return }
        let suppressRecoveryHandler = pendingSessionStart != nil
        pendingSessionStart?.transportLost = true
        state = .recovering
        await transport.close()
        if suppressRecoveryHandler { return }
        await recoveryHandler(reason)
    }

    private func handle(_ event: ServerEvent) async throws {
        switch event {
        case .ready:
            state = .authenticated
        case let .configApplied(value):
            state = .configured(revision: value.configRevision)
        case let .heartbeatAck(value):
            outstandingHeartbeats.remove(value.heartbeatID)
            if outstandingHeartbeats.isEmpty { heartbeatRecoveryRequested = false }
            if pendingSessionStart?.heartbeatID == value.heartbeatID {
                pendingSessionStart?.acknowledged = true
            }
        case let .audioAck(value):
            if let sendWindow {
                try await sendBinaryFrames(await sendWindow.acknowledge(value.acknowledged))
            }
        case let .audioResetAck(value):
            guard value.resetID == pendingResetID, let sendWindow else { return }
            pendingResetID = nil
            let frames = await sendWindow.completeReset(
                resetID: value.resetID,
                sessionID: value.sessionID,
                resumeFromSequence: value.resumeFromSequence
            )
            try await sendBinaryFrames(frames)
        case let .checkpoint(value):
            if checkpoint.map({ value.ledgerGeneration >= $0.ledgerGeneration }) ?? true {
                checkpoint = value
            }
        case let .checkpointRestored(value):
            guard let owner = checkpointRestoreOwner,
                  owner.meetingID == value.meetingID else { return }
            switch owner.kind {
            case let .automatic(pendingResume):
                guard value.ledgerGeneration >= pendingResume.requested.ledgerGeneration else {
                    return
                }
                checkpointRestoreOwner = nil
                consumedCheckpointRestoreTokens.insert(owner.token)
                checkpoint = value
                try await replayAfterRestore(pendingResume, restored: value)
            case .recoveredMeeting:
                checkpointRestoreOwner = nil
                consumedCheckpointRestoreTokens.insert(owner.token)
                checkpoint = value
            }
        case let .error(value):
            checkpointRestoreOwner = nil
            if pendingSessionStart != nil {
                pendingSessionStart?.errorCodes.append(value.code)
                if value.code == "knowledge_index_not_ready" { return }
            }
            serverRejectionCode = value.code
        case let .transcriptPartial(value):
            guard value.sessionID == activeSessionID else { return }
            if value.channel == .remote { invalidateCurrentRequest() }
            coalesce(
                event,
                key: "transcript:\(value.sessionID.uuidString):\(value.utteranceID)"
            )
            return
        case let .transcriptFinal(value):
            guard value.sessionID == activeSessionID else { return }
            if value.channel == .remote { invalidateCurrentRequest() }
            coalescedEvents[
                "transcript:\(value.sessionID.uuidString):\(value.utteranceID)"
            ] = nil
        case let .suggestionDelta(value):
            guard value.sessionID == activeSessionID,
                  value.requestID == currentRequestID else { return }
            coalesce(event, key: "suggestion:\(value.requestID)")
            return
        case let .suggestionFinal(value):
            guard value.sessionID == activeSessionID,
                  value.requestID == currentRequestID else { return }
            coalescedEvents["suggestion:\(value.requestID)"] = nil
        case let .retrievalStatus(value):
            if value.status == .started {
                if currentRequestID != value.requestID {
                    invalidateCurrentRequest()
                }
                currentRequestID = value.requestID
            } else {
                guard value.requestID == currentRequestID else { return }
            }
        case let .evidenceDetail(value):
            guard value.requestID == currentRequestID else { return }
        default:
            break
        }
        await eventSink(event)
    }

    private func invalidateCurrentRequest() {
        if let currentRequestID {
            coalescedEvents["suggestion:\(currentRequestID)"] = nil
        }
        currentRequestID = nil
    }

    private func coalesce(_ event: ServerEvent, key: String) {
        coalescedEvents[key] = event
        guard coalescingTask == nil else { return }
        coalescingTask = Task { [weak self] in
            try? await Task.sleep(for: .milliseconds(16))
            guard !Task.isCancelled else { return }
            await self?.flushCoalescedEvents()
        }
    }

    func flushCoalescedEvents() async {
        coalescingTask?.cancel()
        coalescingTask = nil
        let events = coalescedEvents.sorted { $0.key < $1.key }.map(\.value)
        coalescedEvents.removeAll(keepingCapacity: true)
        for event in events { await eventSink(event) }
    }

    private func sendBinaryFrames(_ frames: [AudioFrame]) async throws {
        for frame in frames {
            let header = AudioFrameHeader(
                channel: frame.channel,
                flags: frame.flags,
                sequence: frame.sequence,
                captureMonotonicNanos: frame.captureMonotonicNanos,
                sampleCount: frame.sampleCount,
                payloadBytes: UInt32(frame.pcmS16LE.count)
            )
            var message = try BinaryAudioCodec.encode(header)
            message.append(frame.pcmS16LE)
            try await transport.send(.binary(message))
        }
    }

    private func replayAfterRestore(
        _ pending: PendingResume,
        restored: CheckpointMessage
    ) async throws {
        guard let sendWindow else { throw WebSocketIPCClientError.sessionNotActive }
        let plan = AudioSendWindow.makeReplayPlan(
            sessionID: pending.sessionID,
            retainedFrames: pending.retainedFrames,
            lastAudioAck: restored.lastAudioAck,
            latestSilence: restored.latestSilence,
            lastSuggestion: restored.lastSuggestion
        )
        if plan.requiresReset, let resume = plan.resumeFromSequence {
            let resetID = UUID().uuidString
            pendingResetID = resetID
            await sendWindow.beginReset(resetID: resetID, resumeFromSequence: resume)
            try await send(.resetAudioStream(
                resetID: resetID,
                sessionID: pending.sessionID,
                droppedAfterSequence: restored.lastAudioAck?.sequence,
                resumeFromSequence: resume,
                reason: .replayOverflow
            ))
            for frame in plan.frames { _ = await sendWindow.enqueue(frame) }
            return
        }
        for frame in plan.frames {
            try await sendBinaryFrames(await sendWindow.enqueue(frame))
        }
    }
}
