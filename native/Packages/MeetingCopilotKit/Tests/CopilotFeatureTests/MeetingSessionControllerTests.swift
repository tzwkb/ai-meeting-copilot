@testable import CopilotFeature
import XCTest

@MainActor
final class MeetingSessionControllerTests: XCTestCase {
    func testLifecycleFollowsExplicitTransitions() async throws {
        let capture = FakeCapture()
        let service = FakeMeetingService()
        let controller = MeetingSessionController(capture: capture, service: service)

        try await controller.start(title: "Weekly")
        XCTAssertEqual(controller.state, .active)
        try await controller.pause()
        XCTAssertEqual(controller.state, .paused)
        try await controller.resume()
        XCTAssertEqual(controller.state, .active)
        try await controller.end()
        XCTAssertEqual(controller.state, .idle)

        let captureEvents = await capture.recordedEvents()
        let serviceEvents = await service.recordedEvents()
        XCTAssertEqual(
            captureEvents,
            ["start", "pause", "clear", "resume", "pause", "clear", "stop"]
        )
        XCTAssertEqual(
            serviceEvents,
            ["start", "pause_checkpoint", "resume", "finish"]
        )
    }

    func testPauseCheckpointFailureRemainsVisibleAndDoesNotReportPausedOrIdle() async throws {
        let capture = FakeCapture()
        let service = FakeMeetingService()
        await service.setPauseError(.service("disk_full"))
        let controller = MeetingSessionController(capture: capture, service: service)
        try await controller.start(title: "Weekly")

        do {
            try await controller.pause()
            XCTFail("pause must fail")
        } catch {
            XCTAssertEqual(controller.state, .storageError(code: "disk_full"))
        }
    }

    func testEndTimeoutLeavesRetryableInProgressState() async throws {
        let capture = FakeCapture()
        let service = FakeMeetingService()
        await service.setFinishNeverReturns()
        let controller = MeetingSessionController(
            capture: capture,
            service: service,
            finishTimeout: .milliseconds(10)
        )
        try await controller.start(title: "Weekly")

        do {
            try await controller.end()
            XCTFail("end must time out")
        } catch {
            XCTAssertEqual(controller.state, .storageError(code: "checkpoint_timeout"))
        }
    }

    func testLanguageChangeReissuesOnlyGeneration() async throws {
        let capture = FakeCapture()
        let service = FakeMeetingService()
        let controller = MeetingSessionController(capture: capture, service: service)
        try await controller.start(title: "Bilingual")
        try await controller.cycleLanguage()

        XCTAssertEqual(controller.language, .zh)
        let regenerated = await service.regeneratedLanguages()
        let captureStarts = await capture.startCount()
        let serviceStarts = await service.startCount()
        XCTAssertEqual(regenerated, [.zh])
        XCTAssertEqual(captureStarts, 1)
        XCTAssertEqual(serviceStarts, 1)
    }

    func testForgedRecoveryIDNeverReachesService() async throws {
        let capture = FakeCapture()
        let service = FakeMeetingService()
        await service.setRecoverables([
            RecoverableMeeting(id: "meeting-1", title: "Standup", ledgerGeneration: 4),
        ])
        let controller = MeetingSessionController(capture: capture, service: service)
        await controller.loadRecoverableMeetings()

        do {
            try await controller.archiveRecoveredMeeting(id: "../../outside")
            XCTFail("forged id must fail")
        } catch {
            let archived = await service.archivedIDs()
            XCTAssertTrue(archived.isEmpty)
        }
    }

    func testSelectedApplicationIdentityUsesDisplayNameForItsCompactLabel() {
        let application = SelectedApplication(
            pid: 410,
            bundleIdentifier: "us.zoom.xos",
            displayName: "Zoom"
        )

        XCTAssertEqual(application, SelectedApplication(
            pid: 410,
            bundleIdentifier: "us.zoom.xos",
            displayName: "Zoom"
        ))
        XCTAssertEqual(CaptureScope.selectedApplication(application).label, "Zoom")
        XCTAssertEqual(
            application.settingsAccessibilityLabel,
            "Zoom, us.zoom.xos, PID 410"
        )
    }

    func testStartPassesChosenStructuredApplicationScopeToCapture() async throws {
        let capture = FakeCapture()
        let service = FakeMeetingService()
        let application = SelectedApplication(
            pid: 410,
            bundleIdentifier: "us.zoom.xos",
            displayName: "Zoom"
        )
        let controller = MeetingSessionController(capture: capture, service: service)

        try await controller.start(title: "Weekly", scope: .selectedApplication(application))

        let scopes = await capture.startedScopes()
        XCTAssertEqual(scopes, [.selectedApplication(application)])
    }

