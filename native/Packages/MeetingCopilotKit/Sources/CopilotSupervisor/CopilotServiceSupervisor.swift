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
    case serviceProcessIdentityInvalid
    case automaticRecoveryExhausted
}

public struct ServiceProcessIdentity: Sendable, Equatable {
    public let processIdentifier: Int32
    public let launcherProcessIdentifier: Int32
    public let processGeneration: UInt64
    public let launchInvocationCount: Int

    public init(
        processIdentifier: Int32,
        launcherProcessIdentifier: Int32,
        processGeneration: UInt64,
        launchInvocationCount: Int
    ) {
        self.processIdentifier = processIdentifier
        self.launcherProcessIdentifier = launcherProcessIdentifier
        self.processGeneration = processGeneration
        self.launchInvocationCount = launchInvocationCount
    }
}

public protocol ServiceSupervising: Sendable {
    func start() async throws -> ServiceEndpoint
    func recover() async throws -> ServiceEndpoint
    @discardableResult func stop() async -> Bool
    func states() -> AsyncStream<ServiceState>
}

public actor CopilotServiceSupervisor: ServiceSupervising {
    private let launchSpec: ServiceLaunchSpec
    private let launcher: any ProcessLaunching
    private let processController: any ServiceProcessControlling
    private let credentialProvider: @Sendable () throws -> ProviderCredential?
    private let readyTimeout: Duration
    private let terminationTimeout: Duration
    private let killTimeout: Duration
    private let sleep: @Sendable (Duration) async -> Void
    private let now: @Sendable () -> TimeInterval
    private var policy = RestartPolicy()
    private var process: (any LaunchedService)?
    private var startTask: Task<ServiceEndpoint, any Error>?
    private var recoveryTask: Task<ServiceEndpoint, any Error>?
    private var stopTask: Task<Bool, Never>?
    private var serviceProcessIdentifier: Int32?
    private var monitorTask: Task<Void, Never>?
    private var continuations: [UUID: AsyncStream<ServiceState>.Continuation] = [:]
    private var stopping = false
    private var launchCleanupUnattested = false
    private var readyAt: TimeInterval?
    private var processGeneration: UInt64 = 0
    private var launchInvocationCount = 0
    private var currentEndpoint: ServiceEndpoint?

    public private(set) var currentState: ServiceState = .stopped

    public init(
        launchSpec: ServiceLaunchSpec,
        launcher: any ProcessLaunching = ProcessLauncher(),
        processController: any ServiceProcessControlling = DarwinServiceProcessController(),
        credentialProvider: @escaping @Sendable () throws -> ProviderCredential? = { nil },
        readyTimeout: Duration = .seconds(10),
        terminationTimeout: Duration = .seconds(1),
        killTimeout: Duration = .seconds(1),
        sleep: @escaping @Sendable (Duration) async -> Void = { duration in
            try? await Task.sleep(for: duration)
        },
        now: @escaping @Sendable () -> TimeInterval = { Date().timeIntervalSince1970 }
    ) {
        precondition(terminationTimeout > .zero && killTimeout > .zero)
        self.launchSpec = launchSpec
        self.launcher = launcher
        self.processController = processController
        self.credentialProvider = credentialProvider
        self.readyTimeout = readyTimeout
        self.terminationTimeout = terminationTimeout
        self.killTimeout = killTimeout
        self.sleep = sleep
        self.now = now
    }

    public nonisolated func states() -> AsyncStream<ServiceState> {
        let id = UUID()
        return AsyncStream { continuation in
            let registration = Task { [weak self] in
                guard let self else { return }
                await self.addContinuation(continuation, id: id)
            }
            continuation.onTermination = { [weak self] _ in
                Task {
                    await registration.value
                    await self?.removeContinuation(id)
                }
            }
        }
    }

    public func start() async throws -> ServiceEndpoint {
        if let stopTask {
            guard await stopTask.value else {
                throw ServiceSupervisorError.automaticRecoveryExhausted
            }
        }
        if let recoveryTask {
            return try await recoveryTask.value
        }
        if let currentEndpoint, case .ready = currentState {
            return currentEndpoint
        }
        if case .needsUserAction = currentState {
            throw ServiceSupervisorError.automaticRecoveryExhausted
        }
        if let startTask {
            return try await startTask.value
        }
        let task = Task {
            defer { self.startTask = nil }
            return try await self.startUntilReady()
        }
        startTask = task
        return try await task.value
    }

    private func startUntilReady() async throws -> ServiceEndpoint {
        stopping = false
        var attempt = 0
        while true {
            attempt += 1
            transition(attempt == 1 ? .starting : .recovering(attempt: attempt))
            var credential = try credentialProvider()
            var validatedServiceProcessIdentifier: Int32?
            var launchedProcess: (any LaunchedService)?
            do {
                launchInvocationCount += 1
                let launched = try launcher.launch(spec: launchSpec, credential: &credential)
                launchedProcess = launched
                process = launched
                let ready = try await readyLine(from: launched)
                guard !stopping,
                      process?.processIdentifier == launched.processIdentifier else {
                    throw CancellationError()
                }
                guard processController.isLiveSameProcessOrDescendant(
                    ready.serviceProcessIdentifier,
                    of: launched.processIdentifier
                ) else {
                    throw ServiceSupervisorError.serviceProcessIdentityInvalid
                }
                validatedServiceProcessIdentifier = ready.serviceProcessIdentifier
                serviceProcessIdentifier = ready.serviceProcessIdentifier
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
                currentEndpoint = nil
                readyAt = nil
                if let launcherError = error as? ProcessLauncherError,
                   launcherError == .processCleanupFailed
                    || launcherError == .processGroupSetupFailed {
                    launchCleanupUnattested = true
                    transition(.needsUserAction("launcher_cleanup_unattested"))
                    throw ServiceSupervisorError.automaticRecoveryExhausted
                }
                if let failedProcess = launchedProcess {
                    let cleanupAttested = await stopProcessTree(
                        failedProcess,
                        serviceProcessIdentifier: validatedServiceProcessIdentifier
                    )
                    guard cleanupAttested else {
                        transition(.needsUserAction("service_cleanup_failed"))
                        throw ServiceSupervisorError.automaticRecoveryExhausted
                    }
                    releaseProcessIfCurrent(failedProcess)
                }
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

    public func currentProcessIdentity() -> ServiceProcessIdentity? {
        guard let process, let serviceProcessIdentifier,
              currentEndpoint != nil, case .ready = currentState,
              process.processIdentifier > 0, processGeneration > 0,
              launchInvocationCount > 0,
              processController.isLiveSameProcessOrDescendant(
                  serviceProcessIdentifier,
                  of: process.processIdentifier
              ) else {
            return nil
        }
        return ServiceProcessIdentity(
            processIdentifier: serviceProcessIdentifier,
            launcherProcessIdentifier: process.processIdentifier,
            processGeneration: processGeneration,
            launchInvocationCount: launchInvocationCount
        )
    }

    @discardableResult
    public func stop() async -> Bool {
        await stopAndAttestExit()
    }

    public func stopAndAttestExit() async -> Bool {
        if let stopTask {
            return await stopTask.value
        }
        stopping = true
        let activeStart = startTask
        let activeRecovery = recoveryTask
        activeStart?.cancel()
        activeRecovery?.cancel()
        let task = Task {
            let result = await self.stopUntilAttested(
                activeStart: activeStart,
                activeRecovery: activeRecovery
            )
            self.stopTask = nil
            return result
        }
        stopTask = task
        return await task.value
    }

    private func stopUntilAttested(
        activeStart: Task<ServiceEndpoint, any Error>?,
        activeRecovery: Task<ServiceEndpoint, any Error>?
    ) async -> Bool {
        if let activeStart {
            _ = try? await activeStart.value
        }
        if let activeRecovery {
            _ = try? await activeRecovery.value
        }
        monitorTask?.cancel()
        monitorTask = nil
        let launched = process
        let serviceProcessIdentifier = self.serviceProcessIdentifier
        processGeneration &+= 1
        currentEndpoint = nil
        readyAt = nil
        policy.reset()
        var exited = !launchCleanupUnattested
        if let launched {
            exited = await stopProcessTree(
                launched,
                serviceProcessIdentifier: serviceProcessIdentifier
            )
            if exited {
                releaseProcessIfCurrent(launched)
            }
        }
        transition(exited ? .stopped : .needsUserAction("service_cleanup_failed"))
        return exited
    }

    private func waitForExit(
        _ launched: any LaunchedService,
        timeout: Duration
    ) async -> Bool {
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: timeout)
        while clock.now < deadline {
            guard processController.isAlive(launched.processIdentifier) else { return true }
            await Self.sleepForCleanupPoll(clock: clock, deadline: deadline)
        }
        return !processController.isAlive(launched.processIdentifier)
    }

    private func stopProcessTree(
        _ launched: any LaunchedService,
        serviceProcessIdentifier: Int32?
    ) async -> Bool {
        if let serviceProcessIdentifier,
           serviceProcessIdentifier != launched.processIdentifier,
           processController.isLiveSameProcessOrDescendant(
               serviceProcessIdentifier,
               of: launched.processIdentifier
           ) {
            _ = await stopServiceProcess(
                serviceProcessIdentifier,
                launcherProcessIdentifier: launched.processIdentifier
            )
        }
        launched.terminate()
        var launcherExited = await waitForExit(launched, timeout: terminationTimeout)
        var processGroupExited = await waitForProcessGroupExit(
            launched,
            timeout: terminationTimeout
        )
        if !launcherExited || !processGroupExited {
            launched.kill()
            if !launcherExited {
                launcherExited = await waitForExit(launched, timeout: killTimeout)
            }
            if !processGroupExited {
                processGroupExited = await waitForProcessGroupExit(
                    launched,
                    timeout: killTimeout
                )
            }
        }
        let serviceExited = serviceProcessIdentifier.map {
            !processController.isAlive($0)
        } ?? true
        return serviceExited && launcherExited && processGroupExited
    }

    private func waitForProcessGroupExit(
        _ launched: any LaunchedService,
        timeout: Duration
    ) async -> Bool {
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: timeout)
        while clock.now < deadline {
            guard launched.isProcessGroupAlive() else { return true }
            await Self.sleepForCleanupPoll(clock: clock, deadline: deadline)
        }
        return !launched.isProcessGroupAlive()
    }

    private func stopServiceProcess(
        _ processIdentifier: Int32,
        launcherProcessIdentifier: Int32
    ) async -> Bool {
        guard processController.isAlive(processIdentifier) else { return true }
        guard processController.isLiveSameProcessOrDescendant(
            processIdentifier,
            of: launcherProcessIdentifier
        ) else { return false }
        processController.terminate(processIdentifier)
        if await waitForServiceExit(
            processIdentifier,
            launcherProcessIdentifier: launcherProcessIdentifier,
            timeout: terminationTimeout
        ) {
            return true
        }
        guard processController.isLiveSameProcessOrDescendant(
            processIdentifier,
            of: launcherProcessIdentifier
        ) else { return !processController.isAlive(processIdentifier) }
        processController.kill(processIdentifier)
        return await waitForServiceExit(
            processIdentifier,
            launcherProcessIdentifier: launcherProcessIdentifier,
            timeout: killTimeout
        )
    }

    private func waitForServiceExit(
        _ processIdentifier: Int32,
        launcherProcessIdentifier: Int32,
        timeout: Duration
    ) async -> Bool {
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: timeout)
        while clock.now < deadline {
            guard processController.isAlive(processIdentifier) else { return true }
            guard processController.isLiveSameProcessOrDescendant(
                processIdentifier,
                of: launcherProcessIdentifier
            ) else { return false }
            await Self.sleepForCleanupPoll(clock: clock, deadline: deadline)
        }
        return !processController.isAlive(processIdentifier)
    }

    private nonisolated static func sleepForCleanupPoll(
        clock: ContinuousClock,
        deadline: ContinuousClock.Instant
    ) async {
        let remaining = clock.now.duration(to: deadline)
        guard remaining > .zero else { return }
        let delay = min(remaining, .milliseconds(10))
        await Task.detached {
            try? await Task.sleep(for: delay)
        }.value
    }

    public func recover() async throws -> ServiceEndpoint {
        if let stopTask {
            _ = await stopTask.value
            throw ServiceSupervisorError.automaticRecoveryExhausted
        }
        if let recoveryTask {
            return try await recoveryTask.value
        }
        if let startTask {
            return try await startTask.value
        }
        if case .needsUserAction = currentState {
            throw ServiceSupervisorError.automaticRecoveryExhausted
        }
        let task = Task {
            defer { self.recoveryTask = nil }
            return try await self.recoverUntilReady()
        }
        recoveryTask = task
        return try await task.value
    }

    private func recoverUntilReady() async throws -> ServiceEndpoint {
        stopping = false
        if let readyAt, now() - readyAt >= 60 {
            policy.recordStable(at: now())
        }
        monitorTask?.cancel()
        monitorTask = nil
        processGeneration &+= 1
        let launched = process
        let serviceProcessIdentifier = self.serviceProcessIdentifier
        currentEndpoint = nil
        readyAt = nil
        if let launched {
            guard await stopProcessTree(
                launched,
                serviceProcessIdentifier: serviceProcessIdentifier
            ) else {
                transition(.needsUserAction("service_cleanup_failed"))
                throw ServiceSupervisorError.automaticRecoveryExhausted
            }
            releaseProcessIfCurrent(launched)
        }
        switch policy.recordFailure(at: now()) {
        case let .restart(delay):
            transition(.recovering(attempt: policy.failureCount))
            await sleep(delay)
            guard !stopping else { throw ServiceSupervisorError.automaticRecoveryExhausted }
            return try await startUntilReady()
        case .stopAndRequireUser:
            transition(.needsUserAction("service_recovery_exhausted"))
            throw ServiceSupervisorError.automaticRecoveryExhausted
        }
    }

    private func readyLine(from process: any LaunchedService) async throws -> ServiceReadyLine {
        var racers: [Task<Void, Never>] = []
        defer { racers.forEach { $0.cancel() } }
        let gate = ReadyLineContinuation()
        let line: String = try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { continuation in
                gate.install(continuation)
                guard !Task.isCancelled else {
                    gate.resume(throwing: CancellationError())
                    return
                }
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
                        gate.resume(throwing: ServiceSupervisorError.readyTimeout)
                    } catch {
                        gate.resume(throwing: error)
                    }
                })
            }
        } onCancel: {
            gate.resume(throwing: CancellationError())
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
        guard !stopping, stopTask == nil, recoveryTask == nil,
              process != nil, generation == processGeneration else { return }
        let task = Task {
            defer { self.recoveryTask = nil }
            return try await self.recoverAfterProcessExit(generation: generation)
        }
        recoveryTask = task
        _ = try? await task.value
    }

    private func recoverAfterProcessExit(
        generation: UInt64
    ) async throws -> ServiceEndpoint {
        guard !stopping, generation == processGeneration else {
            throw ServiceSupervisorError.automaticRecoveryExhausted
        }
        let launched = process
        let serviceProcessIdentifier = self.serviceProcessIdentifier
        if let readyAt, now() - readyAt >= 60 {
            policy.recordStable(at: now())
        }
        processGeneration &+= 1
        let recoveryGeneration = processGeneration
        currentEndpoint = nil
        readyAt = nil
        monitorTask = nil
        if let launched {
            let cleanupAttested = await stopProcessTree(
                launched,
                serviceProcessIdentifier: serviceProcessIdentifier
            )
            guard cleanupAttested else {
                if !stopping {
                    transition(.needsUserAction("service_cleanup_failed"))
                }
                throw ServiceSupervisorError.automaticRecoveryExhausted
            }
            releaseProcessIfCurrent(launched)
        }
        guard !stopping, recoveryGeneration == processGeneration else {
            throw ServiceSupervisorError.automaticRecoveryExhausted
        }
        switch policy.recordFailure(at: now()) {
        case let .restart(delay):
            transition(.recovering(attempt: policy.failureCount))
            await sleep(delay)
            guard !stopping, recoveryGeneration == processGeneration else {
                throw ServiceSupervisorError.automaticRecoveryExhausted
            }
            return try await startUntilReady()
        case .stopAndRequireUser:
            transition(.needsUserAction("service_exited_repeatedly"))
            throw ServiceSupervisorError.automaticRecoveryExhausted
        }
    }

    private func releaseProcessIfCurrent(_ launched: any LaunchedService) {
        guard process?.processIdentifier == launched.processIdentifier else { return }
        process = nil
        serviceProcessIdentifier = nil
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
    private var pendingResult: Result<String, any Error>?
    private var resolved = false

    func install(_ continuation: CheckedContinuation<String, any Error>) {
        let result: Result<String, any Error>? = lock.withLock {
            if resolved {
                let result = pendingResult
                pendingResult = nil
                return result
            }
            self.continuation = continuation
            return nil
        }
        if let result { continuation.resume(with: result) }
    }

    func resume(returning value: String) {
        resolve(.success(value))
    }

    func resume(throwing error: any Error) {
        resolve(.failure(error))
    }

    private func resolve(_ result: Result<String, any Error>) {
        let continuation: CheckedContinuation<String, any Error>? = lock.withLock {
            guard !resolved else { return nil }
            resolved = true
            guard let continuation = self.continuation else {
                pendingResult = result
                return nil
            }
            self.continuation = nil
            return continuation
        }
        continuation?.resume(with: result)
    }
}
