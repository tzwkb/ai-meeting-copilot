import CopilotCore
import Foundation

public enum AnswerLanguage: String, CaseIterable, Codable, Equatable, Sendable {
    case auto
    case zh
    case en

    public var next: AnswerLanguage {
        switch self {
        case .auto: .zh
        case .zh: .en
        case .en: .auto
        }
    }

    public var label: String {
        switch self {
        case .auto: "AUTO"
        case .zh: "中文"
        case .en: "EN"
        }
    }
}

public struct SelectedApplication: Identifiable, Equatable, Sendable {
    public let pid: Int32
    public let bundleIdentifier: String
    public let displayName: String

    public init(pid: Int32, bundleIdentifier: String, displayName: String) {
        self.pid = pid
        self.bundleIdentifier = bundleIdentifier
        self.displayName = displayName
    }

    public var id: String { "\(bundleIdentifier):\(pid)" }
    public var label: String { displayName }
    public var settingsAccessibilityLabel: String {
        "\(displayName), \(bundleIdentifier), PID \(pid)"
    }
}

public enum CaptureScope: Equatable, Sendable {
    case selectedApplication(SelectedApplication)
    case allSystemAudio

    public var label: String {
        switch self {
        case let .selectedApplication(application): "\(application.label) + mic"
        case .allSystemAudio: "System audio + mic"
        }
    }
}

public enum CaptureDisplayStatus: String, Equatable, Sendable {
    case idle
    case listening
    case paused
    case recovering
    case permissionRequired
}

public struct ExternalKnowledgeSnippet: Identifiable, Equatable, Sendable {
    public let id: KnowledgeSourceID
    public let relativePath: String
    public let heading: String
    public let text: String

    public init(
        id: KnowledgeSourceID,
        relativePath: String,
        heading: String,
        text: String
    ) {
        self.id = id
        self.relativePath = relativePath
        self.heading = heading
        self.text = text
    }
}

public struct MeetingContextSnippet: Identifiable, Equatable, Sendable {
    public let id: MeetingReferenceID
    public let timestampLabel: String
    public let channel: AudioChannel
    public let text: String

    public init(
        id: MeetingReferenceID,
        timestampLabel: String,
        channel: AudioChannel,
        text: String
    ) {
        self.id = id
        self.timestampLabel = timestampLabel
        self.channel = channel
        self.text = text
    }
}

public struct TranscriptSnippet: Identifiable, Equatable, Sendable {
    public let id: String
    public let timestampLabel: String
    public let timelineSortKey: UInt64
    public let channel: AudioChannel
    public let text: String

    public init(
        id: String,
        timestampLabel: String,
        timelineSortKey: UInt64 = 0,
        channel: AudioChannel,
        text: String
    ) {
        self.id = id
        self.timestampLabel = timestampLabel
        self.timelineSortKey = timelineSortKey
        self.channel = channel
        self.text = text
    }
}

public struct QuestionAnswerTurn: Identifiable, Equatable, Sendable {
    public let id: String
    public let question: String
    public let answer: String
    public let answerTimestampLabel: String
    public let answerTimelineSortKey: UInt64

    public init(
        id: String,
        question: String,
        answer: String,
        answerTimestampLabel: String = "",
        answerTimelineSortKey: UInt64 = 0
    ) {
        self.id = id
        self.question = question
        self.answer = answer
        self.answerTimestampLabel = answerTimestampLabel
        self.answerTimelineSortKey = answerTimelineSortKey
    }
}

public struct StageTiming: Identifiable, Equatable, Sendable {
    public var id: String { stage }
    public let stage: String
    public let milliseconds: Int

    public init(stage: String, milliseconds: Int) {
        self.stage = stage
        self.milliseconds = milliseconds
    }
}

