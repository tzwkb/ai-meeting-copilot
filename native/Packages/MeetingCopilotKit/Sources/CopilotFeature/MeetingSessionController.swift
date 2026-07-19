import Foundation
import Observation

public enum MeetingLifecycleState: Equatable, Sendable {
    case idle
    case starting
    case active
    case paused
    case ending
    case storageError(code: String)
    case requiresAttention(code: String)
}

public struct RecoverableMeeting: Identifiable, Equatable, Sendable {
    public let id: String
    public let title: String
    public let ledgerGeneration: UInt64

    public init(id: String, title: String, ledgerGeneration: UInt64) {
        self.id = id
        self.title = title
        self.ledgerGeneration = ledgerGeneration
    }
}

public enum MeetingSessionError: Error, Equatable, Sendable {
    case invalidTransition(from: MeetingLifecycleState, operation: String)
    case checkpointDeadlineExceeded
    case service(String)
    case capture(String)
}

private enum FinishOutcome: Sendable {
    case success
    case failure(MeetingSessionError)
    case timedOut
}

public protocol MeetingCaptureControlling: Sendable {
    func start(scope: CaptureScope) async throws
    func pause() async
    func resume(scope: CaptureScope) async throws
    func stop() async
    func clearReplay() async
}

public protocol MeetingSessionServicing: Sendable {
    func startSession(title: String, language: AnswerLanguage) async throws
    func abortSession() async
    func pauseInputAndCheckpoint() async throws
    func resumeInput() async throws
    func finishSession() async throws
    func forceGenerate() async throws
    func regenerate(language: AnswerLanguage) async throws
    func listRecoverableMeetings() async throws -> [RecoverableMeeting]
    func resumeRecoveredMeeting(id: String) async throws
    func archiveRecoveredMeeting(id: String) async throws
}

@MainActor
@Observable
public final class MeetingSessionController {
    public private(set) var state: MeetingLifecycleState = .idle
    public private(set) var recoverableMeetings: [RecoverableMeeting] = []
    public private(set) var language: AnswerLanguage
    public private(set) var captureScope: CaptureScope

    private let capture: any MeetingCaptureControlling
    private let service: any MeetingSessionServicing
    private let finishTimeout: Duration

    public init(
        capture: any MeetingCaptureControlling,
        service: any MeetingSessionServicing,
        language: AnswerLanguage = .auto,
        captureScope: CaptureScope = .allSystemAudio,
        finishTimeout: Duration = .seconds(1)
    ) {
        self.capture = capture
        self.service = service
        self.language = language
        self.captureScope = captureScope
        self.finishTimeout = finishTimeout
    }

    public func loadRecoverableMeetings() async {
        do {
            recoverableMeetings = try await service.listRecoverableMeetings()
        } catch {
            state = .requiresAttention(code: normalizedCode(error, fallback: "recovery_list_failed"))
        }
    }

    public func start(title: String, scope: CaptureScope? = nil) async throws {
        guard state == .idle else {
            throw MeetingSessionError.invalidTransition(from: state, operation: "start")
        }
        let resolvedScope = scope ?? captureScope
        captureScope = resolvedScope
        state = .starting
        do {
            try await service.startSession(title: title, language: language)
            try await capture.start(scope: resolvedScope)
            state = .active
        } catch {
            await capture.stop()
            await service.abortSession()
            state = .requiresAttention(code: normalizedCode(error, fallback: "meeting_start_failed"))
            throw error
        }
    }

    public func pause() async throws {
        guard state == .active else {
            throw MeetingSessionError.invalidTransition(from: state, operation: "pause")
        }
        await capture.pause()
        await capture.clearReplay()
        do {
            try await service.pauseInputAndCheckpoint()
            state = .paused
        } catch {
            state = .storageError(code: normalizedCode(error, fallback: "checkpoint_failed"))
            throw error
        }
    }

    public func resume() async throws {
        guard state == .paused else {
            throw MeetingSessionError.invalidTransition(from: state, operation: "resume")
        }
        do {
            try await service.resumeInput()
            try await capture.resume(scope: captureScope)
            state = .active
        } catch {
            await capture.pause()
            state = .requiresAttention(code: normalizedCode(error, fallback: "meeting_resume_failed"))
            throw error
        }
    }

    public func end() async throws {
        let mayRetry: Bool
        if case .storageError = state { mayRetry = true } else { mayRetry = false }
        guard state == .active || state == .paused || mayRetry else {
            throw MeetingSessionError.invalidTransition(from: state, operation: "end")
        }
        state = .ending
        await capture.pause()
        await capture.clearReplay()
        do {
            try await finishBeforeDeadline()
            await capture.stop()
            state = .idle
        } catch {
            await capture.stop()
            state = .storageError(code: normalizedCode(error, fallback: "meeting_finalize_failed"))
            throw error
        }
    }

    public func discardAfterServiceLoss() async {
        guard state != .idle else { return }
        await capture.stop()
        await capture.clearReplay()
        state = .idle
    }

    public func forceGenerate() async throws {
        guard state == .active else {
            throw MeetingSessionError.invalidTransition(from: state, operation: "force_generate")
        }
        try await service.forceGenerate()
    }

    public func cycleLanguage() async throws {
        try await setLanguage(language.next)
    }

    public func setLanguage(_ next: AnswerLanguage) async throws {
        let previous = language
        language = next
        guard state == .active || state == .paused else { return }
        do {
            try await service.regenerate(language: next)
        } catch {
            language = previous
            throw error
        }
    }

    public func resumeRecoveredMeeting(id: String) async throws {
        guard recoverableMeetings.contains(where: { $0.id == id }) else {
            throw MeetingSessionError.service("unknown_recovery_id")
        }
        try await service.resumeRecoveredMeeting(id: id)
        recoverableMeetings.removeAll { $0.id == id }
    }

    public func archiveRecoveredMeeting(id: String) async throws {
        guard recoverableMeetings.contains(where: { $0.id == id }) else {
            throw MeetingSessionError.service("unknown_recovery_id")
        }
        try await service.archiveRecoveredMeeting(id: id)
        recoverableMeetings.removeAll { $0.id == id }
    }

    private func finishBeforeDeadline() async throws {
        let service = service
        let timeout = finishTimeout
        let (stream, continuation) = AsyncStream<FinishOutcome>.makeStream(
            bufferingPolicy: .bufferingNewest(1)
        )
        let finishTask = Task {
            do {
                try await service.finishSession()
                continuation.yield(.success)
            } catch {
                continuation.yield(.failure(normalizedSessionError(
                    error,
                    fallback: "meeting_finalize_failed"
                )))
            }
        }
        let timeoutTask = Task {
            do {
                try await Task.sleep(for: timeout)
                continuation.yield(.timedOut)
            } catch {
                return
            }
        }
        var iterator = stream.makeAsyncIterator()
        let result = await iterator.next() ?? .timedOut
        continuation.finish()
        finishTask.cancel()
        timeoutTask.cancel()
        switch result {
        case .success: return
        case let .failure(error): throw error
        case .timedOut: throw MeetingSessionError.checkpointDeadlineExceeded
        }
    }

    private func normalizedCode(_ error: Error, fallback: String) -> String {
        if let error = error as? MeetingSessionError {
            switch error {
            case .checkpointDeadlineExceeded: return "checkpoint_timeout"
            case let .service(code), let .capture(code): return code
            case .invalidTransition: return "invalid_transition"
            }
        }
        return fallback
    }
}

private func normalizedSessionError(
    _ error: Error,
    fallback: String
) -> MeetingSessionError {
    if let error = error as? MeetingSessionError { return error }
    return .service(fallback)
}
