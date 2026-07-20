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
                transcript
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
            .fill(
                model.state.degraded
                    ? Palette.warning
                    : model.state.showsNoKnowledgeWarning ? Palette.cyan : Palette.evidence
            )
            .accessibilityHidden(true)
    }

    private var header: some View {
        HStack(spacing: 8) {
            Circle()
                .fill(statusColor)
                .frame(width: 8, height: 8)
            Text(model.captureScope.label)
                .font(.system(.caption, design: .rounded, weight: .semibold))
                .lineLimit(1)
            Spacer(minLength: 8)
            Text(model.state.language.label)
                .font(.system(.caption2, design: .monospaced, weight: .bold))
                .padding(.horizontal, 7)
                .padding(.vertical, 4)
                .background(Palette.control)
                .clipShape(Capsule())
            if let latency = model.state.latencyMilliseconds {
                Text("\(latency) ms")
                    .font(.system(.caption2, design: .monospaced, weight: .medium))
                    .foregroundStyle(Palette.secondaryText)
            }
        }
        .foregroundStyle(Palette.primaryText)
    }

    @ViewBuilder
    private var transcript: some View {
        if let transcript = model.state.lastRemoteFinal {
            VStack(alignment: .leading, spacing: 4) {
                Text("HEARD")
                    .font(.system(size: 10, weight: .bold, design: .monospaced))
                    .tracking(1.2)
                    .foregroundStyle(Palette.secondaryText)
                Text(transcript)
                    .font(.system(.subheadline, design: .rounded))
                    .foregroundStyle(Palette.secondaryText)
                    .lineLimit(1)
                    .truncationMode(.tail)
                    .textSelection(.enabled)
            }
        }
    }

    private var suggestions: some View {
        Group {
            if model.state.processingNewUtterance || !model.displayedAnswerLines.isEmpty {
                ScrollView(.vertical) {
                    VStack(alignment: .leading, spacing: 8) {
                        if model.state.processingNewUtterance {
                            Label("Processing new utterance", systemImage: "waveform")
                                .font(.system(.caption, design: .rounded, weight: .medium))
                                .foregroundStyle(Palette.cyan)
                        }
                        ForEach(
                            Array(model.displayedAnswerLines.prefix(2).enumerated()),
                            id: \.offset
                        ) { index, line in
                            HStack(alignment: .firstTextBaseline, spacing: 8) {
                                RoundedRectangle(cornerRadius: 1)
                                    .fill(Palette.cyan)
                                    .frame(width: 4, height: 4)
                                Text(line)
                                    .font(.system(.body, design: .rounded, weight: .semibold))
                                    .foregroundStyle(Palette.primaryText)
                                    .fixedSize(horizontal: false, vertical: true)
                                    .textSelection(.enabled)
                                    .accessibilityIdentifier("compact-answer-text-\(index)")
                            }
                            .frame(maxWidth: .infinity, alignment: .leading)
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .frame(height: 68)
                .accessibilityIdentifier("compact-answer-scroll")
            } else {
                Text("Start a meeting to receive answer drafts.")
                    .font(.system(.body, design: .rounded))
                    .foregroundStyle(Palette.secondaryText)
            }
        }
        .layoutPriority(0)
    }

    private var footer: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 10) {
                if model.state.showsNoKnowledgeWarning {
                    Label("No knowledge evidence", systemImage: "exclamationmark.triangle.fill")
                        .foregroundStyle(Palette.warning)
                        .accessibilityIdentifier("no-knowledge-warning")
                } else {
                    Label("\(model.state.externalSourceCount) sources", systemImage: "books.vertical.fill")
                        .foregroundStyle(Palette.evidence)
                }
                if model.state.degraded {
                    Text("DEGRADED")
                        .foregroundStyle(Palette.warning)
                }
                Spacer()
                Button(
                    model.isExpanded ? "Collapse" : "Details",
                    systemImage: model.isExpanded ? "chevron.up" : "chevron.down"
                ) {
                    model.toggleExpanded()
                }
                .buttonStyle(.plain)
                .foregroundStyle(Palette.primaryText)
                .accessibilityLabel(
                    model.isExpanded ? "Hide suggestion details" : "Show suggestion details"
                )
                .accessibilityIdentifier("suggestion-details-toggle")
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
                    controlButton("Starting", icon: "hourglass", action: {})
                        .disabled(true)
                case .active:
                    controlButton("Pause", icon: "pause.fill", action: model.pauseOrResumeMeeting)
                    controlButton("Draft now", icon: "sparkles", action: model.forceGenerate)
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
        .font(.system(.caption2, design: .monospaced, weight: .semibold))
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
