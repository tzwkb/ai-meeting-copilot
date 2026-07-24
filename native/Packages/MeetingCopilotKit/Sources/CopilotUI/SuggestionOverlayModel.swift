import CopilotFeature
import Foundation
import Observation

public enum MeetingControlStatus: String, Equatable, Sendable {
    case idle
    case starting
    case active
    case paused
    case ending
    case storageError
    case error
}

public enum ConversationTimelineSpeaker: String, Equatable, Sendable {
    case remote
    case me
    case ai

    public var label: String {
        switch self {
        case .remote: "THEM"
        case .me: "ME"
        case .ai: "AI"
        }
    }

    fileprivate var tieBreakPriority: Int {
        switch self {
        case .remote: 0
        case .me: 1
        case .ai: 2
        }
    }
}

public struct ConversationTimelineItem: Identifiable, Equatable, Sendable {
    public let id: String
    public let timestampLabel: String
    public let timelineSortKey: UInt64
    public let speaker: ConversationTimelineSpeaker
    public let text: String

    public init(
        id: String,
        timestampLabel: String,
        timelineSortKey: UInt64,
        speaker: ConversationTimelineSpeaker,
        text: String
    ) {
        self.id = id
        self.timestampLabel = timestampLabel
        self.timelineSortKey = timelineSortKey
        self.speaker = speaker
        self.text = text
    }
}

public struct ExpansionStateActionRegistration: Hashable, Sendable {
    fileprivate let id: UUID

    fileprivate init() {
        id = UUID()
    }
}

@MainActor
@Observable
public final class SuggestionOverlayModel {
    public private(set) var state: SuggestionState
    public var isExpanded: Bool {
        didSet {
            guard isExpanded != oldValue else { return }
            expansionStateAction?(isExpanded)
        }
    }
    public var opacity: Double
    public var captureScope: CaptureScope
    public var captureStatus: CaptureDisplayStatus
    public var controlStatus: MeetingControlStatus
    public var startDisabledReason: String?
    public var shortcutConflicts: [String: String]
    @ObservationIgnored private var startAction: (@MainActor @Sendable () -> Void)?
    @ObservationIgnored private var pauseResumeAction: (@MainActor @Sendable () -> Void)?
    @ObservationIgnored private var endAction: (@MainActor @Sendable () -> Void)?
    @ObservationIgnored private var forceGenerateAction: (@MainActor @Sendable () -> Void)?
    @ObservationIgnored private var languageAction: (@MainActor @Sendable (AnswerLanguage) -> Void)?
    @ObservationIgnored
    private var expansionStateAction: (@MainActor @Sendable (Bool) -> Void)?
    @ObservationIgnored
    private var expansionStateActionRegistration: ExpansionStateActionRegistration?

    public init(
        state: SuggestionState = SuggestionState(),
        isExpanded: Bool = false,
        opacity: Double = 0.96,
        captureScope: CaptureScope = .allSystemAudio,
        captureStatus: CaptureDisplayStatus = .idle,
        controlStatus: MeetingControlStatus = .idle,
        startDisabledReason: String? = nil,
        shortcutConflicts: [String: String] = [:]
    ) {
        self.state = state
        self.isExpanded = isExpanded
        self.opacity = min(1, max(0.65, opacity))
        self.captureScope = captureScope
        self.captureStatus = captureStatus
        self.controlStatus = controlStatus
        self.startDisabledReason = startDisabledReason
        self.shortcutConflicts = shortcutConflicts
    }

    public var canStartMeeting: Bool {
        startDisabledReason == nil
    }

    public var displayedAnswerLines: [String] {
        state.completeSentences.isEmpty
            ? state.suggestion.map { [$0] } ?? []
            : state.completeSentences
    }

    public var displayedAnswer: String? {
        guard !displayedAnswerLines.isEmpty else { return nil }
        return displayedAnswerLines.joined(separator: "\n")
    }

    public var conversationTimeline: [ConversationTimelineItem] {
        let transcriptItems = state.transcript.map { line in
            ConversationTimelineItem(
                id: "transcript:\(line.id)",
                timestampLabel: line.timestampLabel,
                timelineSortKey: line.timelineSortKey,
                speaker: line.channel == .remote ? .remote : .me,
                text: line.text
            )
        }
        let answerItems = state.conversationHistory.map { turn in
            ConversationTimelineItem(
                id: "answer:\(turn.id)",
                timestampLabel: turn.answerTimestampLabel,
                timelineSortKey: turn.answerTimelineSortKey,
                speaker: .ai,
                text: turn.answer
            )
        }
        return (transcriptItems + answerItems).sorted(by: Self.timelineOrder)
    }

    public var canRegenerateAnswer: Bool {
        controlStatus == .active
            && state.hasVisibleSuggestion
            && !state.processingNewUtterance
    }

    public func send(_ action: SuggestionAction) {
        SuggestionReducer.reduce(&state, action)
    }

    public func toggleExpanded() {
        isExpanded.toggle()
    }

    @discardableResult
    public func configureExpansionStateAction(
        _ action: @escaping @MainActor @Sendable (Bool) -> Void
    ) -> ExpansionStateActionRegistration {
        let registration = ExpansionStateActionRegistration()
        expansionStateActionRegistration = registration
        expansionStateAction = action
        return registration
    }

    public func cancelExpansionStateAction(_ registration: ExpansionStateActionRegistration) {
        guard expansionStateActionRegistration == registration else { return }
        expansionStateActionRegistration = nil
        expansionStateAction = nil
    }

    public func configureMeetingActions(
        start: @escaping @MainActor @Sendable () -> Void,
        pauseResume: @escaping @MainActor @Sendable () -> Void,
        end: @escaping @MainActor @Sendable () -> Void,
        forceGenerate: @escaping @MainActor @Sendable () -> Void,
        setLanguage: @escaping @MainActor @Sendable (AnswerLanguage) -> Void
    ) {
        startAction = start
        pauseResumeAction = pauseResume
        endAction = end
        forceGenerateAction = forceGenerate
        languageAction = setLanguage
    }

    public func startMeeting() {
        guard canStartMeeting, let startAction else { return }
        send(.cleared)
        startAction()
    }
    public func pauseOrResumeMeeting() { pauseResumeAction?() }
    public func endMeeting() { endAction?() }
    public func forceGenerate() { forceGenerateAction?() }
    public func selectLanguage(_ language: AnswerLanguage) {
        if let languageAction {
            languageAction(language)
        } else {
            send(.languageChanged(language))
        }
    }

    private static func timelineOrder(
        _ lhs: ConversationTimelineItem,
        _ rhs: ConversationTimelineItem
    ) -> Bool {
        if lhs.timelineSortKey > 0, rhs.timelineSortKey > 0,
           lhs.timelineSortKey != rhs.timelineSortKey {
            return lhs.timelineSortKey < rhs.timelineSortKey
        }
        if !lhs.timestampLabel.isEmpty, !rhs.timestampLabel.isEmpty,
           lhs.timestampLabel != rhs.timestampLabel {
            return lhs.timestampLabel < rhs.timestampLabel
        }
        if (lhs.timelineSortKey > 0) != (rhs.timelineSortKey > 0) {
            return lhs.timelineSortKey > 0
        }
        if lhs.speaker.tieBreakPriority != rhs.speaker.tieBreakPriority {
            return lhs.speaker.tieBreakPriority < rhs.speaker.tieBreakPriority
        }
        return lhs.id < rhs.id
    }
}
