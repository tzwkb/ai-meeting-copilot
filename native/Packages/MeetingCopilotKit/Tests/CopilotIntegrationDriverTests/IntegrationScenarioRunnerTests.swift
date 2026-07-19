import Foundation
import Darwin
import XCTest
import CopilotAudio
import CopilotCore
import CopilotIPC
import CopilotPlatform
import CopilotSupervisor
@testable import CopilotIntegrationDriver

final class IntegrationScenarioRunnerTests: XCTestCase {
    func testRemoteTranscriptCorrelationRequiresFullContainment() {
        XCTAssertTrue(RemoteTranscriptRangeMatcher.matches(
            observedStart: 110,
            observedEnd: 120,
            turnStart: 100,
            turnEnd: 130
        ))
        XCTAssertFalse(RemoteTranscriptRangeMatcher.matches(
            observedStart: 90,
            observedEnd: 110,
            turnStart: 100,
            turnEnd: 130
        ))
        XCTAssertFalse(RemoteTranscriptRangeMatcher.matches(
            observedStart: 120,
            observedEnd: 140,
            turnStart: 100,
            turnEnd: 130
        ))
        XCTAssertFalse(RemoteTranscriptRangeMatcher.matches(
            observedStart: 90,
            observedEnd: 140,
            turnStart: 100,
            turnEnd: 130
        ))
    }

    func testRealEndpointBoundaryAddsFourHundredMillisecondsOfSilence() {
        XCTAssertEqual(RealEndpointTurnBoundary.trailingSilenceFrameCount, 20)
        XCTAssertEqual(RealEndpointTurnBoundary.microphoneTrailingSilenceFrameCount, 20)
        XCTAssertEqual(
            RealEndpointTurnBoundary.trailingSilenceFrameCount * Int(AudioFrame.durationNanos),
            400_000_000
        )
    }

    func testSpeakableSentenceDetectorAcceptsUnicodeEllipsis() {
        XCTAssertTrue(SpeakableSentenceDetector.containsCompleteSentence("先给出临时建议…"))
        XCTAssertFalse(SpeakableSentenceDetector.containsCompleteSentence("先给出临时建议"))
    }

    func testLatencyGateAuditsProvisionalSeparatelyFromFinal() async throws {
        let recorder = ScenarioEventRecorder()
        let requestID = "request-provisional"
        await recorder.beginRequest(
            requestID: requestID,
            startNanos: 1,
            providerIDs: ["llm": "fixture"],
            modelIDs: ["llm": "fixture"],
            fake: true,
            languageCountKey: nil,
            noEvidence: false
        )
        await recorder.record(try retrievalEvent(
            requestID: requestID,
            status: "started",
            sourceIDs: []
        ))
        await recorder.record(try retrievalEvent(
            requestID: requestID,
            status: "complete",
            sourceIDs: ["S1"]
        ))
        await recorder.record(try evidenceEvent(requestID: requestID))
        let sessionID = UUID()
        await recorder.record(.suggestionDelta(.v1(
            type: "suggestion_delta",
            sessionID: sessionID,
            utteranceID: "remote:1:1",
            revision: 1,
            requestID: requestID,
            serviceEmittedMonotonicNanos: 2,
            text: "Grounded provisional…",
            evidenceStatus: .grounded,
            knowledgeSourceIDs: [.s1],
            endSequence: 1
        )))
        await recorder.record(.suggestionFinal(.v1(
            type: "suggestion_final",
            sessionID: sessionID,
            utteranceID: "remote:1:1",
            revision: 1,
            requestID: requestID,
            serviceEmittedMonotonicNanos: 3,
            text: "Final without evidence.",
            evidenceStatus: .noKnowledgeEvidence,
            endSequence: 1
        )))

        let records = await recorder.records(requestIDs: [requestID])
        let record = try XCTUnwrap(records.first)
        XCTAssertEqual(record.counts["latency_sample_provisional"], 1)
        XCTAssertEqual(record.counts["latency_sample_final"], 0)
        XCTAssertEqual(record.counts["external_source_count"], 1)
        XCTAssertEqual(record.counts["provisional_external_source_count"], 1)
        XCTAssertEqual(record.counts["final_external_source_count"], 0)
        XCTAssertEqual(record.counts["citation_integrity_checks"], 1)
        XCTAssertEqual(record.counts["provisional_citation_integrity_checks"], 1)
        XCTAssertEqual(record.counts["final_citation_integrity_checks"], 1)
        XCTAssertEqual(record.counts["no_evidence_expectation_mismatches"], 0)
        XCTAssertEqual(record.counts["provisional_no_evidence_expectation_mismatches"], 0)
        XCTAssertEqual(record.counts["final_no_evidence_expectation_mismatches"], 1)
        XCTAssertEqual(record.status, "failed")
        XCTAssertTrue(record.degraded)
    }

    func testFabricatedProvisionalCitationCannotBeHiddenByCleanFinal() async throws {
        let recorder = ScenarioEventRecorder()
        let requestID = "request-fabricated-provisional"
        await recorder.beginRequest(
            requestID: requestID,
            startNanos: 1,
            providerIDs: ["llm": "fixture"],
            modelIDs: ["llm": "fixture"],
            fake: true,
            languageCountKey: nil,
            noEvidence: false
        )
        await recorder.record(try retrievalEvent(
            requestID: requestID,
            status: "complete",
            sourceIDs: ["S1"]
        ))
        await recorder.record(try evidenceEvent(requestID: requestID))
        let sessionID = UUID()
        await recorder.record(.suggestionDelta(.v1(
            type: "suggestion_delta",
            sessionID: sessionID,
            utteranceID: "remote:1:1",
            revision: 1,
            requestID: requestID,
            serviceEmittedMonotonicNanos: 2,
            text: "Fabricated provisional.",
            evidenceStatus: .grounded,
            knowledgeSourceIDs: [.s2],
            endSequence: 1
        )))
        await recorder.record(.suggestionFinal(.v1(
            type: "suggestion_final",
            sessionID: sessionID,
            utteranceID: "remote:1:1",
            revision: 1,
            requestID: requestID,
            serviceEmittedMonotonicNanos: 3,
            text: "Grounded final.",
            evidenceStatus: .grounded,
            knowledgeSourceIDs: [.s1],
            endSequence: 1
        )))

        let records = await recorder.records(requestIDs: [requestID])
        let record = try XCTUnwrap(records.first)
        XCTAssertEqual(record.fabricatedCitationCount, 1)
        XCTAssertEqual(record.counts["provisional_fabricated_citation_findings"], 1)
        XCTAssertEqual(record.counts["final_fabricated_citation_findings"], 0)
        XCTAssertEqual(record.status, "failed")
    }

    func testDistinctQualityFinalIsAuditedAsRefinementNotDuplicate() async throws {
        let recorder = ScenarioEventRecorder()
        let requestID = "request-quality-refinement"
        await recorder.beginRequest(
            requestID: requestID,
            startNanos: 1,
            providerIDs: ["llm": "fixture"],
            modelIDs: ["llm": "fixture"],
            fake: true,
            languageCountKey: nil,
            noEvidence: false
        )
        await recorder.record(try retrievalEvent(
            requestID: requestID,
            status: "complete",
            sourceIDs: ["S1"]
        ))
        await recorder.record(try evidenceEvent(requestID: requestID))
        let sessionID = UUID()
        let first = SuggestionEvent.v1(
            type: "suggestion_final",
            sessionID: sessionID,
            utteranceID: "remote:1:1",
            revision: 1,
            requestID: requestID,
            serviceEmittedMonotonicNanos: 2,
            text: "Fast grounded final.",
            evidenceStatus: .grounded,
            knowledgeSourceIDs: [.s1],
            endSequence: 1
        )
        let refinement = SuggestionEvent.v1(
            type: "suggestion_final",
            sessionID: sessionID,
            utteranceID: "remote:1:1",
            revision: 1,
            requestID: requestID,
            serviceEmittedMonotonicNanos: 3,
            text: "Materially improved grounded final.",
            evidenceStatus: .grounded,
            knowledgeSourceIDs: [.s1],
            generationPass: .quality,
            endSequence: 1
        )

        await recorder.record(.suggestionFinal(first))
        await recorder.record(.suggestionFinal(refinement))

        let records = await recorder.records(requestIDs: [requestID])
        let record = try XCTUnwrap(records.first)
        let duplicateCount = await recorder.duplicateSuggestionFinalCount
        XCTAssertEqual(duplicateCount, 0)
        XCTAssertEqual(record.counts["generation_final_events"], 2)
        XCTAssertEqual(record.counts["initial_final_events"], 1)
        XCTAssertEqual(record.counts["quality_refinement_events"], 1)
        XCTAssertEqual(record.counts["complete_sentence_audits"], 2)
        XCTAssertEqual(record.counts["initial_llm_attempts"], 1)
        XCTAssertEqual(record.counts["initial_llm_successes"], 1)
        XCTAssertEqual(record.counts["quality_llm_attempts"], 1)
        XCTAssertEqual(record.counts["quality_llm_successes"], 1)
        XCTAssertEqual(record.counts["final_correctness_audits"], 2)
        XCTAssertEqual(record.status, "complete")
    }

