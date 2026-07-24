import CopilotCore
@testable import CopilotFeature
import XCTest

final class SuggestionReducerTests: XCTestCase {
    func testIdleStateDoesNotClaimKnowledgeEvidenceIsMissing() {
        let state = SuggestionState()

        XCTAssertFalse(state.hasVisibleSuggestion)
        XCTAssertFalse(state.showsNoKnowledgeWarning)
    }

    func testDraftWithoutExternalSourcesShowsNoKnowledgeWarning() {
        let state = SuggestionState(suggestion: "Answer from general model knowledge.")

        XCTAssertTrue(state.hasVisibleSuggestion)
        XCTAssertTrue(state.showsNoKnowledgeWarning)
    }

    func testGroundedDraftDoesNotShowNoKnowledgeWarning() {
        let state = SuggestionState(
            suggestion: "Grounded answer [S1].",
            evidenceStatus: .grounded,
            externalSources: [source(.s1)]
        )

        XCTAssertTrue(state.hasVisibleSuggestion)
        XCTAssertFalse(state.showsNoKnowledgeWarning)
    }

    func testProcessingNewUtteranceDoesNotMislabelRetainedDraft() {
        var state = SuggestionState(
            currentRequestID: "r1",
            suggestion: "Previous grounded answer [S1].",
            evidenceStatus: .grounded,
            externalSources: [source(.s1)]
        )

        SuggestionReducer.reduce(&state, .remoteSpeechStarted)
        SuggestionReducer.reduce(&state, .requestStarted(requestID: "r2"))

        XCTAssertEqual(state.suggestion, "Previous grounded answer [S1].")
        XCTAssertTrue(state.processingNewUtterance)
        XCTAssertFalse(state.showsNoKnowledgeWarning)
    }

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
        var state = SuggestionState(currentRequestID: "r1", suggestion: "Meeting-only draft")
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

