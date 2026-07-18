import Foundation

public struct ServiceEndpoint: Sendable, Equatable {
    public let url: URL
    public let sessionToken: Data
    public let launchMode: ServiceLaunchMode
    public let runtimeValidationStatus: RuntimeValidationStatus

    public init(
        url: URL,
        sessionToken: Data,
        launchMode: ServiceLaunchMode,
        runtimeValidationStatus: RuntimeValidationStatus
    ) {
        self.url = url
        self.sessionToken = sessionToken
        self.launchMode = launchMode
        self.runtimeValidationStatus = runtimeValidationStatus
    }
}

public enum ServiceState: Sendable, Equatable {
    case stopped
    case starting
    case ready(port: UInt16)
    case recovering(attempt: Int)
    case needsUserAction(String)
}

public enum ServiceSupervisorError: Error, Sendable, Equatable {
    case readyTimeout
    case runtimeValidationStatusMismatch
    case automaticRecoveryExhausted
}

public protocol ServiceSupervising: Sendable {
    func start() async throws -> ServiceEndpoint
    func recover() async throws -> ServiceEndpoint
    func stop() async
    func states() -> AsyncStream<ServiceState>
}

public actor CopilotServiceSupervisor: ServiceSupervising {
    private let launchSpec: ServiceLaunchSpec
    private let launcher: any ProcessLaunching
    private let credentialProvider: @Sendable () throws -> ProviderCredential?
    private let readyTimeout: Duration
    private let sleep: @Sendable (Duration) async -> Void
    private let now: @Sendable () -> TimeInterval
    private var policy = RestartPolicy()
    private var process: (any LaunchedService)?
    private var monitorTask: Task<Void, Never>?
    private var continuations: [UUID: AsyncStream<ServiceState>.Continuation] = [:]
    private var stopping = false
    private var readyAt: TimeInterval?
    private var processGeneration: UInt64 = 0
    private var currentEndpoint: ServiceEndpoint?

    public private(set) var currentState: ServiceState = .stopped

    public init(
        launchSpec: ServiceLaunchSpec,
        launcher: any ProcessLaunching = ProcessLauncher(),
        credentialProvider: @escaping @Sendable () throws -> ProviderCredential? = { nil },
        readyTimeout: Duration = .seconds(10),
        sleep: @escaping @Sendable (Duration) async -> Void = { duration in
            try? await Task.sleep(for: duration)
        },
        now: @escaping @Sendable () -> TimeInterval = { Date().timeIntervalSince1970 }
    ) {
        self.launchSpec = launchSpec
        self.launcher = launcher
        self.credentialProvider = credentialProvider
        self.readyTimeout = readyTimeout
        self.sleep = sleep
        self.now = now
    }

    public nonisolated func states() -> AsyncStream<ServiceState> {
        let id = UUID()
        return AsyncStream { continuation in
            Task { await self.addContinuation(continuation, id: id) }
            continuation.onTermination = { [weak self] _ in
                Task { await self?.removeContinuation(id) }
            }
        }
    }

    public func start() async throws -> ServiceEndpoint {
        if let currentEndpoint, case .ready = currentState {
            return currentEndpoint
        }
        if case .needsUserAction = currentState {
            throw ServiceSupervisorError.automaticRecoveryExhausted
        }
        stopping = false
        var attempt = 0
        while true {
            attempt += 1
            transition(attempt == 1 ? .starting : .recovering(attempt: attempt))
            var credential = try credentialProvider()
            let launched: any LaunchedService
            do {
                launched = try launcher.launch(spec: launchSpec, credential: &credential)
                process = launched
                let ready = try await readyLine(from: launched)
                guard ready.runtimeValidationStatus
                        == launchSpec.expectedRuntimeValidationStatus else {
                    throw ServiceSupervisorError.runtimeValidationStatusMismatch
                }
                let endpoint = ServiceEndpoint(
                    url: URL(string: "ws://127.0.0.1:\(ready.port)")!,
                    sessionToken: launched.sessionToken,
                    launchMode: launchSpec.mode,
                    runtimeValidationStatus: ready.runtimeValidationStatus
                )
                processGeneration &+= 1
                let generation = processGeneration
                currentEndpoint = endpoint
                transition(.ready(port: ready.port))
                readyAt = now()
                monitor(launched, generation: generation)
                return endpoint
            } catch {
                let timedOut = (error as? ServiceSupervisorError) == .readyTimeout
                if !timedOut { process?.terminate() }
                process = nil
                currentEndpoint = nil
                guard !stopping else { throw error }
                switch policy.recordFailure(at: now()) {
                case let .restart(delay):
                    transition(.recovering(attempt: attempt))
                    await sleep(delay)
                    guard !stopping else { throw error }
                case .stopAndRequireUser:
                    transition(.needsUserAction("service_start_failed"))
                    throw ServiceSupervisorError.automaticRecoveryExhausted
                }
            }
        }
    }

    public func stop() async {
        stopping = true
        monitorTask?.cancel()
        monitorTask = nil
        process?.terminate()
        process = nil
        processGeneration &+= 1
        currentEndpoint = nil
        readyAt = nil
        policy.reset()
        transition(.stopped)
    }

    public func recover() async throws -> ServiceEndpoint {
        if let readyAt, now() - readyAt >= 60 {
            policy.recordStable(at: now())
        }
        monitorTask?.cancel()
        monitorTask = nil
        processGeneration &+= 1
        process?.terminate()
        process = nil
        currentEndpoint = nil
        readyAt = nil
        switch policy.recordFailure(at: now()) {
        case let .restart(delay):
            transition(.recovering(attempt: policy.failureCount))
            await sleep(delay)
            guard !stopping else { throw ServiceSupervisorError.automaticRecoveryExhausted }
            return try await start()
        case .stopAndRequireUser:
            transition(.needsUserAction("service_recovery_exhausted"))
            throw ServiceSupervisorError.automaticRecoveryExhausted
        }
    }

    private func readyLine(from process: any LaunchedService) async throws -> ServiceReadyLine {
        var racers: [Task<Void, Never>] = []
        defer { racers.forEach { $0.cancel() } }
        let line: String = try await withCheckedThrowingContinuation { continuation in
            let gate = ReadyLineContinuation(continuation)
            racers.append(Task {
                do {
                    gate.resume(returning: try await process.readReadyLine(maxBytes: 4_096))
                } catch {
                    gate.resume(throwing: error)
                }
            })
            racers.append(Task { [readyTimeout] in
                do {
                    try await Task.sleep(for: readyTimeout)
                    guard !Task.isCancelled else { return }
                    process.terminate()
                    gate.resume(throwing: ServiceSupervisorError.readyTimeout)
                } catch {
                    return
                }
            })
        }
        return try ReadyLineParser.parse(line)
    }

    private func monitor(_ launched: any LaunchedService, generation: UInt64) {
        monitorTask?.cancel()
        monitorTask = Task { [weak self] in
            _ = await launched.waitForExit()
            await self?.processExited(generation: generation)
        }
    }

    private func processExited(generation: UInt64) async {
        guard !stopping, process != nil, generation == processGeneration else { return }
        if let readyAt, now() - readyAt >= 60 {
            policy.recordStable(at: now())
        }
        process = nil
        currentEndpoint = nil
        readyAt = nil
        monitorTask = nil
        switch policy.recordFailure(at: now()) {
        case let .restart(delay):
            transition(.recovering(attempt: policy.failureCount))
            await sleep(delay)
            guard !stopping, generation == processGeneration else { return }
            _ = try? await start()
        case .stopAndRequireUser:
            transition(.needsUserAction("service_exited_repeatedly"))
        }
    }

    private func transition(_ state: ServiceState) {
        currentState = state
        for continuation in continuations.values { continuation.yield(state) }
    }

    private func removeContinuation(_ id: UUID) {
        continuations[id] = nil
    }

    private func addContinuation(
        _ continuation: AsyncStream<ServiceState>.Continuation,
        id: UUID
    ) {
        continuations[id] = continuation
        continuation.yield(currentState)
    }
}

private final class ReadyLineContinuation: @unchecked Sendable {
    private let lock = NSLock()
    private var continuation: CheckedContinuation<String, any Error>?

    init(_ continuation: CheckedContinuation<String, any Error>) {
        self.continuation = continuation
    }

    func resume(returning value: String) {
        take()?.resume(returning: value)
    }

    func resume(throwing error: any Error) {
        take()?.resume(throwing: error)
    }

    private func take() -> CheckedContinuation<String, any Error>? {
        lock.lock()
        defer { lock.unlock() }
        let current = continuation
        continuation = nil
        return current
    }
}