    func testIncompleteFinalIsAnomalyAndCannotCompleteRequest() async throws {
        let recorder = ScenarioEventRecorder()
        let requestID = "request-incomplete-final"
        await recorder.beginRequest(
            requestID: requestID,
            startNanos: 1,
            providerIDs: ["llm": "fixture"],
            modelIDs: ["llm": "fixture"],
            fake: true,
            languageCountKey: nil,
            noEvidence: true
        )
        await recorder.record(.suggestionFinal(.v1(
            type: "suggestion_final",
            sessionID: UUID(),
            utteranceID: "remote:1:1",
            revision: 1,
            requestID: requestID,
            serviceEmittedMonotonicNanos: 2,
            text: "unfinished provider text",
            evidenceStatus: .noKnowledgeEvidence,
            endSequence: 1
        )))

        let records = await recorder.records(requestIDs: [requestID])
        let incompleteCount = await recorder.incompleteSuggestionFinalCount
        let anomalyCount = await recorder.protocolAnomalyCount
        let anomalyCounts = await recorder.protocolAnomalyCounts
        XCTAssertTrue(records.isEmpty)
        XCTAssertEqual(incompleteCount, 1)
        XCTAssertEqual(anomalyCount, 1)
        XCTAssertEqual(anomalyCounts["incomplete_suggestion_final"], 1)
    }

    func testSecondInitialFinalIsRejectedInsteadOfMaskingFirstProof() async throws {
        let recorder = ScenarioEventRecorder()
        let requestID = "request-second-initial"
        await recorder.beginRequest(
            requestID: requestID,
            startNanos: 1,
            providerIDs: ["llm": "fixture"],
            modelIDs: ["llm": "fixture"],
            fake: true,
            languageCountKey: nil,
            noEvidence: true
        )
        for text in ["First complete answer.", "Second complete answer."] {
            await recorder.record(.suggestionFinal(.v1(
                type: "suggestion_final",
                sessionID: UUID(),
                utteranceID: "remote:1:1",
                revision: 1,
                requestID: requestID,
                serviceEmittedMonotonicNanos: 2,
                text: text,
                evidenceStatus: .noKnowledgeEvidence,
                generationPass: .initial,
                endSequence: 1
            )))
        }

        let records = await recorder.records(requestIDs: [requestID])
        let record = try XCTUnwrap(records.first)
        let duplicateCount = await recorder.duplicateSuggestionFinalCount
        XCTAssertEqual(record.counts["initial_final_events"], 1)
        XCTAssertEqual(record.counts["initial_llm_attempts"], 1)
        XCTAssertEqual(record.counts["initial_llm_successes"], 1)
        XCTAssertEqual(duplicateCount, 1)
    }

    func testScannerPendingDoesNotMarkOtherwiseHealthyRequestDegraded() async throws {
        let recorder = ScenarioEventRecorder()
        let requestID = "request-scanner-pending"
        await recorder.beginRequest(
            requestID: requestID,
            startNanos: 1,
            providerIDs: ["llm": "provider"],
            modelIDs: ["llm": "model"],
            fake: false,
            languageCountKey: nil,
            noEvidence: true
        )
        await recorder.record(try retrievalEvent(
            requestID: requestID,
            status: "started",
            sourceIDs: []
        ))
        await recorder.record(try retrievalEvent(
            requestID: requestID,
            status: "complete",
            sourceIDs: []
        ))
        await recorder.record(try emptyEvidenceEvent(requestID: requestID))
        await recorder.record(.suggestionFinal(.v1(
            type: "suggestion_final",
            sessionID: UUID(),
            utteranceID: "remote:1:1",
            revision: 1,
            requestID: requestID,
            serviceEmittedMonotonicNanos: 2,
            text: "Complete answer.",
            evidenceStatus: .noKnowledgeEvidence,
            endSequence: 1
        )))

        let records = await recorder.records(requestIDs: [requestID])
        let record = try XCTUnwrap(records.first)
        XCTAssertFalse(record.degraded)
        XCTAssertEqual(record.scannerFindingCount, 1)
        XCTAssertEqual(record.counts["scanner_verification_missing"], 1)
    }

    func testRecorderPersistsOnlyContentFreeRetrievalDiagnostic() async throws {
        let recorder = ScenarioEventRecorder()
        let requestID = "request-retrieval-diagnostic"
        await recorder.beginRequest(
            requestID: requestID,
            startNanos: 1,
            providerIDs: ["llm": "fixture"],
            modelIDs: ["llm": "fixture"],
            fake: true,
            languageCountKey: nil,
            noEvidence: true
        )
        await recorder.record(try retrievalEvent(
            requestID: requestID,
            status: "started",
            sourceIDs: []
        ))
        await recorder.record(try retrievalEvent(
            requestID: requestID,
            status: "complete",
            sourceIDs: [],
            diagnostic: true
        ))
        await recorder.record(try emptyEvidenceEvent(requestID: requestID))
        await recorder.record(.suggestionFinal(.v1(
            type: "suggestion_final",
            sessionID: UUID(),
            utteranceID: "remote:1:1",
            revision: 1,
            requestID: requestID,
            serviceEmittedMonotonicNanos: 2,
            text: "Complete answer.",
            evidenceStatus: .noKnowledgeEvidence,
            endSequence: 1
        )))

        let records = await recorder.records(requestIDs: [requestID])
        let record = try XCTUnwrap(records.first)
        XCTAssertEqual(record.retrievalQuerySHA256, String(repeating: "a", count: 64))
        XCTAssertEqual(record.retrievalSnapshotSHA256, String(repeating: "b", count: 64))
        XCTAssertEqual(record.retrievalDenseTopScore, 0.78)
        XCTAssertEqual(record.retrievalSparseTopScore, 0.8)
        XCTAssertEqual(record.retrievalGatePassed, false)
        let encoded = String(decoding: try JSONEncoder().encode(record), as: UTF8.self)
        XCTAssertFalse(encoded.contains("private launch phrase"))
    }

    func testLateFinalAfterTimeoutIsNotProtocolDuplicate() async throws {
        let recorder = ScenarioEventRecorder()
        let requestID = "request-timeout"
        await recorder.beginRequest(
            requestID: requestID,
            startNanos: 1,
            providerIDs: ["llm": "fixture"],
            modelIDs: ["llm": "fixture"],
            fake: true,
            languageCountKey: nil,
            noEvidence: false
        )
        await recorder.failRequest(requestID: requestID, endNanos: 2, status: "failed")
        await recorder.record(.suggestionFinal(.v1(
            type: "suggestion_final",
            sessionID: UUID(),
            utteranceID: "remote:1:1",
            revision: 1,
            requestID: requestID,
            serviceEmittedMonotonicNanos: 3,
            text: "Late final.",
            evidenceStatus: .noKnowledgeEvidence,
            endSequence: 1
        )))

        let duplicateCount = await recorder.duplicateSuggestionFinalCount
        let lateCount = await recorder.lateSuggestionFinalCount
        let anomalyCounts = await recorder.protocolAnomalyCounts
        XCTAssertEqual(duplicateCount, 0)
        XCTAssertEqual(lateCount, 1)
        XCTAssertEqual(anomalyCounts["late_suggestion_final"], 1)
    }

    func testOrphanFinalIsBoundToContentFreeProtocolAnomalyReport() async throws {
        let recorder = ScenarioEventRecorder()
        await recorder.record(.suggestionFinal(.v1(
            type: "suggestion_final",
            sessionID: UUID(),
            utteranceID: "remote:1:1",
            revision: 1,
            requestID: "unknown-request",
            serviceEmittedMonotonicNanos: 2,
            text: "Orphan final.",
            evidenceStatus: .noKnowledgeEvidence,
            endSequence: 1
        )))

        let anomalyCounts = await recorder.protocolAnomalyCounts
        XCTAssertEqual(anomalyCounts["orphan_suggestion_final"], 1)
        XCTAssertEqual(anomalyCounts.values.reduce(0, +), 1)
    }

