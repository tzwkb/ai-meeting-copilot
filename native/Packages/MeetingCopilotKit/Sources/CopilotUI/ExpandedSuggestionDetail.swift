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
                    .font(.system(.headline, design: .rounded, weight: .bold))
                Spacer()
            }
            Divider().overlay(Palette.border)
            if let answer = model.displayedAnswer {
                Text("ANSWER")
                    .font(.system(size: 10, weight: .bold, design: .monospaced))
                    .tracking(1.1)
                    .foregroundStyle(Palette.secondaryText)
                    .accessibilityIdentifier("expanded-answer-section")
                Text(answer)
                    .font(.system(.body, design: .rounded, weight: .semibold))
                    .foregroundStyle(Palette.primaryText)
                    .fixedSize(horizontal: false, vertical: true)
                    .textSelection(.enabled)
                    .accessibilityIdentifier("expanded-answer-text")
            }
            if model.state.externalSources.isEmpty {
                Label(
                    "No external knowledge supports this draft.",
                    systemImage: "exclamationmark.triangle.fill"
                )
                .foregroundStyle(Palette.warning)
                .font(.system(.callout, design: .rounded, weight: .semibold))
            } else {
                sectionTitle("KNOWLEDGE", count: model.state.externalSources.count)
                ForEach(model.state.externalSources) { source in
                    sourceCard(source)
                }
            }
            if !model.state.meetingContext.isEmpty {
                sectionTitle("EARLIER IN THIS MEETING", count: model.state.meetingContext.count)
                ForEach(model.state.meetingContext) { context in
                    meetingCard(context)
                }
            }
            if !model.state.transcript.isEmpty {
                sectionTitle("TRANSCRIPT", count: model.state.transcript.count)
                ForEach(model.state.transcript) { line in
                    HStack(alignment: .top, spacing: 8) {
                        Text(line.timestampLabel)
                        Text(line.channel == .remote ? "REMOTE" : "ME")
                            .foregroundStyle(line.channel == .remote ? Palette.cyan : Palette.evidence)
                        Text(line.text)
                            .foregroundStyle(Palette.primaryText)
                            .textSelection(.enabled)
                    }
                    .font(.system(.caption, design: .monospaced))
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
        .font(.system(size: 10, weight: .bold, design: .monospaced))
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
                    .font(.system(.callout, design: .rounded, weight: .semibold))
                Spacer()
                Text(source.relativePath)
                    .font(.system(.caption2, design: .monospaced))
                    .foregroundStyle(Palette.secondaryText)
                    .lineLimit(1)
            }
            Text(source.text)
                .font(.system(.callout, design: .rounded))
                .foregroundStyle(Palette.secondaryText)
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)
        }
        .padding(12)
        .background(Palette.control)
        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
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
            .font(.system(.caption2, design: .monospaced, weight: .semibold))
            .foregroundStyle(Palette.secondaryText)
            Text(context.text)
                .font(.system(.callout, design: .rounded))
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
                        Text("\(timing.stage) \(timing.milliseconds)ms")
                    }
                }
            }
        }
        .font(.system(.caption2, design: .monospaced))
        .foregroundStyle(Palette.secondaryText)
    }
}
