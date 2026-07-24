import CopilotFeature
import SwiftUI

public struct ExpandedSuggestionDetail: View {
    let model: SuggestionOverlayModel

    public init(model: SuggestionOverlayModel) {
        self.model = model
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                Text("Evidence & context")
                    .font(.system(.title3, design: .rounded, weight: .bold))
                Spacer()
            }
            Divider().overlay(Palette.border)
            if !model.conversationTimeline.isEmpty {
                sectionTitle(
                    "CONVERSATION",
                    count: model.conversationTimeline.count
                )
                ForEach(
                    Array(model.conversationTimeline.enumerated()),
                    id: \.element.id
                ) { index, item in
                    timelineCard(item, index: index)
                }
            }
            if let answer = currentUncommittedAnswer {
                liveAnswerCard(answer)
            }
            if model.state.showsNoKnowledgeWarning {
                Label(
                    "No external knowledge supports this draft.",
                    systemImage: "exclamationmark.triangle.fill"
                )
                .foregroundStyle(Palette.warning)
                .font(.system(.body, design: .rounded, weight: .semibold))
                .accessibilityIdentifier("no-knowledge-detail-warning")
            } else {
                if !model.state.externalSources.isEmpty {
                    sectionTitle("KNOWLEDGE", count: model.state.externalSources.count)
                    ForEach(model.state.externalSources) { source in
                        sourceCard(source)
                    }
                }
            }
            if !model.state.meetingContext.isEmpty {
                sectionTitle("EARLIER IN THIS MEETING", count: model.state.meetingContext.count)
                ForEach(model.state.meetingContext) { context in
                    meetingCard(context)
                }
            }
            metadata
        }
        .padding(.horizontal, 16)
        .padding(.bottom, 16)
        .foregroundStyle(Palette.primaryText)
        .background(Palette.surface)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("suggestion-details")
    }

    private func sectionTitle(_ title: String, count: Int) -> some View {
        HStack {
            Text(title)
            Spacer()
            Text("\(count)")
        }
        .font(.system(.caption, design: .monospaced, weight: .bold))
        .tracking(1.1)
        .foregroundStyle(Palette.secondaryText)
    }

    private func sourceCard(_ source: ExternalKnowledgeSnippet) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(alignment: .firstTextBaseline) {
                Text(source.id.rawValue)
                    .font(.system(.caption, design: .monospaced, weight: .bold))
                    .foregroundStyle(Palette.evidence)
                Text(source.heading.isEmpty ? source.relativePath : source.heading)
                    .font(.system(.body, design: .rounded, weight: .semibold))
                Spacer()
                Text(source.relativePath)
                    .font(.system(.caption, design: .monospaced))
                    .foregroundStyle(Palette.secondaryText)
                    .lineLimit(1)
            }
            Text(source.text)
                .font(.system(.body, design: .rounded))
                .foregroundStyle(Palette.secondaryText)
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)
        }
        .padding(12)
        .background(Palette.control)
        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
    }

    private var currentUncommittedAnswer: String? {
        if model.state.conversationHistory.isEmpty {
            return model.displayedAnswer
        }
        guard !model.state.completeSentences.isEmpty else { return nil }
        return model.state.completeSentences.joined(separator: "\n")
    }

    private func timelineCard(
        _ item: ConversationTimelineItem,
        index: Int
    ) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                Text(item.timestampLabel.isEmpty ? "--:--:--" : item.timestampLabel)
                Text(item.speaker.label)
                    .foregroundStyle(timelineSpeakerColor(item.speaker))
            }
            .font(.system(.caption, design: .monospaced, weight: .semibold))
            .foregroundStyle(Palette.secondaryText)
            Text(item.text)
                .font(.system(
                    item.speaker == .ai ? .title3 : .body,
                    design: .rounded,
                    weight: item.speaker == .ai ? .semibold : .regular
                ))
                .foregroundStyle(Palette.primaryText)
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)
                .accessibilityIdentifier("expanded-timeline-text-\(index)")
        }
        .padding(12)
        .background(Palette.control)
        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
        .accessibilityIdentifier("expanded-timeline-\(index)-\(item.speaker.rawValue)")
    }

    private func liveAnswerCard(_ answer: String) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                Text("LIVE")
                Text("AI")
                    .foregroundStyle(Palette.cyan)
            }
            .font(.system(.caption, design: .monospaced, weight: .semibold))
            .foregroundStyle(Palette.secondaryText)
            Text(answer)
                .font(.system(.title3, design: .rounded, weight: .semibold))
                .foregroundStyle(Palette.primaryText)
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)
                .accessibilityIdentifier("expanded-answer-text")
        }
        .padding(12)
        .background(Palette.control)
        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
        .accessibilityIdentifier("expanded-answer-section")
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

    private func meetingCard(_ context: MeetingContextSnippet) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text(context.id.rawValue)
                    .foregroundStyle(Palette.cyan)
                Text(context.timestampLabel)
                Text(context.channel == .remote ? "REMOTE" : "ME")
                Spacer()
            }
            .font(.system(.caption, design: .monospaced, weight: .semibold))
            .foregroundStyle(Palette.secondaryText)
            Text(context.text)
                .font(.system(.body, design: .rounded))
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)
        }
        .padding(12)
        .background(Palette.control)
        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
    }

    private var metadata: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 12) {
                if let version = model.state.indexVersion {
                    Label(version, systemImage: "externaldrive.fill")
                }
                if let code = model.state.normalizedErrorCode {
                    Label(code, systemImage: "wrench.and.screwdriver.fill")
                        .foregroundStyle(Palette.warning)
                }
                Spacer()
            }
            if !model.state.stageTimings.isEmpty {
                HStack(spacing: 12) {
                    ForEach(model.state.stageTimings) { timing in
                        Text(
                            "\(timing.stage) \(Double(timing.milliseconds) / 1_000, specifier: "%.2f") s"
                        )
                    }
                }
            }
        }
        .font(.system(.caption, design: .monospaced))
        .foregroundStyle(Palette.secondaryText)
    }
}