    func testPendingRequestCountsEveryRemoteFinalObservedDuringWait() async throws {
        let recorder = ScenarioEventRecorder()
        let requestID = "request-remote-finals"
        await recorder.beginRequest(
            requestID: requestID,
            startNanos: 1,
            providerIDs: ["llm": "fixture"],
            modelIDs: ["llm": "fixture"],
            fake: true,
            languageCountKey: nil,
            noEvidence: true
        )
        await recorder.record(try remoteTranscriptEvent(sequence: 1))
        await recorder.record(try remoteTranscriptEvent(sequence: 2))
        await recorder.failRequest(requestID: requestID, endNanos: 3, status: "failed")

        let records = await recorder.records(requestIDs: [requestID])
        XCTAssertEqual(records.first?.counts["remote_transcript_final_count"], 2)
    }

    func testPendingManualRequestCountsContentFreeAutoRequestLifecycle() async throws {
        let recorder = ScenarioEventRecorder()
        let requestID = "request-manual"
        await recorder.beginRequest(
            requestID: requestID,
            startNanos: 1,
            providerIDs: ["llm": "fixture"],
            modelIDs: ["llm": "fixture"],
            fake: true,
            languageCountKey: nil,
            noEvidence: true
        )
        await recorder.record(try retrievalEvent(
            requestID: "request-auto",
            status: "started",
            sourceIDs: []
        ))
        await recorder.record(try retrievalEvent(
            requestID: "request-auto",
            status: "complete",
            sourceIDs: []
        ))
        await recorder.record(.suggestionDelta(.v1(
            type: "suggestion_delta",
            sessionID: UUID(),
            utteranceID: "remote:1:1",
            revision: 1,
            requestID: "request-auto",
            serviceEmittedMonotonicNanos: 2,
            text: "Auto provisional…",
            evidenceStatus: .noKnowledgeEvidence,
            generationOrigin: .localProvisional,
            llmAttempted: false,
            llmSucceeded: false,
            endSequence: 1
        )))
        await recorder.failRequest(requestID: requestID, endNanos: 3, status: "failed")

        let records = await recorder.records(requestIDs: [requestID])
        let counts = try XCTUnwrap(records.first?.counts)
        XCTAssertEqual(counts["other_request_retrieval_started_count"], 1)
        XCTAssertEqual(counts["other_request_retrieval_complete_count"], 1)
        XCTAssertEqual(counts["other_request_suggestion_delta_count"], 1)
        XCTAssertEqual(counts["other_request_suggestion_final_count"], 0)
    }

    func testRealEndpointAutoLifecycleAliasesToMeasuredRequestBeforeCorrelationAndWait()
        async throws
    {
        let recorder = ScenarioEventRecorder()
        let measuredRequestID = "request-measured"
        let automaticRequestID = "request-automatic"
        await recorder.beginRequest(
            requestID: measuredRequestID,
            startNanos: 1,
            providerIDs: ["llm": "provider"],
            modelIDs: ["llm": "model"],
            fake: false,
            languageCountKey: "language_en",
            noEvidence: true
        )

        await recorder.record(try retrievalEvent(
            requestID: automaticRequestID,
            status: "started",
            sourceIDs: []
        ))
        await recorder.markRemoteTranscriptCorrelation(requestID: measuredRequestID)
        await recorder.record(try retrievalEvent(
            requestID: automaticRequestID,
            status: "complete",
            sourceIDs: []
        ))
        await recorder.record(try emptyEvidenceEvent(requestID: automaticRequestID))
        await recorder.record(.suggestionDelta(.v1(
            type: "suggestion_delta",
            sessionID: UUID(),
            utteranceID: "remote:1:1",
            revision: 1,
            requestID: automaticRequestID,
            serviceEmittedMonotonicNanos: 2,
            text: "Fast draft…",
            evidenceStatus: .noKnowledgeEvidence,
            generationOrigin: .localProvisional,
            llmAttempted: false,
            llmSucceeded: false,
            endSequence: 1
        )))
        await recorder.record(.suggestionFinal(.v1(
            type: "suggestion_final",
            sessionID: UUID(),
            utteranceID: "remote:1:1",
            revision: 1,
            requestID: automaticRequestID,
            serviceEmittedMonotonicNanos: 3,
            text: "Cloud answer.",
            evidenceStatus: .noKnowledgeEvidence,
            endSequence: 1
        )))

        let completedBeforeWait = await recorder.hasCompletedRequest(
            requestID: measuredRequestID
        )
        let completedRecords = await recorder.records(requestIDs: [measuredRequestID])
        let record = try XCTUnwrap(completedRecords.first)
        XCTAssertTrue(completedBeforeWait)
        XCTAssertEqual(record.correlationID, measuredRequestID)
        XCTAssertEqual(record.counts["query_embedding_calls"], 1)
        XCTAssertEqual(record.counts["retrieval_generations"], 1)
        XCTAssertEqual(record.counts["generation_delta_events"], 1)
        XCTAssertEqual(record.counts["initial_final_events"], 1)
        XCTAssertEqual(record.counts["quality_refinement_events"], 0)
        assertNoOtherRequestEvents(record.counts)
    }

    func testRealEndpointAutoFinalBeforeAccurateAnchorUsesDeferredExactTiming()
        async throws
    {
        let recorder = ScenarioEventRecorder()
        let measuredRequestID = "request-measured-before-anchor"
        let automaticRequestID = "request-automatic-before-anchor"
        await recorder.reserveRequest(
            requestID: measuredRequestID,
            providerIDs: ["llm": "provider"],
            modelIDs: ["llm": "model"],
            fake: false,
            languageCountKey: "language_en",
            noEvidence: true
        )

        await recorder.record(try remoteTranscriptEvent(sequence: 10))
        await recorder.record(try retrievalEvent(
            requestID: automaticRequestID,
            status: "started",
            sourceIDs: []
        ))
        await recorder.record(try retrievalEvent(
            requestID: automaticRequestID,
            status: "complete",
            sourceIDs: []
        ))
        await recorder.record(try emptyEvidenceEvent(requestID: automaticRequestID))
        await recorder.record(.suggestionFinal(.v1(
            type: "suggestion_final",
            sessionID: UUID(),
            utteranceID: "remote:10:10",
            revision: 1,
            requestID: automaticRequestID,
            serviceEmittedMonotonicNanos: 11,
            text: "Answer before stream completion.",
            evidenceStatus: .noKnowledgeEvidence,
            endSequence: 10
        )))

        let completedBeforeAnchor = await recorder.hasCompletedRequest(
            requestID: measuredRequestID
        )
        XCTAssertFalse(completedBeforeAnchor)
        let accurateAnchor = DispatchTime.now().uptimeNanoseconds
        await recorder.anchorRequest(
            requestID: measuredRequestID,
            startNanos: accurateAnchor
        )
        await recorder.markRemoteTranscriptCorrelation(requestID: measuredRequestID)

        let completedAfterAnchor = await recorder.hasCompletedRequest(
            requestID: measuredRequestID
        )
        let records = await recorder.records(requestIDs: [measuredRequestID])
        let record = try XCTUnwrap(records.first)
        XCTAssertTrue(completedAfterAnchor)
        XCTAssertEqual(record.lastValidRemoteSampleNanos, accurateAnchor)
        XCTAssertEqual(record.counts["remote_transcript_final_count"], 1)
        XCTAssertEqual(record.counts["remote_final_correlation_checks"], 1)
        XCTAssertEqual(record.counts["retrieval_generations"], 1)
        XCTAssertEqual(record.counts["initial_final_events"], 1)
        assertNoOtherRequestEvents(record.counts)
    }

