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
        case .zh: "中"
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
        case let .selectedApplication(application): application.label
        case .allSystemAudio: "All system audio"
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
    public let channel: AudioChannel
    public let text: String

    public init(id: String, timestampLabel: String, channel: AudioChannel, text: String) {
        self.id = id
        self.timestampLabel = timestampLabel
        self.channel = channel
        self.text = text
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
    public var lastRemoteFinal: String?
    public var suggestion: String?
    public var completeSentences: [String]
    public var evidenceStatus: EvidenceStatus
    public var externalSources: [ExternalKnowledgeSnippet]
    public var meetingContext: [MeetingContextSnippet]
    public var transcript: [TranscriptSnippet]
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
        lastRemoteFinal: String? = nil,
        suggestion: String? = nil,
        completeSentences: [String] = [],
        evidenceStatus: EvidenceStatus = .noKnowledgeEvidence,
        externalSources: [ExternalKnowledgeSnippet] = [],
        meetingContext: [MeetingContextSnippet] = [],
        transcript: [TranscriptSnippet] = [],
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
        self.lastRemoteFinal = lastRemoteFinal
        self.suggestion = suggestion
        self.completeSentences = completeSentences
        self.evidenceStatus = evidenceStatus
        self.externalSources = externalSources
        self.meetingContext = meetingContext
        self.transcript = transcript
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
    public var showsNoKnowledgeWarning: Bool {
        evidenceStatus == .noKnowledgeEvidence || externalSources.isEmpty
    }
}

public enum SuggestionAction: Equatable, Sendable {
    case remoteSpeechStarted
    case requestStarted(requestID: String)
    case transcriptFinal(String)
    case transcriptLine(TranscriptSnippet)
    case suggestionDelta(SuggestionEvent)
    case suggestionFinal(SuggestionEvent)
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
            guard event.requestID == state.currentRequestID else { return }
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
}
