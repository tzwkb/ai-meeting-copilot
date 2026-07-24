import CopilotFeature
import SwiftUI

public struct CompactSuggestionCard: View {
    let model: SuggestionOverlayModel

    public init(model: SuggestionOverlayModel) {
        self.model = model
    }

    public var body: some View {
        HStack(spacing: 0) {
            statusRail
                .frame(width: 5)
            VStack(alignment: .leading, spacing: 12) {
                header
                suggestions
                footer
            }
            .padding(16)
        }
        .background(Palette.surface)
        .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: 14, style: .continuous)
                .stroke(Palette.border, lineWidth: 1)
        }
        .shadow(color: .black.opacity(0.24), radius: 18, y: 8)
        .accessibilityElement(children: .contain)
        .accessibilityLabel("Meeting answer suggestions")
        .accessibilityIdentifier("suggestion-overlay")
    }

    private var statusRail: some View {
        Rectangle()
            .fill(statusRailColor)
            .accessibilityHidden(true)
    }

    private var header: some View {
        HStack(spacing: 8) {
            Circle()
                .fill(statusColor)
                .frame(width: 8, height: 8)
            Text(model.captureScope.label)
                .font(.system(.callout, design: .rounded, weight: .semibold))
                .lineLimit(1)
            Spacer(minLength: 8)
            languageMenu
            if let latency = model.state.latencyMilliseconds {
                Text("\(Double(latency) / 1_000, specifier: "%.2f") s")
                    .font(.system(.caption, design: .monospaced, weight: .medium))
                    .foregroundStyle(Palette.secondaryText)
            }
        }
        .foregroundStyle(Palette.primaryText)
    }

    private var languageMenu: some View {
        Menu {
            languageOption("Auto · follow question", language: .auto)
            languageOption("中文 · forced", language: .zh)
            languageOption("English · forced", language: .en)
        } label: {
            HStack(spacing: 4) {
                Image(systemName: "globe")
                Text(model.state.language.label)
                Image(systemName: "chevron.down")
                    .font(.system(size: 9, weight: .bold))
            }
            .font(.system(.caption, design: .monospaced, weight: .bold))
            .padding(.horizontal, 7)
            .padding(.vertical, 4)
            .background(Palette.control)
            .clipShape(Capsule())
        }
        .menuStyle(.borderlessButton)
        .fixedSize()
        .disabled(
            model.controlStatus == .starting
                || model.controlStatus == .ending
        )
        .help("Choose Chinese or English to force every AI answer into that language")
        .accessibilityLabel("Answer language: \(model.state.language.label)")
        .accessibilityIdentifier("answer-language-menu")
    }

    private func languageOption(
        _ title: String,
        language: AnswerLanguage
    ) -> some View {
        Button {
            model.selectLanguage(language)
        } label: {
            if model.state.language == language {
                Label(title, systemImage: "checkmark")
            } else {
                Text(title)
            }
        }
    }

    private var suggestions: some View {
        Group {
            if hasConversationContent {
                ScrollView(.vertical) {
                    LazyVStack(alignment: .leading, spacing: 10) {
                        ForEach(
                            Array(model.conversationTimeline.enumerated()),
                            id: \.element.id
                        ) { index, item in
                            timelineRow(item, index: index)
                        }
                        if model.state.processingNewUtterance {
                            Label("Processing new utterance", systemImage: "waveform")
                                .font(.system(
                                    .callout,
                                    design: .rounded,
                                    weight: .medium
                                ))
                                .foregroundStyle(Palette.cyan)
                        }
                        if shouldShowLiveDraft {
                            ForEach(
                                Array(liveDraftLines.enumerated()),
                                id: \.offset
                            ) { index, line in
                                answerLine(
                                    line,
                                    identifier: "compact-live-answer-\(index)"
                                )
                            }
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .frame(height: 112)
                .accessibilityIdentifier("compact-answer-scroll")
            } else {
                Text("Start a meeting to receive answer drafts.")
                    .font(.system(.body, design: .rounded))
                    .foregroundStyle(Palette.secondaryText)
            }
        }
        .layoutPriority(0)
    }

    private var hasConversationContent: Bool {
        !model.conversationTimeline.isEmpty
            || model.state.processingNewUtterance
            || !model.displayedAnswerLines.isEmpty
    }

    private var liveDraftLines: [String] {
        if !model.state.conversationHistory.isEmpty {
            return model.state.completeSentences
        }
        return model.displayedAnswerLines
    }

    private var shouldShowLiveDraft: Bool {
        !liveDraftLines.isEmpty
    }

    private func timelineRow(
        _ item: ConversationTimelineItem,
        index: Int
    ) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Text(item.timestampLabel.isEmpty ? "--:--:--" : item.timestampLabel)
                .foregroundStyle(Palette.secondaryText)
            Text(item.speaker.label)
                .foregroundStyle(timelineSpeakerColor(item.speaker))
            Text(item.text)
                .font(.system(
                    item.speaker == .ai ? .title3 : .body,
                    design: .rounded,
                    weight: item.speaker == .ai ? .semibold : .medium
                ))
                .foregroundStyle(
                    item.speaker == .remote
                        ? Palette.secondaryText
                        : Palette.primaryText
                )
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)
                .accessibilityIdentifier("compact-timeline-text-\(index)")
        }
        .font(.system(.caption, design: .monospaced, weight: .medium))
        .frame(maxWidth: .infinity, alignment: .leading)
        .accessibilityIdentifier("compact-timeline-\(index)-\(item.speaker.rawValue)")
    }

    private func answerLine(_ line: String, identifier: String) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Text("LIVE")
                .font(.system(.caption, design: .monospaced, weight: .medium))
                .foregroundStyle(Palette.secondaryText)
            Text("AI")
                .font(.system(.caption, design: .monospaced, weight: .medium))
                .foregroundStyle(Palette.cyan)
            Text(line)
                .font(.system(.title3, design: .rounded, weight: .semibold))
                .foregroundStyle(Palette.primaryText)
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)
                .accessibilityElement(children: .ignore)
                .accessibilityLabel(line)
                .accessibilityIdentifier(identifier)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func timelineSpeakerColor(
        _ speaker: ConversationTimelineSpeaker
    ) -> Color {
        switch speaker {
        case .remote:
            Palette.secondaryText
        case .me:
            Palette.evidence
        case .ai:
            Palette.cyan
        }
    }

    private var footer: some View {
        VStack(alignment: .leading, spacing: 10) {
            if model.state.externalSourceCount > 0 || model.state.degraded {
                HStack(spacing: 10) {
                    if model.state.externalSourceCount > 0 {
                        Label(
                            "\(model.state.externalSourceCount) sources",
                            systemImage: "books.vertical.fill"
                        )
                        .foregroundStyle(Palette.evidence)
                    }
                    if model.state.degraded {
                        Text("DEGRADED")
                            .foregroundStyle(Palette.warning)
                    }
                    Spacer()
                }
            }
            HStack(spacing: 8) {
                switch model.controlStatus {
                case .idle, .error:
                    controlButton("Start", icon: "play.fill", action: model.startMeeting)
                        .disabled(!model.canStartMeeting)
                    SettingsLink {
                        Label("Setup", systemImage: "gearshape.fill")
                    }
                    .buttonStyle(.bordered)
                    .tint(Palette.cyan)
                    .foregroundStyle(Palette.primaryText)
                case .starting:
                    controlButton("Preparing", icon: "hourglass", action: {})
                        .disabled(true)
                case .active:
                    controlButton("Pause", icon: "pause.fill", action: model.pauseOrResumeMeeting)
                    controlButton("End", icon: "stop.fill", action: model.endMeeting)
                case .paused:
                    controlButton("Resume", icon: "play.fill", action: model.pauseOrResumeMeeting)
                    controlButton("End", icon: "stop.fill", action: model.endMeeting)
                case .ending:
                    controlButton("Saving", icon: "externaldrive.fill", action: {})
                        .disabled(true)
                case .storageError:
                    controlButton("Retry save", icon: "arrow.clockwise", action: model.endMeeting)
                }
                Spacer()
            }
            if let reason = model.startDisabledReason,
               model.controlStatus == .idle || model.controlStatus == .error {
                Label(reason, systemImage: "wrench.and.screwdriver.fill")
                    .font(.system(.caption, design: .monospaced, weight: .semibold))
                    .foregroundStyle(Palette.warning)
                    .accessibilityIdentifier("start-disabled-reason")
            }
        }
        .font(.system(.caption, design: .monospaced, weight: .semibold))
        .layoutPriority(2)
    }

    private func controlButton(
        _ title: String,
        icon: String,
        action: @escaping @MainActor @Sendable () -> Void
    ) -> some View {
        Button(title, systemImage: icon, action: action)
            .buttonStyle(.bordered)
            .tint(Palette.cyan)
            .foregroundStyle(Palette.primaryText)
    }

    private var statusColor: Color {
        switch model.captureStatus {
        case .listening: Palette.evidence
        case .recovering: Palette.warning
        case .permissionRequired: Palette.danger
        case .idle, .paused: Palette.secondaryText
        }
    }

    private var statusRailColor: Color {
        if model.state.degraded { return Palette.warning }
        if model.state.externalSourceCount > 0 { return Palette.evidence }
        if model.state.showsNoKnowledgeWarning { return Palette.cyan }
        return Palette.secondaryText
    }
}

enum Palette {
    static let ink = Color(red: 11 / 255, green: 18 / 255, blue: 32 / 255)
    static let slate = Color(red: 23 / 255, green: 32 / 255, blue: 51 / 255)
    static let cyan = Color(red: 101 / 255, green: 217 / 255, blue: 1)
    static let evidence = Color(red: 105 / 255, green: 230 / 255, blue: 177 / 255)
    static let warning = Color(red: 1, green: 204 / 255, blue: 102 / 255)
    static let danger = Color(red: 1, green: 112 / 255, blue: 126 / 255)
    static let surface = ink.opacity(0.98)
    static let control = slate
    static let border = Color.white.opacity(0.22)
    static let primaryText = Color.white
    static let secondaryText = Color.white.opacity(0.76)
}