    func testLatestAutomaticLifecycleReplacesEarlierSegmentWithinMeasuredTurn()
        async throws
    {
        let recorder = ScenarioEventRecorder()
        let measuredRequestID = "request-measured-multisegment"
        let firstAutomaticID = "request-automatic-segment-one"
        let secondAutomaticID = "request-automatic-segment-two"
        await recorder.beginRequest(
            requestID: measuredRequestID,
            startNanos: 1,
            providerIDs: ["llm": "provider"],
            modelIDs: ["llm": "model"],
            fake: false,
            languageCountKey: "language_en",
            noEvidence: true
        )

        await recorder.record(try remoteTranscriptEvent(sequence: 10))
        await recorder.record(try retrievalEvent(
            requestID: firstAutomaticID,
            status: "started",
            sourceIDs: []
        ))
        await recorder.record(try retrievalEvent(
            requestID: firstAutomaticID,
            status: "complete",
            sourceIDs: []
        ))
        await recorder.record(try emptyEvidenceEvent(requestID: firstAutomaticID))
        await recorder.record(.suggestionFinal(.v1(
            type: "suggestion_final",
            sessionID: UUID(),
            utteranceID: "remote:10:10",
            revision: 1,
            requestID: firstAutomaticID,
            serviceEmittedMonotonicNanos: 11,
            text: "First segment answer.",
            evidenceStatus: .noKnowledgeEvidence,
            endSequence: 10
        )))

        await recorder.record(try remoteTranscriptEvent(sequence: 20))
        await recorder.record(try retrievalEvent(
            requestID: secondAutomaticID,
            status: "started",
            sourceIDs: []
        ))
        await recorder.record(try retrievalEvent(
            requestID: secondAutomaticID,
            status: "complete",
            sourceIDs: []
        ))
        await recorder.record(try emptyEvidenceEvent(requestID: secondAutomaticID))
        await recorder.record(.suggestionFinal(.v1(
            type: "suggestion_final",
            sessionID: UUID(),
            utteranceID: "remote:20:20",
            revision: 1,
            requestID: secondAutomaticID,
            serviceEmittedMonotonicNanos: 21,
            text: "Second segment answer.",
            evidenceStatus: .noKnowledgeEvidence,
            endSequence: 20
        )))

        let records = await recorder.records(requestIDs: [measuredRequestID])
        let record = try XCTUnwrap(records.first)
        let anomalyCounts = await recorder.protocolAnomalyCounts
        XCTAssertEqual(record.counts["remote_transcript_final_count"], 2)
        XCTAssertEqual(record.counts["query_embedding_calls"], 1)
        XCTAssertEqual(record.counts["retrieval_generations"], 1)
        XCTAssertEqual(record.counts["initial_final_events"], 1)
        XCTAssertEqual(record.counts["generation_final_events"], 1)
        XCTAssertEqual(anomalyCounts.values.reduce(0, +), 0)
        assertNoOtherRequestEvents(record.counts)
    }

    func testLateKnownAutoEventsStayWithPreviousTurnAndDoNotBindNextTurn() async throws {
        let recorder = ScenarioEventRecorder()
        let firstMeasuredID = "request-measured-1"
        let firstAutomaticID = "request-automatic-1"
        await recorder.beginRequest(
            requestID: firstMeasuredID,
            startNanos: 1,
            providerIDs: ["llm": "provider"],
            modelIDs: ["llm": "model"],
            fake: false,
            languageCountKey: "language_en",
            noEvidence: true
        )
        await recorder.record(try remoteTranscriptEvent(sequence: 1))
        await recorder.record(try retrievalEvent(
            requestID: firstAutomaticID,
            status: "started",
            sourceIDs: []
        ))
        await recorder.record(try retrievalEvent(
            requestID: firstAutomaticID,
            status: "complete",
            sourceIDs: []
        ))
        await recorder.record(try emptyEvidenceEvent(requestID: firstAutomaticID))
        await recorder.record(.suggestionFinal(.v1(
            type: "suggestion_final",
            sessionID: UUID(),
            utteranceID: "remote:1:1",
            revision: 1,
            requestID: firstAutomaticID,
            serviceEmittedMonotonicNanos: 2,
            text: "First initial answer.",
            evidenceStatus: .noKnowledgeEvidence,
            generationPass: .initial,
            endSequence: 1
        )))

        let secondMeasuredID = "request-measured-2"
        let secondAutomaticID = "request-automatic-2"
        await recorder.beginRequest(
            requestID: secondMeasuredID,
            startNanos: 3,
            providerIDs: ["llm": "provider"],
            modelIDs: ["llm": "model"],
            fake: false,
            languageCountKey: "language_en",
            noEvidence: true
        )
        await recorder.record(try remoteTranscriptEvent(sequence: 2))
        await recorder.record(.suggestionFinal(.v1(
            type: "suggestion_final",
            sessionID: UUID(),
            utteranceID: "remote:1:1",
            revision: 1,
            requestID: firstAutomaticID,
            serviceEmittedMonotonicNanos: 4,
            text: "First quality answer.",
            evidenceStatus: .noKnowledgeEvidence,
            generationPass: .quality,
            endSequence: 1
        )))
        await recorder.record(try retrievalEvent(
            requestID: secondAutomaticID,
            status: "started",
            sourceIDs: []
        ))
        await recorder.record(try retrievalEvent(
            requestID: secondAutomaticID,
            status: "complete",
            sourceIDs: []
        ))
        await recorder.record(try emptyEvidenceEvent(requestID: secondAutomaticID))
        await recorder.record(.suggestionFinal(.v1(
            type: "suggestion_final",
            sessionID: UUID(),
            utteranceID: "remote:2:2",
            revision: 1,
            requestID: secondAutomaticID,
            serviceEmittedMonotonicNanos: 5,
            text: "Second initial answer.",
            evidenceStatus: .noKnowledgeEvidence,
            generationPass: .initial,
            endSequence: 2
        )))

        let records = await recorder.records(
            requestIDs: [firstMeasuredID, secondMeasuredID]
        )
        let first = try XCTUnwrap(records.first)
        let second = try XCTUnwrap(records.last)
        XCTAssertEqual(first.counts["retrieval_generations"], 1)
        XCTAssertEqual(first.counts["remote_transcript_final_count"], 1)
        XCTAssertEqual(first.counts["initial_final_events"], 1)
        XCTAssertEqual(first.counts["quality_refinement_events"], 1)
        XCTAssertEqual(second.counts["retrieval_generations"], 1)
        XCTAssertEqual(second.counts["remote_transcript_final_count"], 1)
        XCTAssertEqual(second.counts["initial_final_events"], 1)
        XCTAssertEqual(second.counts["quality_refinement_events"], 0)
        assertNoOtherRequestEvents(first.counts)
        assertNoOtherRequestEvents(second.counts)
    }

    func testRealEndpointRequestWithoutAutoStartTimesOutWithoutLateBinding() async throws {
        let recorder = ScenarioEventRecorder()
        let measuredRequestID = "request-missing-auto"
        await recorder.beginRequest(
            requestID: measuredRequestID,
            startNanos: 1,
            providerIDs: ["llm": "provider"],
            modelIDs: ["llm": "model"],
            fake: false,
            languageCountKey: "language_en",
            noEvidence: true
        )
        await recorder.markRemoteTranscriptCorrelation(requestID: measuredRequestID)
        await recorder.failRequest(
            requestID: measuredRequestID,
            endNanos: 2,
            status: "failed"
        )
        await recorder.record(try retrievalEvent(
            requestID: "request-too-late",
            status: "started",
            sourceIDs: []
        ))

        let completedRecords = await recorder.records(requestIDs: [measuredRequestID])
        let record = try XCTUnwrap(completedRecords.first)
        XCTAssertEqual(record.status, "failed")
        XCTAssertTrue(record.degraded)
        XCTAssertEqual(record.counts["timeout_events"], 1)
        XCTAssertEqual(record.counts["retrieval_generations"], 0)
        XCTAssertEqual(record.counts["initial_final_events"], 0)
        assertNoOtherRequestEvents(record.counts)
    }

    func testExactRepeatedFinalRemainsProtocolDuplicate() async throws {
        let recorder = ScenarioEventRecorder()
        let requestID = "request-exact-duplicate"
        await recorder.beginRequest(
            requestID: requestID,
            startNanos: 1,
            providerIDs: ["llm": "fixture"],
            modelIDs: ["llm": "fixture"],
            fake: true,
            languageCountKey: nil,
            noEvidence: true
        )
        let final = SuggestionEvent.v1(
            type: "suggestion_final",
            sessionID: UUID(),
            utteranceID: "remote:1:1",
            revision: 1,
            requestID: requestID,
            serviceEmittedMonotonicNanos: 2,
            text: "No evidence final.",
            evidenceStatus: .noKnowledgeEvidence,
            endSequence: 1
        )

        await recorder.record(.suggestionFinal(final))
        await recorder.record(.suggestionFinal(final))

        let duplicateCount = await recorder.duplicateSuggestionFinalCount
        let lateCount = await recorder.lateSuggestionFinalCount
        XCTAssertEqual(duplicateCount, 1)
        XCTAssertEqual(lateCount, 0)
    }