public struct SuggestionState: Equatable, Sendable {
    public var currentRequestID: String?
    public var activeAssemblyID: String?
    public var activeAssemblyRevision: UInt64?
    public var lastRemoteFinal: String?
    public var suggestion: String?
    public var completeSentences: [String]
    public var evidenceStatus: EvidenceStatus
    public var externalSources: [ExternalKnowledgeSnippet]
    public var meetingContext: [MeetingContextSnippet]
    public var transcript: [TranscriptSnippet]
    public var conversationHistory: [QuestionAnswerTurn]
    public var stageTimings: [StageTiming]
    public var processingNewUtterance: Bool
    public var degraded: Bool
    public var latencyMilliseconds: Int?
    public var indexVersion: String?
    public var normalizedErrorCode: String?
    public var language: AnswerLanguage
    public var streamingPrefixRequestID: String?
    fileprivate var retrievedExternalSources: [ExternalKnowledgeSnippet]
    fileprivate var referencedKnowledgeSourceIDs: Set<KnowledgeSourceID>?

    public init(
        currentRequestID: String? = nil,
        activeAssemblyID: String? = nil,
        activeAssemblyRevision: UInt64? = nil,
        lastRemoteFinal: String? = nil,
        suggestion: String? = nil,
        completeSentences: [String] = [],
        evidenceStatus: EvidenceStatus = .noKnowledgeEvidence,
        externalSources: [ExternalKnowledgeSnippet] = [],
        meetingContext: [MeetingContextSnippet] = [],
        transcript: [TranscriptSnippet] = [],
        conversationHistory: [QuestionAnswerTurn] = [],
        stageTimings: [StageTiming] = [],
        processingNewUtterance: Bool = false,
        degraded: Bool = false,
        latencyMilliseconds: Int? = nil,
        indexVersion: String? = nil,
        normalizedErrorCode: String? = nil,
        language: AnswerLanguage = .auto,
        streamingPrefixRequestID: String? = nil
    ) {
        self.currentRequestID = currentRequestID
        self.activeAssemblyID = activeAssemblyID
        self.activeAssemblyRevision = activeAssemblyRevision
        self.lastRemoteFinal = lastRemoteFinal
        self.suggestion = suggestion
        self.completeSentences = completeSentences
        self.evidenceStatus = evidenceStatus
        self.externalSources = externalSources
        self.meetingContext = meetingContext
        self.transcript = transcript
        self.conversationHistory = conversationHistory
        self.stageTimings = stageTimings
        self.processingNewUtterance = processingNewUtterance
        self.degraded = degraded
        self.latencyMilliseconds = latencyMilliseconds
        self.indexVersion = indexVersion
        self.normalizedErrorCode = normalizedErrorCode
        self.language = language
        self.streamingPrefixRequestID = streamingPrefixRequestID
        retrievedExternalSources = externalSources
        referencedKnowledgeSourceIDs = nil
    }

    public var externalSourceCount: Int { externalSources.count }
    public var hasVisibleSuggestion: Bool {
        suggestion?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty == false
            || completeSentences.contains {
                !$0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            }
    }
    public var showsNoKnowledgeWarning: Bool {
        !processingNewUtterance
            && hasVisibleSuggestion
            && (evidenceStatus == .noKnowledgeEvidence || externalSources.isEmpty)
    }
}

public enum SuggestionAction: Equatable, Sendable {
    case remoteSpeechStarted
    case requestStarted(requestID: String)
    case questionAssembled(
        requestID: String,
        assemblyID: String,
        revision: UInt64,
        text: String
    )
    case transcriptFinal(String)
    case transcriptLine(TranscriptSnippet)
    case suggestionDelta(SuggestionEvent)
    case suggestionFinal(SuggestionEvent)
    case suggestionFinalReceived(SuggestionEvent, timestampLabel: String)
    case evidence(
        requestID: String,
        external: [ExternalKnowledgeSnippet],
        meeting: [MeetingContextSnippet],
        indexVersion: String?
    )
    case latency(requestID: String, milliseconds: Int)
    case stageTimings(requestID: String, [StageTiming])
    case languageChanged(AnswerLanguage)
    case serviceRecovered
    case failed(requestID: String?, code: String)
    case cleared
}

