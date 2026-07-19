import CopilotFeature
import XCTest

@MainActor
final class MeetingRuntimeControllerShutdownTests: XCTestCase {
    override func setUp() {
        super.setUp()
        continueAfterFailure = false
        executionTimeAllowance = 5
    }

    func testShutdownFinishesStartThatIgnoresCancellationAndCreatesSessionAfterTeardown() async {
        let preparationGate = IgnoringCancellationGate()
        let capture = ShutdownRecordingCapture()
        let service = ShutdownRecordingService()
        let session = MeetingSessionController(capture: capture, service: service)
        let slot = SessionSlot()

        let action = Task { @MainActor in
            await preparationGate.wait()
            slot.session = session
            _ = try? await session.start(title: "Weekly")
        }
        guard await waitForEntry(preparationGate) else { return }

        await MeetingRuntimeController.settleSessionActionForShutdown(
            action,
            sessionBeforeTeardown: nil,
            beginRuntimeTeardown: {
                slot.session = nil
                Task { await preparationGate.release() }
            },
            sessionAfterAction: { slot.session }
        )

        let cancellationObserved = await preparationGate.observedCancellation()
        let stops = await capture.stopCount()
        let finishes = await service.finishCount()
        XCTAssertTrue(cancellationObserved)
        XCTAssertEqual(session.state, .idle)
        XCTAssertEqual(stops, 1)
        XCTAssertEqual(finishes, 1)
    }

    func testShutdownFinishesResumeThatIgnoresCancellationAfterRuntimeIsCleared() async throws {
        let resumeGate = IgnoringCancellationGate()
        let capture = ShutdownRecordingCapture()
        let service = ShutdownRecordingService(resumeGate: resumeGate)
        let session = MeetingSessionController(capture: capture, service: service)
        try await session.start(title: "Weekly")
        try await session.pause()
        let slot = SessionSlot(session: session)

        let action = Task { @MainActor in
            _ = try? await session.resume()
        }
        guard await waitForEntry(resumeGate) else { return }

        await MeetingRuntimeController.settleSessionActionForShutdown(
            action,
            sessionBeforeTeardown: session,
            beginRuntimeTeardown: {
                slot.session = nil
                Task { await resumeGate.release() }
            },
            sessionAfterAction: { slot.session }
        )

        let cancellationObserved = await resumeGate.observedCancellation()
        let stops = await capture.stopCount()
        let finishes = await service.finishCount()
        XCTAssertTrue(cancellationObserved)
        XCTAssertEqual(session.state, .idle)
        XCTAssertEqual(stops, 1)
        XCTAssertEqual(finishes, 1)
    }

    private func waitForEntry(_ gate: IgnoringCancellationGate) async -> Bool {
        for _ in 0..<100 {
            if await gate.hasEntered() { return true }
            try? await Task.sleep(for: .milliseconds(10))
        }
        XCTFail("operation did not enter cancellation-ignoring boundary within 1 second")
        return false
    }
}

@MainActor
private final class SessionSlot {
    var session: MeetingSessionController?

    init(session: MeetingSessionController? = nil) {
        self.session = session
    }
}

private actor IgnoringCancellationGate {
    private var entered = false
    private var released = false
    private var cancellationObserved = false
    private var operationContinuation: CheckedContinuation<Void, Never>?

    func wait() async {
        entered = true
        if !released {
            await withCheckedContinuation { continuation in
                if released {
                    continuation.resume()
                } else {
                    operationContinuation = continuation
                }
            }
        }
        cancellationObserved = Task.isCancelled
    }

    func hasEntered() -> Bool { entered }

    func release() {
        released = true
        let continuation = operationContinuation
        operationContinuation = nil
        continuation?.resume()
    }

    func observedCancellation() -> Bool {
        cancellationObserved
    }
}

private actor ShutdownRecordingCapture: MeetingCaptureControlling {
    private var stops = 0

    func start(scope _: CaptureScope) async throws {}
    func pause() async {}
    func resume(scope _: CaptureScope) async throws {}
    func stop() async { stops += 1 }
    func clearReplay() async {}
    func stopCount() -> Int { stops }
}

private actor ShutdownRecordingService: MeetingSessionServicing {
    private let resumeGate: IgnoringCancellationGate?
    private var finishes = 0

    init(resumeGate: IgnoringCancellationGate? = nil) {
        self.resumeGate = resumeGate
    }

    func startSession(title _: String, language _: AnswerLanguage) async throws {}
    func abortSession() async {}
    func pauseInputAndCheckpoint() async throws {}

    func resumeInput() async throws {
        await resumeGate?.wait()
    }

    func finishSession() async throws { finishes += 1 }
    func forceGenerate() async throws {}
    func regenerate(language _: AnswerLanguage) async throws {}
    func listRecoverableMeetings() async throws -> [RecoverableMeeting] { [] }
    func resumeRecoveredMeeting(id _: String) async throws {}
    func archiveRecoveredMeeting(id _: String) async throws {}
    func finishCount() -> Int { finishes }
}