    func testAllDeterministicExcludesRealEndpointAndPercentileNeedsThirtyRuns() async throws {
        let executor = RecordingScenarioExecutor()
        let runner = IntegrationScenarioRunner(executor: executor)
        let report = try await runner.run(scenario: .allDeterministic, repetitions: 1)
        XCTAssertFalse(executor.scenarios.contains(.realEndpoint))
        XCTAssertNil(report.readyP95Milliseconds)
        XCTAssertEqual(report.measuredRepetitions, 1)
        XCTAssertEqual(report.requests.count, 1)
        XCTAssertNil(report.soakWorkload)
        XCTAssertNil(report.runNonce)
        let reportObject = try XCTUnwrap(
            JSONSerialization.jsonObject(with: JSONEncoder().encode(report))
                as? [String: Any]
        )
        XCTAssertNil(reportObject["run_nonce"])
    }

    func testRealEndpointReplaysOneWarmupTurnFiveTimesAndExcludesWarmupRecords() async throws {
        let executor = WarmupRecordingScenarioExecutor()
        let runner = IntegrationScenarioRunner(executor: executor)

        let report = try await runner.run(scenario: .realEndpoint, repetitions: 1)

        XCTAssertEqual(executor.requestCounts, [1, 1, 1, 1, 1, 100])
        XCTAssertEqual(report.warmupRepetitions, 5)
        XCTAssertEqual(report.measuredRepetitions, 1)
        XCTAssertEqual(report.requests.count, 100)
        XCTAssertTrue(report.requests.allSatisfy {
            $0.correlationID.hasPrefix("execution-6-request-")
        })
        XCTAssertEqual(report.launchMode, .sourceDebug)
        XCTAssertEqual(report.runtimeValidationStatus, .provisionalUnvalidated)
        XCTAssertFalse(report.releaseEligible)
        XCTAssertEqual(report.runNonce, String(repeating: "a", count: 64))
        let reportObject = try XCTUnwrap(
            JSONSerialization.jsonObject(with: JSONEncoder().encode(report))
                as? [String: Any]
        )
        XCTAssertEqual(
            reportObject["run_nonce"] as? String,
            String(repeating: "a", count: 64)
        )
    }

    func testMeasuredProtocolAnomaliesAreEncodedInContentFreeReport() async throws {
        let executor = WarmupRecordingScenarioExecutor()
        executor.protocolAnomalyCounts = [
            "duplicate_suggestion_final": 0,
            "late_suggestion_final": 2,
            "orphan_suggestion_final": 1,
            "incomplete_suggestion_final": 1,
        ]
        let report = try await IntegrationScenarioRunner(executor: executor).run(
            scenario: .realEndpoint,
            repetitions: 1
        )

        XCTAssertEqual(report.protocolAnomalyCounts["late_suggestion_final"], 2)
        let object = try XCTUnwrap(
            JSONSerialization.jsonObject(with: JSONEncoder().encode(report))
                as? [String: Any]
        )
        let counts = try XCTUnwrap(object["protocol_anomaly_counts"] as? [String: Int])
        XCTAssertEqual(counts["orphan_suggestion_final"], 1)
        XCTAssertFalse(String(describing: counts).contains("Orphan final."))
    }

    func testRealEndpointRuntimeModeRequiresCompatibleServiceRoot() throws {
        let required = [
            "--scenario", "real-endpoint",
            "--fixture-manifest", "/tmp/fixture.json",
            "--provider-id", "provider-reference",
            "--keychain-service", "keychain-reference",
            "--failure-report", "/tmp/native.failure.json",
            "--run-nonce", String(repeating: "a", count: 64),
        ]
        XCTAssertThrowsError(try IntegrationDriverOptions.parse(
            required + [
                "--runtime-mode", "source-debug",
                "--credential-source", "local_file",
            ]
        ))
        XCTAssertThrowsError(try IntegrationDriverOptions.parse(
            required + [
                "--runtime-mode", "bundled-release",
                "--service-root", "/tmp/repository/python-service",
                "--credential-source", "keychain",
            ]
        ))
#if DEBUG
        let source = try IntegrationDriverOptions.parse(required + [
            "--runtime-mode", "source-debug",
            "--service-root", "/tmp/repository/python-service",
            "--credential-source", "local_file",
        ])
        XCTAssertEqual(source.runtimeMode, .sourceDebug)
        XCTAssertEqual(source.repositoryRoot?.path, "/tmp/repository")
#else
        XCTAssertThrowsError(try IntegrationDriverOptions.parse(required + [
            "--runtime-mode", "source-debug",
            "--service-root", "/tmp/repository/python-service",
            "--credential-source", "local_file",
        ]))
#endif
        let bundled = try IntegrationDriverOptions.parse(
            required + [
                "--runtime-mode", "bundled-release",
                "--credential-source", "keychain",
            ]
        )
        XCTAssertEqual(bundled.runtimeMode, .bundledRelease)
        XCTAssertNil(bundled.repositoryRoot)
    }

    func testCredentialSourceIsRequiredOnlyForRealEndpointAndStrictlyParsed() throws {
        let realEndpoint = [
            "--scenario", "real-endpoint",
            "--fixture-manifest", "/tmp/fixture.json",
            "--provider-id", "deepseek",
            "--keychain-service", "com.tzwkb.meetingcopilot.diagnostic",
            "--failure-report", "/tmp/native.failure.json",
            "--run-nonce", String(repeating: "a", count: 64),
            "--runtime-mode", "bundled-release",
        ]
        XCTAssertThrowsError(try IntegrationDriverOptions.parse(realEndpoint))
        XCTAssertThrowsError(try IntegrationDriverOptions.parse(
            realEndpoint + ["--credential-source", "local-file"]
        ))
        let bundled = try IntegrationDriverOptions.parse(
            realEndpoint + ["--credential-source", "keychain"]
        )
        XCTAssertEqual(bundled.credentialSource, .keychain)
        XCTAssertThrowsError(try IntegrationDriverOptions.parse(
            realEndpoint + ["--credential-source", "local_file"]
        ))

#if DEBUG
        let source = try IntegrationDriverOptions.parse([
            "--scenario", "real-endpoint",
            "--fixture-manifest", "/tmp/fixture.json",
            "--provider-id", "deepseek",
            "--keychain-service", "com.tzwkb.meetingcopilot.diagnostic",
            "--failure-report", "/tmp/native.failure.json",
            "--run-nonce", String(repeating: "b", count: 64),
            "--runtime-mode", "source-debug",
            "--service-root", "/tmp/repository/python-service",
            "--credential-source", "local_file",
        ])
        XCTAssertEqual(source.credentialSource, .localFile)
#else
        XCTAssertThrowsError(try IntegrationDriverOptions.parse([
            "--scenario", "real-endpoint",
            "--fixture-manifest", "/tmp/fixture.json",
            "--provider-id", "deepseek",
            "--keychain-service", "com.tzwkb.meetingcopilot.diagnostic",
            "--failure-report", "/tmp/native.failure.json",
            "--run-nonce", String(repeating: "b", count: 64),
            "--runtime-mode", "source-debug",
            "--service-root", "/tmp/repository/python-service",
            "--credential-source", "local_file",
        ]))
#endif

        XCTAssertThrowsError(try IntegrationDriverOptions.parse([
            "--scenario", "handshake-config",
            "--service-root", "/tmp/repository",
            "--credential-source", "local_file",
        ]))
    }

#if !DEBUG
    func testReleaseRejectsLocalFileForBundledRealEndpoint() {
        XCTAssertThrowsError(try IntegrationDriverOptions.parse([
            "--scenario", "real-endpoint",
            "--fixture-manifest", "/tmp/fixture.json",
            "--provider-id", "deepseek",
            "--keychain-service", "com.tzwkb.meetingcopilot.diagnostic",
            "--failure-report", "/tmp/native.failure.json",
            "--run-nonce", String(repeating: "d", count: 64),
            "--runtime-mode", "bundled-release",
            "--credential-source", "local_file",
        ]))
    }
#endif

#if DEBUG
    func testRealEndpointStartLoadsInjectedCredentialExactlyOnce() async throws {
        let fixture = try CredentialLoadScenarioFixture()
        let backend = CountingCredentialBackend(value: Data("diagnostic-value".utf8))
        let endpointPointer: UnsafeMutablePointer<CChar>? = getenv(
            "AI_MEETING_COPILOT_ENDPOINT_BASE_URL"
        )
        let modelPointer: UnsafeMutablePointer<CChar>? = getenv("AI_MEETING_COPILOT_MODEL_ID")
        let priorEndpoint = endpointPointer.map { String(cString: $0) }
        let priorModel = modelPointer.map { String(cString: $0) }
        setenv("AI_MEETING_COPILOT_ENDPOINT_BASE_URL", "https://example.invalid", 1)
        setenv("AI_MEETING_COPILOT_MODEL_ID", "diagnostic-model", 1)
        defer {
            Self.restoreEnvironment(
                "AI_MEETING_COPILOT_ENDPOINT_BASE_URL",
                value: priorEndpoint
            )
            Self.restoreEnvironment("AI_MEETING_COPILOT_MODEL_ID", value: priorModel)
        }
        let options = try IntegrationDriverOptions.parse([
            "--scenario", "real-endpoint",
            "--fixture-manifest", fixture.realEndpointManifest.path,
            "--provider-id", "deepseek",
            "--keychain-service", "com.tzwkb.meetingcopilot.diagnostic",
            "--failure-report", "/tmp/native.failure.json",
            "--run-nonce", String(repeating: "c", count: 64),
            "--runtime-mode", "source-debug",
            "--service-root", fixture.serviceRoot.path,
            "--credential-source", "local_file",
            "--turns", "100",
        ])
        let executor = SupervisorScenarioExecutor(
            options: options,
            credentialStore: CredentialStore(backend: backend)
        )

        do {
            _ = try await executor.execute(.realEndpoint, requestCount: 100)
            XCTFail("the closed diagnostic endpoint must stop execution")
        } catch {}

        XCTAssertEqual(backend.loadCount, 1)
        XCTAssertEqual(
            backend.loadedReferences,
            [CredentialReference(
                service: "com.tzwkb.meetingcopilot.diagnostic",
                account: "deepseek"
            )]
        )
    }
#endif

