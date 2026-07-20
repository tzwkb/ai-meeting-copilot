import AppKit
import CopilotCore
import CopilotFeature
@testable import CopilotUI
import SwiftUI
import XCTest

@MainActor
final class SuggestionOverlayModelTests: XCTestCase {
    func testOverlayMinimumFittingWidthIncludesOuterPaddingWithin420Points() {
        let model = SuggestionOverlayModel(
            state: SuggestionState(
                lastRemoteFinal: "请总结 rollout plan、负责人以及所有高风险本地化依赖。",
                suggestion: "先冻结共享术语并为每个 locale 指定负责人，然后验证高风险语言、法务要求、语音时长和回滚路径；最后按地区分批发布，并记录未解决的 dependencies、升级联系人与 go-or-no-go 结论。",
                evidenceStatus: .grounded,
                externalSources: [ExternalKnowledgeSnippet(
                    id: .s1,
                    relativePath: "fixtures/layout.md",
                    heading: "Layout fixture",
                    text: "Deterministic layout evidence."
                )]
            )
        )
        let hostingController = NSHostingController(rootView: SuggestionOverlayView(model: model))

        let constrainedSize = hostingController.sizeThatFits(in: NSSize(width: 420, height: 260))

        XCTAssertLessThanOrEqual(constrainedSize.width, 420)
    }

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
