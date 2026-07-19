import CopilotCore
@testable import CopilotFeature
import XCTest

final class SuggestionReducerTests: XCTestCase {
    func testOnlyCurrentRequestCanMutateSuggestion() {
        var state = SuggestionState(currentRequestID: "r2")
        SuggestionReducer.reduce(&state, .suggestionFinal(event(requestID: "r1", text: "stale")))
        XCTAssertNil(state.suggestion)
        SuggestionReducer.reduce(&state, .suggestionFinal(event(requestID: "r2", text: "current")))
        XCTAssertEqual(state.suggestion, "current")
    }

    func testLanguageCyclesAutoChineseEnglish() {
        XCTAssertEqual(AnswerLanguage.auto.next, .zh)
        XCTAssertEqual(AnswerLanguage.zh.next, .en)
        XCTAssertEqual(AnswerLanguage.en.next, .auto)
    }

    func testMeetingOnlyEvidenceDoesNotCountAsExternalKnowledge() {
        var state = SuggestionState(currentRequestID: "r1")
        let meeting = MeetingContextSnippet(
            id: .m1,
            timestampLabel: "00:12",
            channel: .remote,
            text: "Earlier decision"
        )
        SuggestionReducer.reduce(
            &state,
            .evidence(requestID: "r1", external: [], meeting: [meeting], indexVersion: "v7")
        )
        XCTAssertEqual(state.externalSourceCount, 0)
        XCTAssertTrue(state.showsNoKnowledgeWarning)
        XCTAssertEqual(state.meetingContext, [meeting])
    }

    func testLastCompleteSuggestionRemainsVisibleWhileNewSpeechProcesses() {
        var state = SuggestionState(currentRequestID: "r1", suggestion: "Keep this answer")
        SuggestionReducer.reduce(&state, .remoteSpeechStarted)
        SuggestionReducer.reduce(&state, .requestStarted(requestID: "r2"))
        XCTAssertEqual(state.suggestion, "Keep this answer")
        XCTAssertTrue(state.processingNewUtterance)
    }

    func testStaleDeltasAndFinalsCannotReplaceLatestState() {
        var state = SuggestionState(currentRequestID: "r3", suggestion: "previous")
        SuggestionReducer.reduce(&state, .suggestionDelta(event(
            type: "suggestion_delta",
            requestID: "r2",
            text: "stale partial"
        )))
        SuggestionReducer.reduce(&state, .suggestionFinal(event(requestID: "r2", text: "stale final")))
        XCTAssertEqual(state.suggestion, "previous")
        XCTAssertTrue(state.completeSentences.isEmpty)
    }

    func testDegradedDeltaRemainsVisibleThroughNondegradedUpdatesForCurrentRequest() {
        var state = SuggestionState(currentRequestID: "r1")
        SuggestionReducer.reduce(&state, .suggestionDelta(event(
            type: "suggestion_delta",
            requestID: "r1",
            text: "Retrieval unavailable.",
            degraded: true
        )))
        XCTAssertTrue(state.degraded)

        SuggestionReducer.reduce(&state, .suggestionDelta(event(
            type: "suggestion_delta",
            requestID: "r1",
            text: "Remote draft.",
            degraded: false
        )))
        SuggestionReducer.reduce(&state, .suggestionFinal(event(
            requestID: "r1",
            text: "Remote final.",
            degraded: false
        )))
        XCTAssertTrue(state.degraded)
    }

    func testTypedTranscriptSeparatesRemoteAndMicrophoneContext() {
        var state = SuggestionState()
        let remote = TranscriptSnippet(
            id: "u1",
            timestampLabel: "00:01",
            channel: .remote,
            text: "What is the plan?"
        )
        let me = TranscriptSnippet(
            id: "u2",
            timestampLabel: "00:03",
            channel: .me,
            text: "I will answer."
        )
        SuggestionReducer.reduce(&state, .transcriptLine(remote))
        SuggestionReducer.reduce(&state, .transcriptLine(me))
        XCTAssertEqual(state.lastRemoteFinal, remote.text)
        XCTAssertEqual(state.transcript, [remote, me])
    }

    private func event(
        type: String = "suggestion_final",
        requestID: String,
        text: String,
        degraded: Bool = false
    ) -> SuggestionEvent {
        SuggestionEvent.v1(
            type: type,
            sessionID: UUID(),
            utteranceID: "u1",
            revision: 1,
            requestID: requestID,
            serviceEmittedMonotonicNanos: 10,
            text: text,
            evidenceStatus: .noKnowledgeEvidence,
            degraded: degraded,
            endSequence: 12
        )
    }
}