public enum SuggestionReducer {
    public static func reduce(_ state: inout SuggestionState, _ action: SuggestionAction) {
        switch action {
        case .remoteSpeechStarted:
            state.currentRequestID = nil
            state.processingNewUtterance = true
            state.completeSentences = []
            state.streamingPrefixRequestID = nil
            state.normalizedErrorCode = nil
        case let .requestStarted(requestID):
            state.currentRequestID = requestID
            state.processingNewUtterance = true
            state.completeSentences = []
            state.streamingPrefixRequestID = nil
            state.retrievedExternalSources = []
            state.referencedKnowledgeSourceIDs = nil
            state.externalSources = []
            state.degraded = false
            state.normalizedErrorCode = nil
        case let .questionAssembled(requestID, assemblyID, revision, text):
            let normalized = text.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !requestID.isEmpty, !assemblyID.isEmpty, revision > 0,
                  !normalized.isEmpty else { return }
            if state.activeAssemblyID == assemblyID {
                guard revision >= (state.activeAssemblyRevision ?? 0) else { return }
                if revision > (state.activeAssemblyRevision ?? 0) {
                    state.suggestion = nil
                    state.completeSentences = []
                    state.conversationHistory.removeAll { $0.id == assemblyID }
                }
            }
            state.currentRequestID = requestID
            state.activeAssemblyID = assemblyID
            state.activeAssemblyRevision = revision
            state.lastRemoteFinal = normalized
            state.processingNewUtterance = true
            state.streamingPrefixRequestID = nil
            state.retrievedExternalSources = []
            state.referencedKnowledgeSourceIDs = nil
            state.externalSources = []
            state.degraded = false
            state.normalizedErrorCode = nil
        case let .transcriptFinal(text):
            state.lastRemoteFinal = text
        case let .transcriptLine(line):
            guard !line.text.isEmpty else { return }
            state.transcript.append(line)
            state.transcript = Array(state.transcript.suffix(500))
            if line.channel == .remote {
                state.lastRemoteFinal = line.text
            }
        case let .suggestionDelta(event):
            guard event.requestID == state.currentRequestID else { return }
            guard assemblyMatchesCurrent(state, event) else { return }
            guard event.type == "suggestion_delta", !event.text.isEmpty else { return }
            state.referencedKnowledgeSourceIDs = Set(event.knowledgeSourceIDs)
            state.externalSources = state.retrievedExternalSources.filter {
                state.referencedKnowledgeSourceIDs?.contains($0.id) == true
            }
            state.evidenceStatus = event.evidenceStatus
            if event.generationOrigin == .cloudStreaming {
                state.completeSentences = [event.text]
                state.streamingPrefixRequestID = event.requestID
            } else if state.streamingPrefixRequestID == event.requestID {
                state.completeSentences = [event.text]
                state.streamingPrefixRequestID = nil
            } else {
                state.completeSentences = Array((state.completeSentences + [event.text]).suffix(2))
            }
            state.degraded = state.degraded || event.degraded
            state.processingNewUtterance = true
        case let .suggestionFinal(event):
            applySuggestionFinal(
                &state,
                event: event,
                timestampLabel: "",
                timelineSortKey: 0
            )
        case let .suggestionFinalReceived(event, timestampLabel):
            applySuggestionFinal(
                &state,
                event: event,
                timestampLabel: timestampLabel,
                timelineSortKey: event.serviceEmittedMonotonicNanos
            )
        case let .evidence(requestID, external, meeting, indexVersion):
            guard requestID == state.currentRequestID else { return }
            state.retrievedExternalSources = external
            if let referencedKnowledgeSourceIDs = state.referencedKnowledgeSourceIDs {
                state.externalSources = external.filter {
                    referencedKnowledgeSourceIDs.contains($0.id)
                }
            } else {
                state.externalSources = external
            }
            state.meetingContext = meeting
            state.indexVersion = indexVersion
            state.evidenceStatus = external.isEmpty ? .noKnowledgeEvidence : .grounded
        case let .latency(requestID, milliseconds):
            guard requestID == state.currentRequestID, milliseconds >= 0 else { return }
            state.latencyMilliseconds = milliseconds
        case let .stageTimings(requestID, timings):
            guard requestID == state.currentRequestID else { return }
            state.stageTimings = timings.filter { $0.milliseconds >= 0 }
        case let .languageChanged(language):
            state.language = language
        case .serviceRecovered:
            state.currentRequestID = nil
            state.activeAssemblyID = nil
            state.activeAssemblyRevision = nil
            state.completeSentences = []
            state.streamingPrefixRequestID = nil
            state.degraded = false
            state.normalizedErrorCode = nil
            state.processingNewUtterance = false
        case let .failed(requestID, code):
            guard requestID == nil || requestID == state.currentRequestID else { return }
            state.normalizedErrorCode = code
            state.degraded = true
            state.processingNewUtterance = false
            state.streamingPrefixRequestID = nil
        case .cleared:
            state = SuggestionState(language: state.language)
        }
    }

