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

    func testCompleteCloudDeltaReplacesStreamingPrefixInsteadOfDuplicatingIt() {
        var state = SuggestionState(currentRequestID: "r1")
        SuggestionReducer.reduce(&state, .suggestionDelta(event(
            type: "suggestion_delta",
            requestID: "r1",
            text: "Ship Friday after review…",
            generationOrigin: .cloudStreaming,
            llmSucceeded: false
        )))
        XCTAssertEqual(state.completeSentences, ["Ship Friday after review…"])

        SuggestionReducer.reduce(&state, .suggestionDelta(event(
            type: "suggestion_delta",
            requestID: "r1",
            text: "Ship Friday after review [S1]."
        )))

        XCTAssertEqual(state.completeSentences, ["Ship Friday after review [S1]."])
    }

    func testStreamingPrefixDoesNotExposeUnreferencedRetrievalSources() {
        let sources = [source(.s1), source(.s2)]
        var state = SuggestionState(currentRequestID: "r1")
        SuggestionReducer.reduce(
            &state,
            .evidence(requestID: "r1", external: sources, meeting: [], indexVersion: "v1")
        )

        SuggestionReducer.reduce(&state, .suggestionDelta(event(
            type: "suggestion_delta",
            requestID: "r1",
            text: "A safe early answer…",
            generationOrigin: .cloudStreaming,
            llmSucceeded: false
        )))

        XCTAssertTrue(state.externalSources.isEmpty)
        XCTAssertTrue(state.showsNoKnowledgeWarning)
    }

    func testCompleteDeltaAndFinalRestoreOnlyTheirReferencedRetrievalSources() {
        let sources = [source(.s1), source(.s2)]
        var state = SuggestionState(currentRequestID: "r1")
        SuggestionReducer.reduce(
            &state,
            .evidence(requestID: "r1", external: sources, meeting: [], indexVersion: "v1")
        )
        SuggestionReducer.reduce(&state, .suggestionDelta(event(
            type: "suggestion_delta",
            requestID: "r1",
            text: "A safe early answer…",
            generationOrigin: .cloudStreaming,
            llmSucceeded: false
        )))

        SuggestionReducer.reduce(&state, .suggestionDelta(event(
            type: "suggestion_delta",
            requestID: "r1",
            text: "A complete answer [S2].",
            evidenceStatus: .grounded,
            knowledgeSourceIDs: [.s2]
        )))
        XCTAssertEqual(state.externalSources.map(\.id), [.s2])

        SuggestionReducer.reduce(&state, .suggestionFinal(event(
            requestID: "r1",
            text: "The final answer [S1].",
            evidenceStatus: .grounded,
            knowledgeSourceIDs: [.s1]
        )))
        XCTAssertEqual(state.externalSources.map(\.id), [.s1])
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
        degraded: Bool = false,
        evidenceStatus: EvidenceStatus = .noKnowledgeEvidence,
        knowledgeSourceIDs: [KnowledgeSourceID] = [],
        generationOrigin: GenerationOrigin = .cloudGrounded,
        llmSucceeded: Bool = true
    ) -> SuggestionEvent {
        SuggestionEvent.v1(
            type: type,
            sessionID: UUID(),
            utteranceID: "u1",
            revision: 1,
            requestID: requestID,
            serviceEmittedMonotonicNanos: 10,
            text: text,
            evidenceStatus: evidenceStatus,
            knowledgeSourceIDs: knowledgeSourceIDs,
            degraded: degraded,
            generationOrigin: generationOrigin,
            llmSucceeded: llmSucceeded,
            endSequence: 12
        )
    }

    private func source(_ id: KnowledgeSourceID) -> ExternalKnowledgeSnippet {
        ExternalKnowledgeSnippet(
            id: id,
            relativePath: "knowledge/\(id.rawValue).md",
            heading: id.rawValue,
            text: "Evidence \(id.rawValue)"
        )
    }
}
