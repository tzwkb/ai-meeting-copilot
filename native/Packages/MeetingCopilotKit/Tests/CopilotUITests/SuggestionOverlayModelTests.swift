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

    func testMeetingOnlyEvidenceStaysSemanticallySeparated() {
        let meeting = MeetingContextSnippet(
            id: .m1,
            timestampLabel: "03:40",
            channel: .remote,
            text: "Prior context"
        )
        let model = SuggestionOverlayModel(
            state: SuggestionState(
                suggestion: "Meeting-only draft",
                meetingContext: [meeting]
            )
        )
        XCTAssertEqual(model.state.externalSourceCount, 0)
        XCTAssertTrue(model.state.showsNoKnowledgeWarning)
        XCTAssertEqual(model.state.meetingContext, [meeting])
    }

    func testConversationTimelineMergesAndSortsEverySpeakerByMonotonicTime() {
        let model = SuggestionOverlayModel(
            state: SuggestionState(
                transcript: [
                    TranscriptSnippet(
                        id: "me-1",
                        timestampLabel: "10:00:03",
                        timelineSortKey: 300,
                        channel: .me,
                        text: "I will take this."
                    ),
                    TranscriptSnippet(
                        id: "remote-1",
                        timestampLabel: "10:00:01",
                        timelineSortKey: 100,
                        channel: .remote,
                        text: "Who owns the rollout?"
                    ),
                ],
                conversationHistory: [
                    QuestionAnswerTurn(
                        id: "answer-1",
                        question: "Who owns the rollout?",
                        answer: "The localization lead.",
                        answerTimestampLabel: "10:00:02",
                        answerTimelineSortKey: 200
                    ),
                ]
            )
        )

        XCTAssertEqual(
            model.conversationTimeline.map(\.speaker),
            [.remote, .ai, .me]
        )
        XCTAssertEqual(
            model.conversationTimeline.map(\.text),
            [
                "Who owns the rollout?",
                "The localization lead.",
                "I will take this.",
            ]
        )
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

    func testLanguageSelectionForwardsTheExplicitChoice() {
        let model = SuggestionOverlayModel()
        var selected: AnswerLanguage?
        model.configureMeetingActions(
            start: {},
            pauseResume: {},
            end: {},
            forceGenerate: {},
            setLanguage: { selected = $0 }
        )

        model.selectLanguage(.zh)
        XCTAssertEqual(selected, .zh)

        model.selectLanguage(.en)
        XCTAssertEqual(selected, .en)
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

    func testStartClearsAStaleFailureBeforeInvokingTheAction() {
        let model = SuggestionOverlayModel(
            state: SuggestionState(suggestion: "Stale draft")
        )
        model.send(.failed(requestID: nil, code: "knowledge_initial_index_failed"))
        var degradedWhenStarted: Bool?
        model.configureMeetingActions(
            start: { degradedWhenStarted = model.state.degraded },
            pauseResume: {},
            end: {},
            forceGenerate: {},
            setLanguage: { _ in }
        )

        model.startMeeting()

        XCTAssertEqual(degradedWhenStarted, false)
        XCTAssertFalse(model.state.degraded)
        XCTAssertNil(model.state.normalizedErrorCode)
        XCTAssertNil(model.state.suggestion)
    }

    func testRegenerateRequiresCompletedAnswerDuringActiveMeeting() {
        let model = SuggestionOverlayModel(controlStatus: .active)
        XCTAssertFalse(model.canRegenerateAnswer)

        model.send(.requestStarted(requestID: "request-1"))
        XCTAssertFalse(model.canRegenerateAnswer)

        model.send(.suggestionFinal(.v1(
            type: "suggestion_final",
            sessionID: UUID(),
            utteranceID: "remote:1:2",
            revision: 1,
            requestID: "request-1",
            serviceEmittedMonotonicNanos: 1,
            text: "Use the staged rollout plan.",
            evidenceStatus: .noKnowledgeEvidence,
            knowledgeSourceIDs: [],
            generationOrigin: .cloudGrounded,
            endSequence: 2
        )))
        XCTAssertTrue(model.canRegenerateAnswer)

        model.send(.remoteSpeechStarted)
        XCTAssertFalse(model.canRegenerateAnswer)
    }
}