    func testRealEndpointRequiresExactlyThirtyTwoByteLowercaseHexRunNonce() throws {
        let base = [
            "--scenario", "real-endpoint",
            "--fixture-manifest", "/tmp/fixture.json",
            "--provider-id", "provider-reference",
            "--keychain-service", "keychain-reference",
            "--failure-report", "/tmp/native.failure.json",
            "--runtime-mode", "bundled-release",
            "--credential-source", "keychain",
        ]
        XCTAssertThrowsError(try IntegrationDriverOptions.parse(base))
        for invalid in [
            String(repeating: "a", count: 63),
            String(repeating: "A", count: 64),
            String(repeating: "g", count: 64),
        ] {
            XCTAssertThrowsError(try IntegrationDriverOptions.parse(
                base + ["--run-nonce", invalid]
            ))
        }
        let nonce = String(repeating: "b", count: 64)
        let options = try IntegrationDriverOptions.parse(base + ["--run-nonce", nonce])
        XCTAssertEqual(options.runNonce, nonce)
        XCTAssertThrowsError(try IntegrationDriverOptions.parse([
            "--scenario", "handshake-config",
            "--service-root", "/tmp/repository",
            "--run-nonce", nonce,
        ]))
    }

#if DEBUG
    func testSourcePreflightRejectsIncompleteNestedRuntimeIdentity() throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        let profile = root.appendingPathComponent("config/debug-runtime-profile.json")
        try FileManager.default.createDirectory(
            at: profile.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        try FileManager.default.createDirectory(
            at: root.appendingPathComponent("python-service", isDirectory: true),
            withIntermediateDirectories: true
        )
        let incomplete: [String: Any] = [
            "schema_version": 1,
            "validation_status": "provisional_unvalidated",
            "usage_scope": "debug_source_only",
            "profile": [
                "asr": ["provider": "whisper-cpp", "model_id": "whisper-model"],
                "embedding": ["provider": "e5-onnx", "model_id": "e5-model"],
            ],
            "artifacts": [:],
        ]
        try JSONSerialization.data(withJSONObject: incomplete).write(to: profile)
        defer { try? FileManager.default.removeItem(at: root) }

        XCTAssertThrowsError(try RealEndpointRuntimePreflight.validate(
            mode: .sourceDebug,
            repositoryRoot: root
        )) { error in
            XCTAssertEqual(error as? IntegrationDriverError, .realEndpointRuntimeUnavailable)
        }
    }

    func testSourceRuntimeIdentityReadsNestedDebugProfile() throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        let profile = root.appendingPathComponent("config/debug-runtime-profile.json")
        try FileManager.default.createDirectory(
            at: profile.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        let value: [String: Any] = [
            "schema_version": 1,
            "validation_status": "provisional_unvalidated",
            "usage_scope": "debug_source_only",
            "profile": [
                "asr": ["provider": "whisper-cpp", "model_id": "whisper-model"],
                "embedding": ["provider": "e5-onnx", "model_id": "e5-model"],
                "vector_store": ["provider": "qdrant-client-local"],
            ],
            "artifacts": [:],
        ]
        try JSONSerialization.data(withJSONObject: value).write(to: profile)
        defer { try? FileManager.default.removeItem(at: root) }

        let identity = try RuntimeIdentityMetadata.load(
            repositoryRoot: root,
            fixtureManifest: nil,
            runtimeMode: .sourceDebug,
            llmProviderID: "deepseek",
            llmModelID: "deepseek-model"
        )

        XCTAssertEqual(identity.providerIDs, [
            "asr": "whisper-cpp",
            "embedding": "e5-onnx",
            "vector_store": "qdrant-client-local",
            "llm": "deepseek",
        ])
        XCTAssertEqual(identity.modelIDs, [
            "asr": "whisper-model",
            "embedding": "e5-model",
            "llm": "deepseek-model",
        ])
    }

    func testSourcePreflightIgnoresReleaseOnlyRuntimeAndInstalledModelState() throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        let profile = root.appendingPathComponent("config/debug-runtime-profile.json")
        let sourceProfile = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .appendingPathComponent("config/debug-runtime-profile.json")
        try FileManager.default.createDirectory(
            at: profile.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        try FileManager.default.createDirectory(
            at: root.appendingPathComponent("python-service", isDirectory: true),
            withIntermediateDirectories: true
        )
        try FileManager.default.copyItem(at: sourceProfile, to: profile)
        defer { try? FileManager.default.removeItem(at: root) }
        let missingApplicationSupport = root.appendingPathComponent(
            "missing-application-support", isDirectory: true
        )

        XCTAssertNoThrow(try RealEndpointRuntimePreflight.validate(
            mode: .sourceDebug,
            repositoryRoot: root,
            applicationSupportRoot: missingApplicationSupport
        ))
        XCTAssertThrowsError(try RealEndpointRuntimePreflight.validate(
            mode: .bundledRelease,
            repositoryRoot: nil,
            applicationSupportRoot: missingApplicationSupport
        ))
    }

    func testSourceWorkspaceUsesOwnedIsolatedModelRoot() throws {
        let applicationSupport = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        let workspace = try DriverRuntimeWorkspace(
            runtimeMode: .sourceDebug,
            applicationSupportRoot: applicationSupport
        )
        let releaseRoot = applicationSupport
            .appendingPathComponent("AI Meeting Copilot/models", isDirectory: true)

        XCTAssertTrue(workspace.ownsModelRoot)
        XCTAssertFalse(workspace.modelRoot.path.hasPrefix(releaseRoot.path + "/"))
        XCTAssertTrue(FileManager.default.fileExists(atPath: workspace.modelRoot.path))
        workspace.remove()
        XCTAssertFalse(FileManager.default.fileExists(atPath: workspace.modelRoot.path))
    }

    func testSourceWorkspaceBindsCredentialReferenceToProviderIdentity() throws {
        let workspace = try DriverRuntimeWorkspace(runtimeMode: .sourceDebug)
        defer { workspace.remove() }

        let command = try workspace.configurationCommand(
            providerID: "deepseek",
            baseURL: "https://api.deepseek.com",
            modelID: "deepseek-v4-flash",
            adaptiveQualityEnabled: true
        )
        guard case let .configureRuntime(configuration) = command else {
            return XCTFail("expected runtime configuration")
        }

        XCTAssertEqual(configuration.llm.credentialReferenceID, "deepseek")
        XCTAssertEqual(configuration.llm.connectTimeoutMilliseconds, 300)
        XCTAssertEqual(configuration.llm.totalTimeoutMilliseconds, 5_000)
    }

    func testRealEndpointFinalWaitOutlastsConfiguredCloudDeadline() {
        XCTAssertEqual(RealEndpointTurnBoundary.initialCloudDeadlineMilliseconds, 5_000)
        XCTAssertEqual(RealEndpointTurnBoundary.suggestionFinalWaitMilliseconds, 7_000)
    }
#endif

