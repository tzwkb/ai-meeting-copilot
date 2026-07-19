import CopilotCore
import CopilotFeature
@testable import CopilotUI
import XCTest

@MainActor
final class SuggestionOverlayModelTests: XCTestCase {
    func testOpacityIsClampedAndExpansionIsExplicit() {
        let model = SuggestionOverlayModel(opacity: 0.2)
        XCTAssertEqual(model.opacity, 0.65)
        XCTAssertFalse(model.isExpanded)
        model.toggleExpanded()
        XCTAssertTrue(model.isExpanded)
    }

    func testLatestRequestAndMeetingOnlyEvidenceStaySemanticallySeparated() {
        let model = SuggestionOverlayModel()
        model.send(.requestStarted(requestID: "latest"))
        model.send(.evidence(
            requestID: "latest",
            external: [],
            meeting: [MeetingContextSnippet(
                id: .m1,
                timestampLabel: "03:40",
                channel: .remote,
                text: "Prior context"
            )],
            indexVersion: "index-2"
        ))
        XCTAssertEqual(model.state.externalSourceCount, 0)
        XCTAssertTrue(model.state.showsNoKnowledgeWarning)
        XCTAssertEqual(model.state.meetingContext.count, 1)
    }

    func testShortcutConflictRemainsVisible() {
        let model = SuggestionOverlayModel(
            shortcutConflicts: ["cycleLanguage": "Already used by another application"]
        )
        XCTAssertEqual(
            model.shortcutConflicts["cycleLanguage"],
            "Already used by another application"
        )
    }

    func testStartActionIsBlockedUntilSetupIsComplete() {
        let model = SuggestionOverlayModel(startDisabledReason: "Select knowledge and notes roots in Setup.")
        var startCount = 0
        model.configureMeetingActions(
            start: { startCount += 1 },
            pauseResume: {},
            end: {},
            forceGenerate: {},
            setLanguage: { _ in }
        )

        model.startMeeting()
        XCTAssertEqual(startCount, 0)
        XCTAssertFalse(model.canStartMeeting)
        XCTAssertEqual(model.startDisabledReason, "Select knowledge and notes roots in Setup.")

        model.startDisabledReason = nil
        model.startMeeting()
        XCTAssertEqual(startCount, 1)
        XCTAssertTrue(model.canStartMeeting)
    }
}