    func testCaptureWaitsForServiceStartAcceptance() async throws {
        let capture = FakeCapture()
        let service = GatedMeetingService()
        let controller = MeetingSessionController(capture: capture, service: service)
        let start = Task { try await controller.start(title: "Weekly") }
        await service.waitUntilStartEntered()

        XCTAssertEqual(controller.state, .starting)
        let pendingCaptureStarts = await capture.startCount()
        XCTAssertEqual(pendingCaptureStarts, 0)

        await service.releaseStart()
        try await start.value
        XCTAssertEqual(controller.state, .active)
        let acceptedCaptureStarts = await capture.startCount()
        XCTAssertEqual(acceptedCaptureStarts, 1)
    }

    func testDiscardAfterServiceLossStopsCaptureWithoutRemoteLifecycleCommand() async throws {
        let capture = FakeCapture()
        let service = FakeMeetingService()
        let controller = MeetingSessionController(capture: capture, service: service)
        try await controller.start(title: "Weekly")

        await controller.discardAfterServiceLoss()
        await controller.discardAfterServiceLoss()

        XCTAssertEqual(controller.state, .idle)
        let captureEvents = await capture.recordedEvents()
        let serviceEvents = await service.recordedEvents()
        XCTAssertEqual(captureEvents, ["start", "stop", "clear"])
        XCTAssertEqual(serviceEvents, ["start"])
    }
}

private actor FakeCapture: MeetingCaptureControlling {
    private var events: [String] = []
    private var scopes: [CaptureScope] = []

    func start(scope: CaptureScope) async throws {
        events.append("start")
        scopes.append(scope)
    }
    func pause() async { events.append("pause") }
    func resume(scope _: CaptureScope) async throws { events.append("resume") }
    func stop() async { events.append("stop") }
    func clearReplay() async { events.append("clear") }
    func recordedEvents() -> [String] { events }
    func startCount() -> Int { events.filter { $0 == "start" }.count }
    func startedScopes() -> [CaptureScope] { scopes }
}

private actor FakeMeetingService: MeetingSessionServicing {
    private var events: [String] = []
    private var pauseError: MeetingSessionError?
    private var neverFinish = false
    private var languages: [AnswerLanguage] = []
    private var recoverables: [RecoverableMeeting] = []
    private var archived: [String] = []

    func setPauseError(_ error: MeetingSessionError) { pauseError = error }
    func setFinishNeverReturns() { neverFinish = true }
    func setRecoverables(_ values: [RecoverableMeeting]) { recoverables = values }
    func recordedEvents() -> [String] { events }
    func regeneratedLanguages() -> [AnswerLanguage] { languages }
    func startCount() -> Int { events.filter { $0 == "start" }.count }
    func archivedIDs() -> [String] { archived }

    func startSession(title _: String, language _: AnswerLanguage) async throws {
        events.append("start")
    }

    func abortSession() async { events.append("abort") }

    func pauseInputAndCheckpoint() async throws {
        events.append("pause_checkpoint")
        if let pauseError { throw pauseError }
    }

    func resumeInput() async throws { events.append("resume") }

    func finishSession() async throws {
        events.append("finish")
        if neverFinish {
            try await Task.sleep(for: .seconds(60))
        }
    }

    func forceGenerate() async throws { events.append("force") }

    func regenerate(language: AnswerLanguage) async throws {
        events.append("regenerate")
        languages.append(language)
    }

    func listRecoverableMeetings() async throws -> [RecoverableMeeting] { recoverables }
    func resumeRecoveredMeeting(id _: String) async throws {}
    func archiveRecoveredMeeting(id: String) async throws { archived.append(id) }
}

private actor GatedMeetingService: MeetingSessionServicing {
    private var events: [String] = []
    private var entered = false
    private var released = false

    func startSession(title _: String, language _: AnswerLanguage) async throws {
        events.append("start")
        entered = true
        while !released {
            try await Task.sleep(for: .milliseconds(1))
        }
    }

    func waitUntilStartEntered() async {
        while !entered {
            await Task.yield()
        }
    }

    func releaseStart() {
        released = true
    }

    func abortSession() async { events.append("abort") }
    func pauseInputAndCheckpoint() async throws { events.append("pause_checkpoint") }
    func resumeInput() async throws { events.append("resume") }
    func finishSession() async throws { events.append("finish") }
    func forceGenerate() async throws { events.append("force") }
    func regenerate(language _: AnswerLanguage) async throws { events.append("regenerate") }
    func listRecoverableMeetings() async throws -> [RecoverableMeeting] { [] }
    func resumeRecoveredMeeting(id _: String) async throws {}
    func archiveRecoveredMeeting(id _: String) async throws {}
}