    func testCLIRejectsLiteralSecretAndUnknownFlags() {
        XCTAssertThrowsError(try IntegrationDriverOptions.parse(["--api-key", "secret"]))
        XCTAssertThrowsError(try IntegrationDriverOptions.parse(["--unknown", "x"]))
        XCTAssertThrowsError(try IntegrationDriverOptions.parse([
            "--scenario", "full-stack-fixture",
            "--service-root", "/tmp/repository",
        ]))
    }

    func testPythonServicePathNormalizesToRepositoryRootOnlyInDebug() throws {
#if DEBUG
        let options = try IntegrationDriverOptions.parse([
            "--service-root", "/tmp/repository/python-service",
            "--scenario", "handshake-config",
        ])
        XCTAssertEqual(options.repositoryRoot?.path, "/tmp/repository")
#else
        XCTAssertThrowsError(try IntegrationDriverOptions.parse([
            "--service-root", "/tmp/repository/python-service",
            "--scenario", "handshake-config",
        ]))
#endif
    }

    func testNativeRequestRecordUsesReleaseTimingSchemaKeys() throws {
        let record = NativeRequestRecord(
            correlationID: "request-1",
            lastValidRemoteSampleNanos: 10,
            firstCompleteSpeakableSentenceNanos: 20,
            stageDurationsMilliseconds: ["full_path": 0.000_01],
            providerIDs: ["llm": "fixture"],
            modelIDs: ["llm": "fixture-model"],
            counts: requiredCounts,
            fake: true,
            status: "complete",
            degraded: false,
            fabricatedCitationCount: 0,
            scannerFindingCount: 0
        )
        let object = try XCTUnwrap(
            JSONSerialization.jsonObject(with: JSONEncoder().encode(record)) as? [String: Any]
        )
        XCTAssertEqual(Set(object.keys), Set([
            "correlation_id", "last_valid_remote_sample_nanos",
            "first_complete_speakable_sentence_nanos", "timing_origin",
            "stage_durations_ms", "provider_ids", "model_ids", "counts",
            "fake", "status", "degraded", "fabricated_citation_count",
            "scanner_finding_count",
        ]))
    }

    func testRuntimeIdentityIsDerivedFromSupervisorEndpoint() throws {
        let source = ServiceEndpoint(
            url: URL(string: "ws://127.0.0.1:43125")!,
            sessionToken: Data(repeating: 1, count: 32),
            launchMode: .source,
            runtimeValidationStatus: .provisionalUnvalidated
        )
        let bundled = ServiceEndpoint(
            url: URL(string: "ws://127.0.0.1:43126")!,
            sessionToken: Data(repeating: 2, count: 32),
            launchMode: .bundled,
            runtimeValidationStatus: .finalValidated
        )

        XCTAssertEqual(
            try IntegrationRuntimeIdentity(endpoint: source),
            IntegrationRuntimeIdentity(
                launchMode: .sourceDebug,
                runtimeValidationStatus: .provisionalUnvalidated,
                releaseEligible: false
            )
        )
        XCTAssertEqual(
            try IntegrationRuntimeIdentity(endpoint: bundled),
            IntegrationRuntimeIdentity(
                launchMode: .bundledRelease,
                runtimeValidationStatus: .finalValidated,
                releaseEligible: true
            )
        )
    }

    func testNativeFailureReportContainsOnlyFixedContentFreeCode() throws {
        let encoded = try JSONEncoder().encode(NativeIntegrationFailureReport(
            error: IntegrationDriverError.realEndpointRuntimeUnavailable
        ))
        let value = try XCTUnwrap(
            JSONSerialization.jsonObject(with: encoded) as? [String: Any]
        )

        XCTAssertEqual(Set(value.keys), Set(["schema_version", "status", "error_code"]))
        XCTAssertEqual(value["schema_version"] as? Int, 1)
        XCTAssertEqual(value["status"] as? String, "failed")
        XCTAssertEqual(value["error_code"] as? String, "real_endpoint_runtime_unavailable")
    }

    func testNativeFailureReportMapsCredentialStoreFailuresToFixedCodes() throws {
        let keychain = NativeIntegrationFailureReport(
            error: CredentialStoreError.keychain(errSecAuthFailed)
        )
        let invalid = NativeIntegrationFailureReport(
            error: CredentialStoreError.invalidResult
        )

        XCTAssertEqual(keychain.errorCode, "credential_store_unavailable")
        XCTAssertEqual(invalid.errorCode, "credential_store_invalid_result")
    }

    func testNativeFailureReportMapsRuntimeRejectionsWithoutEchoingServerText() {
        let credential = NativeIntegrationFailureReport(
            error: WebSocketIPCClientError.serverRejected("credential_unavailable")
        )
        let unknown = NativeIntegrationFailureReport(
            error: WebSocketIPCClientError.serverRejected("untrusted-details")
        )

        XCTAssertEqual(credential.errorCode, "runtime_credential_unavailable")
        XCTAssertEqual(unknown.errorCode, "ipc_server_rejected")
    }

    func testNativeFailureReportMapsScenarioInvariantToFixedCode() {
        let invariant = NativeIntegrationFailureReport(
            error: IntegrationDriverError.scenarioInvariantViolation
        )
        let duplicate = NativeIntegrationFailureReport(
            error: IntegrationDriverError.duplicateSuggestionFinal
        )
        let checkpoint = NativeIntegrationFailureReport(
            error: IntegrationDriverError.checkpointUnavailable
        )

        XCTAssertEqual(invariant.errorCode, "scenario_invariant_violation")
        XCTAssertEqual(duplicate.errorCode, "duplicate_suggestion_final")
        XCTAssertEqual(checkpoint.errorCode, "checkpoint_unavailable")
    }

    private var requiredCounts: [String: Int] {
        [
            "citation_integrity_checks": 1,
            "query_embedding_calls": 1,
            "retrieval_generations": 1,
            "stale_ui_updates": 0,
            "external_source_count": 0,
            "evidence_detail_count": 0,
            "rendered_evidence_detail_count": 0,
            "initial_final_events": 1,
            "quality_refinement_events": 0,
            "complete_sentence_audits": 1,
            "initial_llm_attempts": 1,
            "initial_llm_successes": 1,
            "quality_llm_attempts": 0,
            "quality_llm_successes": 0,
        ]
    }

    private func retrievalEvent(
        requestID: String,
        status: String,
        sourceIDs: [String],
        diagnostic: Bool = false
    ) throws -> ServerEvent {
        var object: [String: Any] = [
            "protocol_version": 1,
            "type": "retrieval_status",
            "request_id": requestID,
            "status": status,
            "knowledge_source_ids": sourceIDs,
        ]
        if diagnostic {
            object["query_sha256"] = String(repeating: "a", count: 64)
            object["snapshot_sha256"] = String(repeating: "b", count: 64)
            object["dense_top_score"] = 0.78
            object["sparse_top_score"] = 0.8
            object["gate_passed"] = false
        }
        return try JSONDecoder().decode(
            ServerEvent.self,
            from: JSONSerialization.data(withJSONObject: object)
        )
    }

    private func evidenceEvent(requestID: String) throws -> ServerEvent {
        let source: [String: Any] = [
            "source_id": "S1",
            "document_id": "doc-1",
            "document_revision": "rev-1",
            "relative_path": "knowledge.md",
            "title": "Knowledge",
            "heading_path": [],
            "source_start_char": 0,
            "source_end_char": 4,
            "content": "body",
            "content_hash": String(repeating: "a", count: 64),
            "modified_at": "2026-07-18T00:00:00Z",
            "score": 1.0,
        ]
        let object: [String: Any] = [
            "protocol_version": 1,
            "type": "evidence_detail",
            "request_id": requestID,
            "index_version": "fixture-v1",
            "sources": [source],
        ]
        return try JSONDecoder().decode(
            ServerEvent.self,
            from: JSONSerialization.data(withJSONObject: object)
        )
    }

    private func emptyEvidenceEvent(requestID: String) throws -> ServerEvent {
        let object: [String: Any] = [
            "protocol_version": 1,
            "type": "evidence_detail",
            "request_id": requestID,
            "index_version": "fixture-v1",
            "sources": [],
        ]
        return try JSONDecoder().decode(
            ServerEvent.self,
            from: JSONSerialization.data(withJSONObject: object)
        )
    }