    func testStreamingPrefixDoesNotExposeSourcesOrPrematureNoEvidenceWarning() {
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
        XCTAssertFalse(state.showsNoKnowledgeWarning)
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

    func testFinalSuggestionsAppendPersistentQuestionAnswerTurns() {
        var state = SuggestionState()

        SuggestionReducer.reduce(&state, .transcriptFinal("What is the rollout plan?"))
        SuggestionReducer.reduce(&state, .requestStarted(requestID: "r1"))
        SuggestionReducer.reduce(
            &state,
            .suggestionFinal(event(requestID: "r1", text: "Ship in two stages."))
        )
        SuggestionReducer.reduce(&state, .transcriptFinal("Who owns the second stage?"))
        SuggestionReducer.reduce(&state, .requestStarted(requestID: "r2"))
        SuggestionReducer.reduce(
            &state,
            .suggestionFinal(event(requestID: "r2", text: "The localization lead."))
        )

        XCTAssertEqual(state.conversationHistory, [
            QuestionAnswerTurn(
                id: "r1:1",
                question: "What is the rollout plan?",
                answer: "Ship in two stages."
            ),
            QuestionAnswerTurn(
                id: "r2:1",
                question: "Who owns the second stage?",
                answer: "The localization lead."
            ),
        ])
    }

    func testFinalUsesItsTriggerTranscriptWhenLaterNoiseArrives() {
        let sessionID = UUID()
        let triggerID = "\(sessionID.uuidString):remote:1:10:1"
        var state = SuggestionState(currentRequestID: "r1")
        SuggestionReducer.reduce(
            &state,
            .transcriptLine(TranscriptSnippet(
                id: triggerID,
                timestampLabel: "10:00:01",
                channel: .remote,
                text: "When would you use group rank?"
            ))
        )
        SuggestionReducer.reduce(
            &state,
            .transcriptLine(TranscriptSnippet(
                id: "\(sessionID.uuidString):remote:20:25:1",
                timestampLabel: "10:00:02",
                channel: .remote,
                text: "Shh."
            ))
        )

        SuggestionReducer.reduce(
            &state,
            .suggestionFinal(event(
                sessionID: sessionID,
                utteranceID: "remote:1:10",
                requestID: "r1",
                text: "Use it to rank within comparable groups."
            ))
        )

        XCTAssertEqual(
            state.conversationHistory.first?.question,
            "When would you use group rank?"
        )
    }

    func testTimestampedFinalStoresAnswerTimelineMetadata() {
        var state = SuggestionState()
        SuggestionReducer.reduce(
            &state,
            .transcriptLine(TranscriptSnippet(
                id: "remote-1",
                timestampLabel: "10:00:01",
                timelineSortKey: 5,
                channel: .remote,
                text: "What is the rollout plan?"
            ))
        )
        SuggestionReducer.reduce(&state, .requestStarted(requestID: "r1"))
        SuggestionReducer.reduce(
            &state,
            .suggestionFinalReceived(
                event(requestID: "r1", text: "Ship in two stages."),
                timestampLabel: "10:00:02"
            )
        )

        XCTAssertEqual(state.conversationHistory.count, 1)
        XCTAssertEqual(
            state.conversationHistory[0].answerTimestampLabel,
            "10:00:02"
        )
        XCTAssertEqual(state.conversationHistory[0].answerTimelineSortKey, 10)
    }

    func testReplayedFinalUpdatesItsTurnWithoutDuplicatingHistory() {
        var state = SuggestionState()
        SuggestionReducer.reduce(&state, .transcriptFinal("What changed?"))
        SuggestionReducer.reduce(&state, .requestStarted(requestID: "r1"))
        SuggestionReducer.reduce(
            &state,
            .suggestionFinal(event(requestID: "r1", text: "First answer."))
        )
        SuggestionReducer.reduce(
            &state,
            .suggestionFinal(event(requestID: "r1", text: "Corrected answer."))
        )

        XCTAssertEqual(state.conversationHistory.count, 1)
        XCTAssertEqual(state.conversationHistory[0].answer, "Corrected answer.")
    }

    func testNewRevisionOfSameAssemblyRemovesSupersededAnswerAndHistory() {
        var state = SuggestionState()
        SuggestionReducer.reduce(
            &state,
            .questionAssembled(
                requestID: "r1",
                assemblyID: "assembly-1",
                revision: 1,
                text: "How do you mine Alpha"
            )
        )
        SuggestionReducer.reduce(
            &state,
            .suggestionFinal(event(
                requestID: "r1",
                text: "Incomplete answer.",
                assemblyID: "assembly-1",
                assemblyRevision: 1,
                assembledQuestion: "How do you mine Alpha"
            ))
        )
        XCTAssertEqual(state.conversationHistory.count, 1)

        SuggestionReducer.reduce(
            &state,
            .questionAssembled(
                requestID: "r2",
                assemblyID: "assembly-1",
                revision: 2,
                text: "How do you mine Alpha\nfrom data selection through submission"
            )
        )

        XCTAssertNil(state.suggestion)
        XCTAssertTrue(state.conversationHistory.isEmpty)
        XCTAssertEqual(
            state.lastRemoteFinal,
            "How do you mine Alpha\nfrom data selection through submission"
        )

        SuggestionReducer.reduce(
            &state,
            .suggestionFinal(event(
                requestID: "r2",
                text: "Complete workflow.",
                assemblyID: "assembly-1",
                assemblyRevision: 2,
                assembledQuestion: "How do you mine Alpha\nfrom data selection through submission"
            ))
        )

        XCTAssertEqual(state.conversationHistory.count, 1)
        XCTAssertEqual(state.conversationHistory[0].id, "assembly-1")
        XCTAssertEqual(
            state.conversationHistory[0].question,
            "How do you mine Alpha\nfrom data selection through submission"
        )
        XCTAssertEqual(state.conversationHistory[0].answer, "Complete workflow.")
    }

    func testStaleAssemblyRevisionCannotMutateCurrentRequest() {
        var state = SuggestionState()
        SuggestionReducer.reduce(
            &state,
            .questionAssembled(
                requestID: "r2",
                assemblyID: "assembly-1",
                revision: 2,
                text: "Complete question"
            )
        )

        SuggestionReducer.reduce(
            &state,
            .suggestionFinal(event(
                requestID: "r2",
                text: "Stale answer",
                assemblyID: "assembly-1",
                assemblyRevision: 1,
                assembledQuestion: "Fragment"
            ))
        )

        XCTAssertNil(state.suggestion)
        XCTAssertTrue(state.conversationHistory.isEmpty)
    }

    func testStaleQuestionAssemblyCannotReplaceCurrentRequestGate() {
        var state = SuggestionState()
        SuggestionReducer.reduce(
            &state,
            .questionAssembled(
                requestID: "r2",
                assemblyID: "assembly-1",
                revision: 2,
                text: "Complete question"
            )
        )

        SuggestionReducer.reduce(
            &state,
            .questionAssembled(
                requestID: "r1",
                assemblyID: "assembly-1",
                revision: 1,
                text: "Fragment"
            )
        )

        XCTAssertEqual(state.currentRequestID, "r2")
        XCTAssertEqual(state.activeAssemblyRevision, 2)
        XCTAssertEqual(state.lastRemoteFinal, "Complete question")
    }

    func testStartingANewMeetingClearsConversationHistory() {
        var state = SuggestionState(
            conversationHistory: [
                QuestionAnswerTurn(id: "r1:1", question: "Old?", answer: "Old."),
            ]
        )

        SuggestionReducer.reduce(&state, .cleared)

        XCTAssertTrue(state.conversationHistory.isEmpty)
    }

    private func event(
        type: String = "suggestion_final",
        sessionID: UUID = UUID(),
        utteranceID: String = "u1",
        requestID: String,
        text: String,
        degraded: Bool = false,
        evidenceStatus: EvidenceStatus = .noKnowledgeEvidence,
        knowledgeSourceIDs: [KnowledgeSourceID] = [],
        generationOrigin: GenerationOrigin = .cloudGrounded,
        llmSucceeded: Bool = true,
        assemblyID: String? = nil,
        assemblyRevision: UInt64? = nil,
        assembledQuestion: String? = nil
    ) -> SuggestionEvent {
        SuggestionEvent.v1(
            type: type,
            sessionID: sessionID,
            utteranceID: utteranceID,
            revision: 1,
            requestID: requestID,
            serviceEmittedMonotonicNanos: 10,
            text: text,
            evidenceStatus: evidenceStatus,
            knowledgeSourceIDs: knowledgeSourceIDs,
            degraded: degraded,
            generationOrigin: generationOrigin,
            llmSucceeded: llmSucceeded,
            endSequence: 12,
            assemblyID: assemblyID,
            assemblyRevision: assemblyRevision,
            assembledQuestion: assembledQuestion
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