    private static func applySuggestionFinal(
        _ state: inout SuggestionState,
        event: SuggestionEvent,
        timestampLabel: String,
        timelineSortKey: UInt64
    ) {
            guard event.requestID == state.currentRequestID else { return }
            guard assemblyMatchesCurrent(state, event) else { return }
            guard event.type == "suggestion_final", !event.text.isEmpty else { return }
            state.referencedKnowledgeSourceIDs = Set(event.knowledgeSourceIDs)
            state.externalSources = state.retrievedExternalSources.filter {
                state.referencedKnowledgeSourceIDs?.contains($0.id) == true
            }
            state.suggestion = event.text
            state.completeSentences = []
            state.streamingPrefixRequestID = nil
            state.evidenceStatus = event.evidenceStatus
            state.degraded = state.degraded || event.degraded
            state.processingNewUtterance = false
            state.normalizedErrorCode = nil
            let triggerTranscriptID =
                "\(event.sessionID.uuidString):\(event.utteranceID):\(event.revision)"
            let question = (
                event.assembledQuestion
                    ?? state.transcript.last { $0.id == triggerTranscriptID }?.text
                    ?? state.lastRemoteFinal
                    ?? ""
            ).trimmingCharacters(in: .whitespacesAndNewlines)
            if !question.isEmpty {
                let identifier = event.assemblyID ?? "\(event.requestID):\(event.revision)"
                let existing = state.conversationHistory.first {
                    $0.id == identifier
                }
                let turn = QuestionAnswerTurn(
                    id: identifier,
                    question: question,
                    answer: event.text,
                    answerTimestampLabel: existing?.answerTimestampLabel
                        .nonEmpty ?? timestampLabel,
                    answerTimelineSortKey: existing?.answerTimelineSortKey
                        .nonZero ?? timelineSortKey
                )
                if let index = state.conversationHistory.firstIndex(where: {
                    $0.id == identifier
                }) {
                    state.conversationHistory[index] = turn
                } else {
                    state.conversationHistory.append(turn)
                    state.conversationHistory = Array(
                        state.conversationHistory.suffix(100)
                    )
                }
            }
    }

    private static func assemblyMatchesCurrent(
        _ state: SuggestionState,
        _ event: SuggestionEvent
    ) -> Bool {
        guard let assemblyID = event.assemblyID,
              let revision = event.assemblyRevision else {
            return true
        }
        return assemblyID == state.activeAssemblyID
            && revision == state.activeAssemblyRevision
    }
}

private extension String {
    var nonEmpty: String? { isEmpty ? nil : self }
}

private extension UInt64 {
    var nonZero: UInt64? { self == 0 ? nil : self }
}