    private func remoteTranscriptEvent(sequence: UInt64) throws -> ServerEvent {
        let object: [String: Any] = [
            "protocol_version": 1,
            "type": "transcript_final",
            "session_id": UUID().uuidString,
            "utterance_id": "remote:\(sequence):\(sequence)",
            "revision": 1,
            "request_id": NSNull(),
            "service_emitted_monotonic_ns": sequence,
            "channel": "remote",
            "start_sequence": sequence,
            "end_sequence": sequence,
            "capture_start_monotonic_ns": sequence,
            "capture_end_monotonic_ns": sequence,
            "text": "final",
            "language": "en",
            "confidence": 1.0,
        ]
        return try JSONDecoder().decode(
            ServerEvent.self,
            from: JSONSerialization.data(withJSONObject: object)
        )
    }

    private func assertNoOtherRequestEvents(
        _ counts: [String: Int],
        file: StaticString = #filePath,
        line: UInt = #line
    ) {
        for key in [
            "other_request_retrieval_started_count",
            "other_request_retrieval_complete_count",
            "other_request_suggestion_delta_count",
            "other_request_suggestion_final_count",
        ] {
            XCTAssertEqual(counts[key], 0, key, file: file, line: line)
        }
    }

    private static func restoreEnvironment(_ key: String, value: String?) {
        if let value {
            setenv(key, value, 1)
        } else {
            unsetenv(key)
        }
    }
}

#if DEBUG
private final class CountingCredentialBackend: CredentialStoreBackend, @unchecked Sendable {
    private let lock = NSLock()
    private let value: Data?
    private var references: [CredentialReference] = []

    init(value: Data?) {
        self.value = value
    }

    var loadCount: Int {
        lock.withLock { references.count }
    }

    var loadedReferences: [CredentialReference] {
        lock.withLock { references }
    }

    func load(_ reference: CredentialReference) throws -> Data? {
        lock.withLock { references.append(reference) }
        return value
    }

    func save(_: Data, for _: CredentialReference) throws {}
    func delete(_: CredentialReference) throws {}
}

private final class CredentialLoadScenarioFixture {
    let root: URL
    let serviceRoot: URL
    let realEndpointManifest: URL

    init() throws {
        root = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        serviceRoot = root.appendingPathComponent("python-service", isDirectory: true)
        let executable = serviceRoot
            .appendingPathComponent(".venv/bin/python", isDirectory: false)
        let profile = root.appendingPathComponent(
            "config/debug-runtime-profile.json",
            isDirectory: false
        )
        try FileManager.default.createDirectory(
            at: executable.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        try FileManager.default.createDirectory(
            at: profile.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        let launcher = """
        #!/bin/sh
        printf '{"type":"ready","port":9,"protocol_version":1,"runtime_validation_status":"provisional_unvalidated","service_process_id":%s}\\n' "$$"
        while :; do sleep 1; done
        """
        try Data(launcher.utf8).write(to: executable)
        guard chmod(executable.path, 0o700) == 0 else {
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
        }
        let profileObject: [String: Any] = [
            "schema_version": 1,
            "validation_status": "provisional_unvalidated",
            "usage_scope": "debug_source_only",
            "profile": [
                "asr": ["provider": "diagnostic-asr", "model_id": "diagnostic-asr"],
                "embedding": [
                    "provider": "diagnostic-embedding",
                    "model_id": "diagnostic-embedding",
                ],
                "vector_store": ["provider": "diagnostic-vector"],
            ],
            "artifacts": [:],
        ]
        try JSONSerialization.data(withJSONObject: profileObject).write(to: profile)

        var repositoryRoot = URL(fileURLWithPath: #filePath)
        for _ in 0..<6 { repositoryRoot.deleteLastPathComponent() }
        realEndpointManifest = repositoryRoot.appendingPathComponent(
            "benchmarks/fixtures/private/real-endpoint/manifest.json",
            isDirectory: false
        )
    }

    deinit {
        try? FileManager.default.removeItem(at: root)
    }
}
#endif

private final class RecordingScenarioExecutor: IntegrationRequestScenarioExecuting, @unchecked Sendable {
    private(set) var scenarios: [IntegrationScenario] = []
    let measuredRequestsPerExecution = 1
    let reportProviderID: String? = "fixture"

    func execute(_ scenario: IntegrationScenario) async throws -> ScenarioMeasurement {
        scenarios.append(scenario)
        return ScenarioMeasurement(readyMilliseconds: 10, recoveryMilliseconds: 20)
    }

    func execute(
        _ scenario: IntegrationScenario,
        requestCount: Int
    ) async throws -> ScenarioExecutionResult {
        let measurement = try await execute(scenario)
        let requests = scenario == .fullStackFixture
            ? (0..<requestCount).map { index in
                NativeRequestRecord(
                    correlationID: "fixture-\(UUID().uuidString)-\(index)",
                    lastValidRemoteSampleNanos: 10,
                    firstCompleteSpeakableSentenceNanos: 20,
                    stageDurationsMilliseconds: ["full_path": 0.000_01],
                    providerIDs: ["llm": "fixture"],
                    modelIDs: ["llm": "fixture-model"],
                    counts: [
                        "citation_integrity_checks": 1,
                        "query_embedding_calls": 1,
                        "retrieval_generations": 1,
                        "stale_ui_updates": 0,
                        "external_source_count": 0,
                        "evidence_detail_count": 0,
                        "rendered_evidence_detail_count": 0,
                        "initial_final_events": 1,
                        "quality_refinement_events": 0,
                        "complete_sentence_audits": 1,
                        "initial_llm_attempts": 1,
                        "initial_llm_successes": 1,
                        "quality_llm_attempts": 0,
                        "quality_llm_successes": 0,
                    ],
                    fake: true,
                    status: "complete",
                    degraded: false,
                    fabricatedCitationCount: 0,
                    scannerFindingCount: 0
                )
            }
            : []
        return ScenarioExecutionResult(
            measurement: measurement,
            requests: requests,
            runtimeIdentity: IntegrationRuntimeIdentity(
                launchMode: .deterministicFixture,
                runtimeValidationStatus: .provisionalUnvalidated,
                releaseEligible: false
            )
        )
    }
}

private final class WarmupRecordingScenarioExecutor:
    IntegrationRequestScenarioExecuting,
    @unchecked Sendable
{
    private(set) var requestCounts: [Int] = []
    let measuredRequestsPerExecution = 100
    let reportProviderID: String? = "fixture"
    let reportRunNonce: String? = String(repeating: "a", count: 64)
    var protocolAnomalyCounts = ProtocolAnomalyDiagnostics.zero

    func execute(_ scenario: IntegrationScenario) async throws -> ScenarioMeasurement {
        try await execute(
            scenario,
            requestCount: measuredRequestsPerExecution
        ).measurement
    }

    func execute(
        _ scenario: IntegrationScenario,
        requestCount: Int
    ) async throws -> ScenarioExecutionResult {
        requestCounts.append(requestCount)
        let execution = requestCounts.count
        let requests = (0..<requestCount).map { index in
            NativeRequestRecord(
                correlationID: "execution-\(execution)-request-\(index)",
                lastValidRemoteSampleNanos: UInt64(index),
                firstCompleteSpeakableSentenceNanos: UInt64(index + 1),
                stageDurationsMilliseconds: ["full_path": 0.000_001],
                providerIDs: ["llm": "fixture"],
                modelIDs: ["llm": "fixture-model"],
                counts: [
                    "citation_integrity_checks": 1,
                    "query_embedding_calls": 1,
                    "retrieval_generations": 1,
                    "stale_ui_updates": 0,
                    "external_source_count": 0,
                    "evidence_detail_count": 0,
                    "rendered_evidence_detail_count": 0,
                    "initial_final_events": 1,
                    "quality_refinement_events": 0,
                    "complete_sentence_audits": 1,
                    "initial_llm_attempts": 1,
                    "initial_llm_successes": 1,
                    "quality_llm_attempts": 0,
                    "quality_llm_successes": 0,
                ],
                fake: false,
                status: "complete",
                degraded: false,
                fabricatedCitationCount: 0,
                scannerFindingCount: 0
            )
        }
        return ScenarioExecutionResult(
            measurement: ScenarioMeasurement(
                readyMilliseconds: 10,
                recoveryMilliseconds: 20
            ),
            requests: requests,
            runtimeIdentity: IntegrationRuntimeIdentity(
                launchMode: .sourceDebug,
                runtimeValidationStatus: .provisionalUnvalidated,
                releaseEligible: false
            ),
            protocolAnomalyCounts: protocolAnomalyCounts
        )
    }
}
