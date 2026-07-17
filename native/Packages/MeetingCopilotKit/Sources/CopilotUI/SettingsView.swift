import CopilotFeature
import SwiftUI

public struct SettingsView: View {
    let model: SuggestionOverlayModel

    public init(model: SuggestionOverlayModel) {
        self.model = model
    }

    public var body: some View {
        Form {
            Section("Overlay") {
                HStack {
                    Text("Opacity")
                    Slider(value: opacity, in: 0.65 ... 1)
                        .accessibilityLabel("Overlay opacity")
                    Text(model.opacity, format: .percent.precision(.fractionLength(0)))
                        .monospacedDigit()
                        .frame(width: 44, alignment: .trailing)
                }
                Toggle("Show expanded evidence", isOn: expanded)
            }
            Section("Answer language") {
                Picker("Language", selection: language) {
                    Text("Auto").tag(AnswerLanguage.auto)
                    Text("中文").tag(AnswerLanguage.zh)
                    Text("English").tag(AnswerLanguage.en)
                }
                .pickerStyle(.segmented)
            }
            Section("Shortcuts") {
                shortcut("Force draft", keys: "⌘↵", id: "forceGenerate")
                shortcut("Cycle language", keys: "⌘⇧L", id: "cycleLanguage")
                shortcut("Show or hide", keys: "⌘⇧M", id: "toggleOverlay")
                shortcut("Pause or resume", keys: "⌘⇧P", id: "pauseResume")
            }
        }
        .formStyle(.grouped)
        .frame(width: 520, height: 420)
        .padding()
    }

    private var opacity: Binding<Double> {
        Binding(
            get: { model.opacity },
            set: { model.opacity = min(1, max(0.65, $0)) }
        )
    }

    private var expanded: Binding<Bool> {
        Binding(get: { model.isExpanded }, set: { model.isExpanded = $0 })
    }

    private var language: Binding<AnswerLanguage> {
        Binding(
            get: { model.state.language },
            set: { model.selectLanguage($0) }
        )
    }

    private func shortcut(_ label: String, keys: String, id: String) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack {
                Text(label)
                Spacer()
                Text(keys)
                    .font(.system(.body, design: .monospaced, weight: .semibold))
                    .padding(.horizontal, 8)
                    .padding(.vertical, 4)
                    .background(.quaternary)
                    .clipShape(RoundedRectangle(cornerRadius: 6))
            }
            if let conflict = model.shortcutConflicts[id] {
                Label(conflict, systemImage: "exclamationmark.triangle.fill")
                    .font(.caption)
                    .foregroundStyle(.orange)
                    .accessibilityLabel("Shortcut conflict: \(conflict)")
            }
        }
    }
}
