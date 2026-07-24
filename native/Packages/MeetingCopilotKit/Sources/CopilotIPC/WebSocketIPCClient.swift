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

    private enum CheckpointRestorePhase: Sendable {
        case pending
        case processing
        case completed
    }

    private struct CheckpointRestoreState: Sendable {
        let token: CheckpointRestoreToken
        let meetingID: String
        let kind: CheckpointRestoreKind
        var phase: CheckpointRestorePhase
    }

    private struct CheckpointReplayEpoch: Sendable, Equatable {
        let token: CheckpointRestoreToken
        let connectionGeneration: UInt64
    }

    private struct PendingCheckpointResetReplay: Sendable {
        let resetID: String
        let sessionID: UUID
        let resumeFromSequence: UInt64
        let epoch: CheckpointReplayEpoch
        let restored: CheckpointMessage
    }

    private struct PendingAudioReset: Sendable {
        let ownerID: UUID
        let resetID: String
        let sessionID: UUID
        let resumeFromSequence: UInt64
        let connectionGeneration: UInt64
        let window: AudioSendWindow
    }

    private struct TransportConnectOwner: Sendable, Equatable {
        let token: UUID
        let generation: UInt64
    }

    private struct BinarySendPermit: Sendable, Equatable {
        let id: UUID
    }

    private struct BinarySendPermitWaiter {
        let permit: BinarySendPermit
        let continuation: CheckedContinuation<BinarySendPermit, any Error>
    }

    private let transport: any WebSocketTransporting
    private let codec: ControlMessageCodec
    private let eventSink: IPCEventSink
    private let recoveryHandler: IPCRecoveryHandler
    private let sessionStartTimeout: Duration
    private let sessionStartPollInterval: Duration
    private let sessionStartRetryInterval: Duration
    private let connectionDrainTimeout: Duration
    private var receiveTask: Task<Void, Never>?
    private var coalescingTask: Task<Void, Never>?
    private var coalescedEvents: [String: ServerEvent] = [:]
    private var sendWindow: AudioSendWindow?
    private var activeSessionID: UUID?
    private var outstandingHeartbeats: Set<String> = []
    private var pendingAudioReset: PendingAudioReset?
    private var heartbeatRecoveryRequested = false
    private var checkpointRestoreState: CheckpointRestoreState?
    // Restore responses lack correlation IDs, so a connection permits one restore attempt.
    private var checkpointRestoreEpochAvailable = false
    private var checkpointRestoreProcessing = false
    private var activeCheckpointReplayEpoch: CheckpointReplayEpoch?
    private var pendingCheckpointResetReplay: PendingCheckpointResetReplay?
    private var activeTransportSendCount = 0
    private var activeAudioResetCount = 0
    private var activeBinarySendPermit: BinarySendPermit?
    private var binarySendPermitWaiters: [BinarySendPermitWaiter] = []
    private var activeTransportConnectOwner: TransportConnectOwner?
    private var activeTransportCloseCount = 0
    private var connectionGeneration: UInt64 = 0
    private var transportGeneration: UInt64?
    private var configuredTransportGeneration: UInt64?
    private var externallySendableGeneration: UInt64?
    private var transportMayBeOpen = false
    private var pendingSessionStart: PendingSessionStart?
    private var closeOperations: Set<UUID> = []
    private var serverRejectionCode: String?
    private var connectTerminalSuccessHookForTesting: (@Sendable () async -> Void)?
    private var connectPollCompletedHookForTesting: (@Sendable () async -> Void)?
    private var checkpointResetPreparationHookForTesting: (@Sendable () async -> Void)?
    private var audioResetBatchPreparedHookForTesting: (@Sendable () async -> Void)?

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
        sessionStartRetryInterval: Duration = .milliseconds(50),
        connectionDrainTimeout: Duration = .milliseconds(750)
    ) {
        self.transport = transport
        self.codec = codec
        self.eventSink = eventSink
        self.recoveryHandler = recoveryHandler
        self.sessionStartTimeout = sessionStartTimeout
        self.sessionStartPollInterval = sessionStartPollInterval
        self.sessionStartRetryInterval = sessionStartRetryInterval
        self.connectionDrainTimeout = connectionDrainTimeout
    }

    func installConnectTerminalSuccessHookForTesting(
        _ hook: @escaping @Sendable () async -> Void
    ) {
        connectTerminalSuccessHookForTesting = hook
    }

    func installConnectPollCompletedHookForTesting(
        _ hook: @escaping @Sendable () async -> Void
    ) {
        connectPollCompletedHookForTesting = hook
    }

    func installCheckpointResetPreparationHookForTesting(
        _ hook: @escaping @Sendable () async -> Void
    ) {
        checkpointResetPreparationHookForTesting = hook
    }

    func installAudioResetBatchPreparedHookForTesting(
        _ hook: @escaping @Sendable () async -> Void
    ) {
        audioResetBatchPreparedHookForTesting = hook
    }

    func binarySendPermitWaiterCountForTesting() -> Int {
        binarySendPermitWaiters.count
    }

    public func connect(endpoint: URL, sessionToken: Data) async throws {
        guard !isClosing else { throw CancellationError() }
        connectionGeneration &+= 1
        let generation = connectionGeneration
        let interruptedReset = takePendingAudioReset()
        configuredTransportGeneration = nil
        externallySendableGeneration = nil
        receiveTask?.cancel()
        receiveTask = nil
        outstandingHeartbeats.removeAll()
        heartbeatRecoveryRequested = false
        checkpointRestoreState = nil
        checkpointRestoreEpochAvailable = false
        activeCheckpointReplayEpoch = nil
        pendingCheckpointResetReplay = nil
        pendingSessionStart = nil
        serverRejectionCode = nil
        state = .connecting
        if let interruptedReset {
            await cancelAudioReset(interruptedReset)
            guard generation == connectionGeneration else { throw CancellationError() }
            try Task.checkCancellation()
        }
        let clock = ContinuousClock()
        let connectionDrainDeadline = clock.now.advanced(by: connectionDrainTimeout)
        while activeTransportSendCount > 0
            || checkpointRestoreProcessing
            || activeAudioResetCount > 0
            || activeTransportConnectOwner != nil
            || activeTransportCloseCount > 0 {
            try Task.checkCancellation()
            guard generation == connectionGeneration else { throw CancellationError() }
            let remaining = clock.now.duration(to: connectionDrainDeadline)
            guard remaining > .zero else {
                state = .recovering
                transportGeneration = nil
                configuredTransportGeneration = nil
                throw WebSocketIPCClientError.serverRejected(
                    "connection_drain_timeout"
                )
            }
            try await Task.sleep(for: min(.milliseconds(1), remaining))
        }
        if transportMayBeOpen {
            transportGeneration = nil
            configuredTransportGeneration = nil
            await closeTransport()
            guard generation == connectionGeneration else { throw CancellationError() }
            try Task.checkCancellation()
            transportMayBeOpen = false
        }
        let connectOwner = TransportConnectOwner(
            token: UUID(),
            generation: generation
        )
        activeTransportConnectOwner = connectOwner
        do {
            try await transport.connect(endpoint: endpoint, sessionToken: sessionToken)
        } catch {
            await cleanUpTransportConnect(connectOwner)
            if generation == connectionGeneration {
                state = .disconnected
                pendingSessionStart = nil
            }
            throw error
        }
        guard generation == connectionGeneration,
              activeTransportConnectOwner == connectOwner,
              !Task.isCancelled else {
            await cleanUpTransportConnect(connectOwner)
            throw CancellationError()
        }
        transportMayBeOpen = true
        transportGeneration = generation
        activeTransportConnectOwner = nil
        do {
            try await sendTransportMessage(
                .text(codec.encode(.hello(
                    clientName: "AI Meeting Copilot",
                    clientVersion: "1"
                ))),
                connectionGeneration: generation
            )
            guard generation == connectionGeneration else { throw CancellationError() }
        } catch {
            if generation == connectionGeneration {
                transportGeneration = nil
                configuredTransportGeneration = nil
                externallySendableGeneration = nil
                await closeTransport()
                guard generation == connectionGeneration else { throw error }
                transportMayBeOpen = false
                state = .disconnected
                pendingSessionStart = nil
            }
            throw error
        }
        receiveTask = Task { [weak self] in
            await self?.receiveLoop(connectionGeneration: generation)
        }
        do {
            for _ in 0..<1_000 {
                try Task.checkCancellation()
                guard generation == connectionGeneration else { throw CancellationError() }
                switch state {
                case .authenticated, .configured:
                    if let connectTerminalSuccessHookForTesting {
                        await connectTerminalSuccessHookForTesting()
                        guard generation == connectionGeneration else {
                            throw CancellationError()
                        }
                    }
                    try Task.checkCancellation()
                    checkpointRestoreState = nil
                    checkpointRestoreEpochAvailable = true
                    return
                case .disconnected, .connecting, .recovering:
                    break
                }
                if let serverRejectionCode {
                    state = .recovering
                    transportGeneration = nil
                    configuredTransportGeneration = nil
                    externallySendableGeneration = nil
                    await closeTransport()
                    guard generation == connectionGeneration else { throw CancellationError() }
                    transportMayBeOpen = false
                    pendingSessionStart = nil
                    throw WebSocketIPCClientError.serverRejected(serverRejectionCode)
                }
                if state == .recovering { break }
                if let connectPollCompletedHookForTesting {
                    await connectPollCompletedHookForTesting()
                    guard generation == connectionGeneration else {
                        throw CancellationError()
                    }
                }
                try await Task.sleep(for: .milliseconds(10))
            }
            state = .recovering
            transportGeneration = nil
            configuredTransportGeneration = nil
            externallySendableGeneration = nil
            await closeTransport()
            guard generation == connectionGeneration else { throw CancellationError() }
            transportMayBeOpen = false
            pendingSessionStart = nil
            throw WebSocketIPCClientError.handshakeTimeout
        } catch is CancellationError {
            if generation == connectionGeneration {
                await close()
            }
            throw CancellationError()
        }
    }

    public func configure(_ command: ClientCommand) async throws {
        guard case .configureRuntime = command else {
            throw ControlMessageCodecError.invalidControlMessage
        }
        let generation = connectionGeneration
        try ensureAuthenticatedTransportGeneration(generation)
        serverRejectionCode = nil
        do {
            try await sendTransportMessage(
                .text(codec.encode(command)),
                connectionGeneration: generation
            )
            for _ in 0..<1_000 {
                try Task.checkCancellation()
                guard generation == connectionGeneration else { throw CancellationError() }
                if case .configured = state {
                    try Task.checkCancellation()
                    configuredTransportGeneration = generation
                    if activeSessionID == nil {
                        externallySendableGeneration = generation
                    }
                    return
                }
                if let serverRejectionCode {
                    state = .recovering
                    transportGeneration = nil
                    configuredTransportGeneration = nil
                    externallySendableGeneration = nil
                    await closeTransport()
                    guard generation == connectionGeneration else { throw CancellationError() }
                    transportMayBeOpen = false
                    throw WebSocketIPCClientError.serverRejected(serverRejectionCode)
                }
                if state == .recovering { break }
                try await Task.sleep(for: .milliseconds(10))
            }
            state = .recovering
            transportGeneration = nil
            configuredTransportGeneration = nil
            externallySendableGeneration = nil
            await closeTransport()
            guard generation == connectionGeneration else { throw CancellationError() }
            transportMayBeOpen = false
            throw WebSocketIPCClientError.configurationTimeout
        } catch is CancellationError {
            if generation == connectionGeneration {
                await close()
            }
            throw CancellationError()
        }
    }

    public func activateSession(_ sessionID: UUID) {
        checkpointRestoreState = nil
        activeCheckpointReplayEpoch = nil
        pendingCheckpointResetReplay = nil
        pendingAudioReset = nil
        activeSessionID = sessionID
        sendWindow = AudioSendWindow(sessionID: sessionID)
        currentRequestID = nil
        serverRejectionCode = nil
        checkpoint = nil
        coalescingTask?.cancel()
        coalescingTask = nil
        coalescedEvents.removeAll()
        sessionPaused = false
    }

    public func deactivateSession() async {
        checkpointRestoreState = nil
        activeCheckpointReplayEpoch = nil
        pendingCheckpointResetReplay = nil
        pendingAudioReset = nil
        activeSessionID = nil
        let oldWindow = sendWindow
        sendWindow = nil
        currentRequestID = nil
        checkpoint = nil
        coalescingTask?.cancel()
        coalescingTask = nil
        coalescedEvents.removeAll()
        sessionPaused = false
        await oldWindow?.clear()
    }

    public func send(_ command: ClientCommand) async throws {
        let generation = connectionGeneration
        switch command {
        case .resourceSnapshot, .resourceCloseBarrier:
            try ensureAuthenticatedTransportGeneration(generation)
        default:
            try ensureExternallySendableGeneration(generation)
        }
        try await sendTransportMessage(
            .text(codec.encode(command)),
            connectionGeneration: generation
        )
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
        do {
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
        } catch is CancellationError {
            if let pending = pendingSessionStart,
               pending.operationID == operationID,
               pending.acknowledged,
               pending.errorCodes.isEmpty,
               let command = try? ClientCommand.endSession(
                   sessionID: sessionID,
                   operationID: "cancel-start-\(UUID().uuidString.lowercased())"
               ) {
                let cleanup = Task { try? await self.send(command) }
                await cleanup.value
            }
            throw CancellationError()
        }
    }

    public func sendAudioFrame(_ frame: AudioFrame) async throws {
        guard let sendWindow else { throw WebSocketIPCClientError.sessionNotActive }
        let generation = connectionGeneration
        try ensureExternallySendableGeneration(generation)
        let permit = try await acquireBinarySendPermit()
        defer { releaseBinarySendPermit(permit) }
        try Task.checkCancellation()
        try ensureExternallySendableGeneration(generation)
        guard self.sendWindow === sendWindow else { throw CancellationError() }
        let frames = await sendWindow.enqueue(frame)
        try await sendBinaryFrames(
            frames,
            permit: permit,
            connectionGeneration: generation
        )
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
        try ensureCheckpointRestoreCanBegin()
        activateSession(sessionID)
        let token = CheckpointRestoreToken()
        checkpointRestoreEpochAvailable = false
        checkpointRestoreState = CheckpointRestoreState(
            token: token,
            meetingID: requested.meetingID,
            kind: .automatic(PendingResume(
                requested: requested,
                sessionID: sessionID,
                retainedFrames: retainedFrames
            )),
            phase: .pending
        )
        do {
            try await sendTransportMessage(
                .text(codec.encode(command)),
                connectionGeneration: connectionGeneration
            )
            return token
        } catch {
            await cancelCheckpointRestore(token)
            throw error
        }
    }

    @discardableResult
    public func resumeRecoveredMeeting(
        meetingID: String
    ) async throws -> CheckpointRestoreToken {
        try ensureCheckpointRestoreCanBegin()
        let token = CheckpointRestoreToken()
        checkpointRestoreEpochAvailable = false
        checkpointRestoreState = CheckpointRestoreState(
            token: token,
            meetingID: meetingID,
            kind: .recoveredMeeting,
            phase: .pending
        )
        do {
            let command = try ClientCommand.resumeRecoveredMeeting(meetingID: meetingID)
            try await sendTransportMessage(
                .text(codec.encode(command)),
                connectionGeneration: connectionGeneration
            )
            return token
        } catch {
            await cancelCheckpointRestore(token)
            throw error
        }
    }

    public func cancelCheckpointRestore(_ token: CheckpointRestoreToken) async {
        await failCheckpointRestore(token)
    }

    public func waitForCheckpointRestore(
        _ token: CheckpointRestoreToken,
        timeout: Duration = .milliseconds(750),
        pollInterval: Duration = .milliseconds(10)
    ) async throws {
        guard checkpointRestoreState?.token == token else {
            throw WebSocketIPCClientError.serverRejected(
                "checkpoint_restore_reconnect_required"
            )
        }
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: timeout)
        do {
            while clock.now < deadline {
                try Task.checkCancellation()
                guard let restore = checkpointRestoreState,
                      restore.token == token else {
                    throw WebSocketIPCClientError.serverRejected(
                        "checkpoint_restore_reconnect_required"
                    )
                }
                if restore.phase == .completed {
                    if checkpointRestoreState?.token == token {
                        checkpointRestoreState = nil
                    }
                    return
                }
                let remaining = clock.now.duration(to: deadline)
                guard remaining > .zero else { break }
                try await Task.sleep(for: min(pollInterval, remaining))
            }
            throw WebSocketIPCClientError.serverRejected("checkpoint_restore_timeout")
        } catch {
            await failCheckpointRestore(token)
            throw error
        }
    }

    public func requestAudioReset(
        reason: AudioResetReason,
        droppedAfterSequence: UInt64?,
        resumeFromSequence: UInt64
    ) async throws {
        guard let sessionID = activeSessionID, let window = sendWindow else {
            throw WebSocketIPCClientError.sessionNotActive
        }
        let generation = connectionGeneration
        try ensureExternallySendableGeneration(generation)
        guard pendingAudioReset == nil else {
            throw WebSocketIPCClientError.resetAlreadyPending
        }
        let permit = try await acquireBinarySendPermit()
        defer { releaseBinarySendPermit(permit) }
        try Task.checkCancellation()
        try ensureExternallySendableGeneration(generation)
        guard activeSessionID == sessionID,
              sendWindow === window else { throw CancellationError() }
        guard pendingAudioReset == nil else {
            throw WebSocketIPCClientError.resetAlreadyPending
        }
        let resetID = UUID().uuidString
        let reset = PendingAudioReset(
            ownerID: UUID(),
            resetID: resetID,
            sessionID: sessionID,
            resumeFromSequence: resumeFromSequence,
            connectionGeneration: generation,
            window: window
        )
        pendingAudioReset = reset
        activeAudioResetCount += 1
        defer { activeAudioResetCount -= 1 }
        await window.beginReset(resetID: resetID, resumeFromSequence: resumeFromSequence)
        do {
            guard generation == connectionGeneration,
                  activeSessionID == sessionID,
                  sendWindow === window,
                  isPendingAudioReset(reset) else {
                throw CancellationError()
            }
            try ensureExternallySendableGeneration(generation)
            let command = ClientCommand.resetAudioStream(
                resetID: resetID,
                sessionID: sessionID,
                droppedAfterSequence: droppedAfterSequence,
                resumeFromSequence: resumeFromSequence,
                reason: reason
            )
            try await sendTransportMessage(
                .text(codec.encode(command)),
                connectionGeneration: generation
            )
        } catch {
            if let interruptedReset = takePendingAudioReset(matching: reset) {
                await cancelAudioReset(interruptedReset)
            }
            if generation == connectionGeneration,
               activeSessionID == sessionID,
               sendWindow === window,
               state != .recovering {
                await requestRecovery(.transportClosed)
            }
            throw error
        }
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
        let generation = connectionGeneration
        let heartbeatID = UUID().uuidString
        outstandingHeartbeats.insert(heartbeatID)
        do {
            try await send(.heartbeat(
                heartbeatID: heartbeatID,
                clientMonotonicNanos: nowNanos
            ))
        } catch {
            outstandingHeartbeats.remove(heartbeatID)
            return
        }
        guard generation == connectionGeneration else {
            outstandingHeartbeats.remove(heartbeatID)
            return
        }
        if outstandingHeartbeats.count >= 3, !heartbeatRecoveryRequested {
            heartbeatRecoveryRequested = true
            await requestRecovery(.heartbeatTimeout)
        }
    }

    public func handleIncoming(_ message: WebSocketTransportMessage) async {
        await handleIncoming(
            message,
            connectionGeneration: connectionGeneration
        )
    }

    private func handleIncoming(
        _ message: WebSocketTransportMessage,
        connectionGeneration generation: UInt64
    ) async {
        guard !Task.isCancelled,
              generation == connectionGeneration else { return }
        switch message {
        case .binary:
            await requestRecovery(.protocolViolation)
        case let .text(value):
            do {
                try await handle(codec.decodeServerEvent(value))
            } catch is CancellationError {
                return
            } catch {
                guard generation == connectionGeneration else { return }
                await requestRecovery(.protocolViolation)
            }
        }
    }

    public func close() async {
        let closeOperationID = UUID()
        closeOperations.insert(closeOperationID)
        defer { closeOperations.remove(closeOperationID) }
        connectionGeneration &+= 1
        transportGeneration = nil
        configuredTransportGeneration = nil
        externallySendableGeneration = nil
        receiveTask?.cancel()
        receiveTask = nil
        pendingSessionStart = nil
        await deactivateSession()
        checkpointRestoreEpochAvailable = false
        await closeTransport()
        transportMayBeOpen = false
        state = .disconnected
        outstandingHeartbeats.removeAll()
        heartbeatRecoveryRequested = false
        serverRejectionCode = nil
    }

    public func currentResourceQueueDepth() async -> Int {
        let audioDepth = await sendWindow?.currentDepth ?? 0
        let resetDepth = pendingAudioReset == nil ? 0 : 1
        let resumeDepth: Int
        if case let .automatic(pending)? = checkpointRestoreState?.kind {
            resumeDepth = pending.retainedFrames.count
        } else {
            resumeDepth = 0
        }
        return audioDepth + coalescedEvents.count + outstandingHeartbeats.count
            + resetDepth + resumeDepth
    }

    private func receiveLoop(connectionGeneration generation: UInt64) async {
        while !Task.isCancelled {
            do {
                let message = try await transport.receive()
                guard !Task.isCancelled,
                      generation == connectionGeneration else { return }
                await handleIncoming(
                    message,
                    connectionGeneration: generation
                )
            } catch {
                guard !Task.isCancelled else { return }
                guard generation == connectionGeneration else { return }
                guard state != .recovering else { return }
                await requestRecovery(.transportClosed)
                return
            }
        }
    }

    private func requestRecovery(_ reason: IPCRecoveryReason) async {
        guard state != .recovering else { return }
        let generation = connectionGeneration
        let interruptedReset = takePendingAudioReset()
        checkpointRestoreState = nil
        checkpointRestoreEpochAvailable = false
        activeCheckpointReplayEpoch = nil
        pendingCheckpointResetReplay = nil
        let suppressRecoveryHandler = pendingSessionStart != nil
        pendingSessionStart?.transportLost = true
        state = .recovering
        transportGeneration = nil
        configuredTransportGeneration = nil
        externallySendableGeneration = nil
        if let interruptedReset {
            await cancelAudioReset(interruptedReset)
            guard generation == connectionGeneration else { return }
        }
        await closeTransport()
        guard generation == connectionGeneration else { return }
        transportMayBeOpen = false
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
                let generation = connectionGeneration
                let permit = try await acquireBinarySendPermit()
                defer { releaseBinarySendPermit(permit) }
                try Task.checkCancellation()
                try ensureConnectionGeneration(generation)
                guard self.sendWindow === sendWindow else {
                    throw CancellationError()
                }
                try await sendBinaryFrames(
                    await sendWindow.acknowledge(value.acknowledged),
                    permit: permit,
                    connectionGeneration: generation
                )
            }
        case let .audioResetAck(value):
            if let pending = pendingCheckpointResetReplay {
                guard let reset = pendingAudioReset,
                      value.resetID == pending.resetID,
                      value.sessionID == pending.sessionID,
                      value.resumeFromSequence == pending.resumeFromSequence,
                      reset.resetID == pending.resetID,
                      reset.sessionID == pending.sessionID,
                      reset.resumeFromSequence == pending.resumeFromSequence,
                      reset.connectionGeneration == pending.epoch.connectionGeneration,
                      reset.connectionGeneration == connectionGeneration,
                      reset.window === sendWindow else {
                    return
                }
                try beginCheckpointReplay(pending.epoch)
                defer { endCheckpointReplay(pending.epoch) }
                activeAudioResetCount += 1
                defer { activeAudioResetCount -= 1 }
                do {
                    let permit = try await acquireBinarySendPermit()
                    defer { releaseBinarySendPermit(permit) }
                    try Task.checkCancellation()
                    try ensureCheckpointReplay(pending.epoch)
                    guard isPendingAudioReset(reset),
                          pendingCheckpointResetReplay?.resetID == pending.resetID,
                          reset.window === sendWindow else {
                        throw CancellationError()
                    }
                    guard let frames = await reset.window.completeReset(
                        resetID: value.resetID,
                        sessionID: value.sessionID,
                        resumeFromSequence: value.resumeFromSequence
                    ) else {
                        throw WebSocketIPCClientError.serverRejected(
                            "audio_reset_state_mismatch"
                        )
                    }
                    if let audioResetBatchPreparedHookForTesting {
                        await audioResetBatchPreparedHookForTesting()
                    }
                    try ensureCheckpointReplay(pending.epoch)
                    guard takePendingAudioReset(matching: reset) != nil else {
                        throw CancellationError()
                    }
                    pendingCheckpointResetReplay = nil
                    try await sendBinaryFrames(
                        frames,
                        permit: permit,
                        checkpointReplayEpoch: pending.epoch
                    )
                    try await completeCheckpointRestore(
                        pending.restored,
                        epoch: pending.epoch
                    )
                } catch {
                    await failCheckpointRestore(pending.epoch.token)
                    throw error
                }
                return
            }
            guard let reset = pendingAudioReset,
                  value.resetID == reset.resetID,
                  value.sessionID == reset.sessionID,
                  value.resumeFromSequence == reset.resumeFromSequence,
                  reset.connectionGeneration == connectionGeneration,
                  reset.sessionID == activeSessionID,
                  reset.window === sendWindow else { return }
            activeAudioResetCount += 1
            defer { activeAudioResetCount -= 1 }
            let permit = try await acquireBinarySendPermit()
            defer { releaseBinarySendPermit(permit) }
            try Task.checkCancellation()
            try ensureConnectionGeneration(reset.connectionGeneration)
            guard reset.connectionGeneration == connectionGeneration,
                  reset.sessionID == activeSessionID,
                  reset.window === sendWindow,
                  isPendingAudioReset(reset) else {
                throw CancellationError()
            }
            guard let frames = await reset.window.completeReset(
                resetID: value.resetID,
                sessionID: value.sessionID,
                resumeFromSequence: value.resumeFromSequence
            ) else {
                throw WebSocketIPCClientError.serverRejected(
                    "audio_reset_state_mismatch"
                )
            }
            if let audioResetBatchPreparedHookForTesting {
                await audioResetBatchPreparedHookForTesting()
            }
            try ensureConnectionGeneration(reset.connectionGeneration)
            guard takePendingAudioReset(matching: reset) != nil else {
                throw CancellationError()
            }
            try await sendBinaryFrames(
                frames,
                permit: permit,
                connectionGeneration: reset.connectionGeneration
            )
        case let .checkpoint(value):
            if checkpoint.map({ value.ledgerGeneration >= $0.ledgerGeneration }) ?? true {
                checkpoint = value
            }
        case let .checkpointRestored(value):
            guard let restore = checkpointRestoreState,
                  restore.phase == .pending,
                  restore.meetingID == value.meetingID else { return }
            switch restore.kind {
            case let .automatic(pendingResume):
                guard value.ledgerGeneration >= pendingResume.requested.ledgerGeneration else {
                    return
                }
            case .recoveredMeeting:
                break
            }
            let generation = connectionGeneration
            checkpointRestoreState?.phase = .processing
            let epoch = CheckpointReplayEpoch(
                token: restore.token,
                connectionGeneration: generation
            )
            try beginCheckpointReplay(epoch)
            defer { endCheckpointReplay(epoch) }
            do {
                if case let .automatic(pendingResume) = restore.kind {
                    let waitsForResetAck = try await replayAfterRestore(
                        pendingResume,
                        restored: value,
                        epoch: epoch
                    )
                    if waitsForResetAck { return }
                }
                try await completeCheckpointRestore(value, epoch: epoch)
            } catch {
                await failCheckpointRestore(restore.token)
                throw error
            }
            return
        case let .error(value):
            let interruptedReset = takePendingAudioReset()
            checkpointRestoreState = nil
            activeCheckpointReplayEpoch = nil
            pendingCheckpointResetReplay = nil
            if let interruptedReset {
                await cancelAudioReset(interruptedReset)
                guard interruptedReset.connectionGeneration == connectionGeneration else {
                    return
                }
                await requestRecovery(.transportClosed)
                guard interruptedReset.connectionGeneration == connectionGeneration else {
                    return
                }
            }
            if pendingSessionStart != nil {
                pendingSessionStart?.errorCodes.append(value.code)
                if value.code == "knowledge_index_not_ready" { return }
            }
            serverRejectionCode = value.code
        case let .transcriptPartial(value):
            guard value.sessionID == activeSessionID else { return }
            if value.channel == .remote, value.shouldInterruptCurrentRequest {
                invalidateCurrentRequest()
            }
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
            let key = "suggestion:\(value.requestID)"
            if value.generationOrigin != .cloudStreaming,
               case let .suggestionDelta(pending)? = coalescedEvents[key],
               pending.generationOrigin == .cloudStreaming {
                coalescedEvents[key] = nil
                await eventSink(.suggestionDelta(pending))
            }
            coalesce(event, key: key)
            return
        case let .suggestionFinal(value):
            guard value.sessionID == activeSessionID,
                  value.requestID == currentRequestID else { return }
            if let pendingDelta = coalescedEvents.removeValue(
                forKey: "suggestion:\(value.requestID)"
            ) {
                await eventSink(pendingDelta)
            }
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

    private func isPendingAudioReset(_ reset: PendingAudioReset) -> Bool {
        pendingAudioReset?.ownerID == reset.ownerID
    }

    private func takePendingAudioReset() -> PendingAudioReset? {
        defer { pendingAudioReset = nil }
        return pendingAudioReset
    }

    private func takePendingAudioReset(
        matching reset: PendingAudioReset
    ) -> PendingAudioReset? {
        guard isPendingAudioReset(reset) else { return nil }
        return takePendingAudioReset()
    }

    private func cancelAudioReset(_ reset: PendingAudioReset) async {
        await reset.window.cancelReset(resetID: reset.resetID)
    }

    private func ensureCheckpointRestoreCanBegin() throws {
        guard checkpointRestoreState == nil else {
            throw WebSocketIPCClientError.serverRejected(
                "checkpoint_restore_in_progress"
            )
        }
        guard checkpointRestoreEpochAvailable else {
            throw WebSocketIPCClientError.serverRejected(
                "checkpoint_restore_reconnect_required"
            )
        }
        guard configuredTransportGeneration == connectionGeneration,
              transportGeneration == connectionGeneration else {
            throw WebSocketIPCClientError.serverRejected(
                "checkpoint_restore_configuration_required"
            )
        }
    }

    private func failCheckpointRestore(_ token: CheckpointRestoreToken) async {
        guard checkpointRestoreState?.token == token else { return }
        checkpointRestoreState = nil
        var interruptedReset: PendingAudioReset?
        if let pending = pendingCheckpointResetReplay,
           pending.epoch.token == token {
            pendingCheckpointResetReplay = nil
            if let reset = pendingAudioReset,
               reset.resetID == pending.resetID,
               reset.sessionID == pending.sessionID,
               reset.resumeFromSequence == pending.resumeFromSequence,
               reset.connectionGeneration == pending.epoch.connectionGeneration {
                interruptedReset = takePendingAudioReset(matching: reset)
            }
        }
        if activeCheckpointReplayEpoch?.token == token {
            activeCheckpointReplayEpoch = nil
        }
        if let interruptedReset {
            await cancelAudioReset(interruptedReset)
        }
    }

    private func beginCheckpointReplay(_ epoch: CheckpointReplayEpoch) throws {
        guard !checkpointRestoreProcessing,
              checkpointRestoreState?.token == epoch.token,
              checkpointRestoreState?.phase == .processing,
              epoch.connectionGeneration == connectionGeneration else {
            throw CancellationError()
        }
        activeCheckpointReplayEpoch = epoch
        checkpointRestoreProcessing = true
    }

    private func endCheckpointReplay(_ epoch: CheckpointReplayEpoch) {
        if activeCheckpointReplayEpoch == epoch {
            activeCheckpointReplayEpoch = nil
        }
        checkpointRestoreProcessing = false
    }

    private func ensureCheckpointReplay(_ epoch: CheckpointReplayEpoch) throws {
        try Task.checkCancellation()
        guard epoch.connectionGeneration == connectionGeneration,
              activeCheckpointReplayEpoch == epoch,
              checkpointRestoreState?.token == epoch.token,
              checkpointRestoreState?.phase == .processing else {
            throw CancellationError()
        }
    }

    private func ensureConnectionGeneration(_ generation: UInt64) throws {
        try Task.checkCancellation()
        guard generation == connectionGeneration,
              generation == transportGeneration else {
            throw CancellationError()
        }
    }

    private func ensureAuthenticatedTransportGeneration(_ generation: UInt64) throws {
        try ensureConnectionGeneration(generation)
        switch state {
        case .authenticated, .configured:
            return
        case .disconnected, .connecting, .recovering:
            throw CancellationError()
        }
    }

    private func ensureExternallySendableGeneration(_ generation: UInt64) throws {
        try Task.checkCancellation()
        guard generation == connectionGeneration,
              generation == transportGeneration,
              generation == externallySendableGeneration else {
            throw CancellationError()
        }
    }

    private func completeCheckpointRestore(
        _ restored: CheckpointMessage,
        epoch: CheckpointReplayEpoch
    ) async throws {
        try ensureCheckpointReplay(epoch)
        await eventSink(.checkpointRestored(restored))
        try ensureCheckpointReplay(epoch)
        checkpoint = restored
        checkpointRestoreState?.phase = .completed
        if case .configured = state {
            externallySendableGeneration = epoch.connectionGeneration
        }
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

    private func sendBinaryFrames(
        _ frames: [AudioFrame],
        permit: BinarySendPermit,
        checkpointReplayEpoch: CheckpointReplayEpoch? = nil,
        connectionGeneration generation: UInt64? = nil
    ) async throws {
        guard !frames.isEmpty else { return }
        try ensureBinarySendPermit(permit)
        try Task.checkCancellation()
        for frame in frames {
            try ensureBinarySendPermit(permit)
            if let checkpointReplayEpoch {
                try ensureCheckpointReplay(checkpointReplayEpoch)
            } else if let generation {
                try ensureConnectionGeneration(generation)
            }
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
            let expectedGeneration = checkpointReplayEpoch?.connectionGeneration
                ?? generation
                ?? connectionGeneration
            try await sendTransportMessage(
                .binary(message),
                connectionGeneration: expectedGeneration
            )
        }
    }

    private func acquireBinarySendPermit() async throws -> BinarySendPermit {
        try Task.checkCancellation()
        let permit = BinarySendPermit(id: UUID())
        guard activeBinarySendPermit != nil else {
            activeBinarySendPermit = permit
            return permit
        }
        return try await withTaskCancellationHandler {
            try await waitForBinarySendPermit(permit)
        } onCancel: {
            Task { await self.cancelBinarySendPermitWaiter(permit) }
        }
    }

    private func waitForBinarySendPermit(
        _ permit: BinarySendPermit
    ) async throws -> BinarySendPermit {
        try Task.checkCancellation()
        return try await withCheckedThrowingContinuation { continuation in
            if Task.isCancelled {
                continuation.resume(throwing: CancellationError())
                return
            }
            binarySendPermitWaiters.append(BinarySendPermitWaiter(
                permit: permit,
                continuation: continuation
            ))
        }
    }

    private func cancelBinarySendPermitWaiter(_ permit: BinarySendPermit) {
        guard let index = binarySendPermitWaiters.firstIndex(where: {
            $0.permit == permit
        }) else { return }
        let waiter = binarySendPermitWaiters.remove(at: index)
        waiter.continuation.resume(throwing: CancellationError())
    }

    private func releaseBinarySendPermit(_ permit: BinarySendPermit) {
        guard activeBinarySendPermit == permit else { return }
        guard !binarySendPermitWaiters.isEmpty else {
            activeBinarySendPermit = nil
            return
        }
        let next = binarySendPermitWaiters.removeFirst()
        activeBinarySendPermit = next.permit
        next.continuation.resume(returning: next.permit)
    }

    private func ensureBinarySendPermit(_ permit: BinarySendPermit) throws {
        guard activeBinarySendPermit == permit else { throw CancellationError() }
    }

    private func sendTransportMessage(
        _ message: WebSocketTransportMessage,
        connectionGeneration generation: UInt64
    ) async throws {
        try ensureConnectionGeneration(generation)
        activeTransportSendCount += 1
        transportMayBeOpen = true
        defer { activeTransportSendCount -= 1 }
        try await transport.send(message)
        try ensureConnectionGeneration(generation)
    }

    private func closeTransport() async {
        activeTransportCloseCount += 1
        defer { activeTransportCloseCount -= 1 }
        await transport.close()
    }

    private func cleanUpTransportConnect(_ owner: TransportConnectOwner) async {
        guard activeTransportConnectOwner == owner else { return }
        transportGeneration = nil
        configuredTransportGeneration = nil
        externallySendableGeneration = nil
        transportMayBeOpen = true
        await closeTransport()
        guard activeTransportConnectOwner == owner else { return }
        transportMayBeOpen = false
        activeTransportConnectOwner = nil
    }

    private func replayAfterRestore(
        _ pending: PendingResume,
        restored: CheckpointMessage,
        epoch: CheckpointReplayEpoch
    ) async throws -> Bool {
        try ensureCheckpointReplay(epoch)
        guard let sendWindow else { throw WebSocketIPCClientError.sessionNotActive }
        let plan = AudioSendWindow.makeReplayPlan(
            sessionID: pending.sessionID,
            retainedFrames: pending.retainedFrames,
            lastAudioAck: restored.lastAudioAck,
            latestSilence: restored.latestSilence,
            lastSuggestion: restored.lastSuggestion
        )
        let permit = try await acquireBinarySendPermit()
        defer { releaseBinarySendPermit(permit) }
        try Task.checkCancellation()
        try ensureCheckpointReplay(epoch)
        guard self.sendWindow === sendWindow else { throw CancellationError() }
        if plan.requiresReset, let resume = plan.resumeFromSequence {
            guard pendingAudioReset == nil else {
                throw WebSocketIPCClientError.resetAlreadyPending
            }
            let resetID = UUID().uuidString
            let reset = PendingAudioReset(
                ownerID: UUID(),
                resetID: resetID,
                sessionID: pending.sessionID,
                resumeFromSequence: resume,
                connectionGeneration: epoch.connectionGeneration,
                window: sendWindow
            )
            pendingAudioReset = reset
            pendingCheckpointResetReplay = PendingCheckpointResetReplay(
                resetID: resetID,
                sessionID: pending.sessionID,
                resumeFromSequence: resume,
                epoch: epoch,
                restored: restored
            )
            await sendWindow.beginReset(resetID: resetID, resumeFromSequence: resume)
            if let checkpointResetPreparationHookForTesting {
                await checkpointResetPreparationHookForTesting()
            }
            for frame in plan.frames {
                try ensureCheckpointReplay(epoch)
                guard isPendingAudioReset(reset) else { throw CancellationError() }
                _ = await sendWindow.enqueue(frame)
            }
            try ensureCheckpointReplay(epoch)
            guard isPendingAudioReset(reset) else { throw CancellationError() }
            try ensureCheckpointReplay(epoch)
            try await sendTransportMessage(.text(codec.encode(.resetAudioStream(
                resetID: resetID,
                sessionID: pending.sessionID,
                droppedAfterSequence: restored.lastAudioAck?.sequence,
                resumeFromSequence: resume,
                reason: .replayOverflow
            ))), connectionGeneration: epoch.connectionGeneration)
            try ensureCheckpointReplay(epoch)
            return true
        }
        for frame in plan.frames {
            try await sendBinaryFrames(
                await sendWindow.enqueue(frame),
                permit: permit,
                checkpointReplayEpoch: epoch
            )
        }
        return false
    }
}
