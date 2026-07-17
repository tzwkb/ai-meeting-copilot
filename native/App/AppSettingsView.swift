import CopilotPlatform
import CopilotUI
import SwiftUI

struct AppSettingsView: View {
    @Bindable var runtime: MeetingRuntimeController
    let overlayModel: SuggestionOverlayModel
    let modelInstallController: ModelInstallController?
    let modelInstallErrorCode: String?

    var body: some View {
        TabView {
            runtimeSettings
                .tabItem { Label("Meeting", systemImage: "waveform.and.mic") }
            SettingsView(model: overlayModel)
                .tabItem { Label("Overlay", systemImage: "rectangle.on.rectangle") }
            modelSettings
                .tabItem { Label("Models", systemImage: "shippingbox") }
        }
        .frame(width: 660, height: 620)
    }

    private var runtimeSettings: some View {
        Form {
            Section("Meeting") {
                TextField("Optional title", text: $runtime.meetingTitle)
                LabeledContent("State", value: runtime.lifecycleLabel)
                if runtime.runtimeValidationStatus == .provisionalUnvalidated {
                    Label(
                        "Development runtime — benchmark validation pending",
                        systemImage: "exclamationmark.triangle.fill"
                    )
                    .foregroundStyle(.orange)
                }
                HStack {
                    Button("Start") { runtime.startMeeting() }
                        .disabled(!runtime.canStartMeeting)
                    Button("Pause / Resume") { runtime.pauseOrResume() }
                        .disabled(!runtime.canPauseOrResumeMeeting)
                    Button("End") { runtime.endMeeting() }
                        .disabled(!runtime.canEndMeeting)
                    Button("Draft now") { runtime.forceGenerate() }
                        .disabled(!runtime.canForceGenerate)
                }
                if runtime.recoveredMeetingNeedsAttach {
                    Label(
                        "Recovered notes are loaded. Click Start to resume audio capture.",
                        systemImage: "arrow.clockwise.circle.fill"
                    )
                    .foregroundStyle(.blue)
                }
            }

            Section("Audio capture") {
                HStack {
                    Button("All system audio") { runtime.selectAllSystemAudio() }
                        .buttonStyle(.bordered)
                        .tint(runtime.isSelectedApplicationCapture ? .secondary : .accentColor)
                    Button("Selected application") { runtime.showApplicationPicker() }
                        .buttonStyle(.bordered)
                        .tint(runtime.isSelectedApplicationCapture ? .accentColor : .secondary)
                    Spacer()
                }

                if runtime.isApplicationPickerPresented {
                    HStack {
                        Text("Running applications")
                            .font(.subheadline.weight(.semibold))
                        Spacer()
                        Button("Refresh", systemImage: "arrow.clockwise") {
                            runtime.refreshApplicationCandidates()
                        }
                    }

                    if runtime.applicationCandidates.isEmpty {
                        ContentUnavailableView(
                            "No eligible applications",
                            systemImage: "app.dashed",
                            description: Text("Open a regular application, then refresh this list.")
                        )
                    } else {
                        ForEach(runtime.applicationCandidates) { application in
                            Button {
                                runtime.selectApplication(application)
                            } label: {
                                HStack(alignment: .firstTextBaseline) {
                                    VStack(alignment: .leading, spacing: 2) {
                                        Text(application.displayName)
                                        Text("\(application.bundleIdentifier) · PID \(application.pid)")
                                            .font(.caption.monospaced())
                                            .foregroundStyle(.secondary)
                                    }
                                    Spacer()
                                    if overlayModel.captureScope == .selectedApplication(application) {
                                        Image(systemName: "checkmark.circle.fill")
                                            .foregroundStyle(.tint)
                                    }
                                }
                            }
                            .buttonStyle(.plain)
                            .accessibilityLabel(application.settingsAccessibilityLabel)
                        }
                    }
                }
                Text("Selected applications are verified again when capture starts.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            .disabled(runtime.isConfigurationLocked)

            Section("Knowledge and notes") {
                directoryRow(
                    label: "Markdown knowledge root",
                    path: runtime.knowledgeRootPath,
                    action: runtime.selectKnowledgeRoot
                )
                directoryRow(
                    label: "Meeting output root",
                    path: runtime.outputRootPath,
                    action: runtime.selectOutputRoot
                )
                Text("The live path queries the local index; it does not rescan all Markdown files per question.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            .disabled(runtime.isConfigurationLocked)

            Section("Cloud LLM") {
                TextField("Provider ID", text: $runtime.providerID)
                TextField("HTTPS endpoint", text: $runtime.baseURL)
                    .textContentType(.URL)
                TextField("Model ID", text: $runtime.modelID)
                TextField("Context window", value: $runtime.contextWindowTokens, format: .number)
                SecureField(
                    runtime.credentialConfigured ? "Replace API key (optional)" : "API key",
                    text: $runtime.apiKeyDraft
                )
                Toggle("Adaptive quality pass", isOn: $runtime.adaptiveQualityEnabled)
                HStack {
                    Button("Save provider settings") { runtime.saveProviderConfiguration() }
                    if runtime.credentialConfigured {
                        Label("Keychain credential present", systemImage: "checkmark.shield.fill")
                            .foregroundStyle(.green)
                    }
                }
                Text("Answer generation sends the current utterance, bounded meeting context, and top knowledge excerpts to this provider. Raw audio stays local.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            .disabled(runtime.isConfigurationLocked)

            if !runtime.recoverableMeetings.isEmpty {
                Section("Interrupted meetings") {
                    ForEach(runtime.recoverableMeetings) { meeting in
                        HStack {
                            VStack(alignment: .leading) {
                                Text(meeting.title)
                                Text(meeting.id)
                                    .font(.caption.monospaced())
                                    .foregroundStyle(.secondary)
                            }
                            Spacer()
                            Button("Resume") { runtime.resumeMeeting(meeting.id) }
                                .disabled(runtime.isConfigurationLocked)
                            Button("Archive") { runtime.archiveMeeting(meeting.id) }
                                .disabled(runtime.isConfigurationLocked)
                        }
                    }
                }
            }

            if let code = runtime.statusCode {
                Section("Attention") {
                    Label(code, systemImage: "exclamationmark.triangle.fill")
                        .foregroundStyle(.orange)
                        .textSelection(.enabled)
                }
            }
        }
        .formStyle(.grouped)
        .padding()
    }

    @ViewBuilder
    private var modelSettings: some View {
        if let modelInstallController {
            ModelInstallSettingsView(
                controller: modelInstallController,
                installationDisabled: runtime.isConfigurationLocked
            )
        } else {
            ContentUnavailableView(
                "Model installer unavailable",
                systemImage: "shippingbox.and.arrow.backward",
                description: Text(modelInstallErrorCode ?? "model_install_resources_unavailable")
            )
        }
    }

    private func directoryRow(
        label: String,
        path: String?,
        action: @escaping @MainActor @Sendable () -> Void
    ) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text(label)
                Spacer()
                Button("Choose…", action: action)
            }
            Text(path ?? "Not selected")
                .font(.caption.monospaced())
                .foregroundStyle(path == nil ? .orange : .secondary)
                .lineLimit(2)
                .textSelection(.enabled)
        }
    }
}

private struct ModelInstallSettingsView: View {
    @Bindable var controller: ModelInstallController
    let installationDisabled: Bool

    var body: some View {
        Form {
            Section("Required licenses") {
                ForEach(controller.licenses) { license in
                    Toggle(isOn: acceptedBinding(license.id)) {
                        VStack(alignment: .leading, spacing: 4) {
                            Text(license.id)
                            Link("License text", destination: license.canonicalURL)
                                .font(.caption)
                        }
                    }
                }
            }
            Section("Installation") {
                LabeledContent("State", value: stateLabel)
                Button("Download and verify selected models") {
                    Task { @MainActor in await controller.install() }
                }
                .disabled(
                    installationDisabled
                        || controller.acceptedLicenseIDs.count != controller.licenses.count
                )
                Text("Downloads are activated only after the signed manifest, sizes, and SHA-256 hashes pass.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
        .formStyle(.grouped)
        .padding()
    }

    private func acceptedBinding(_ id: String) -> Binding<Bool> {
        Binding(
            get: { controller.acceptedLicenseIDs.contains(id) },
            set: { controller.setAccepted($0, licenseID: id) }
        )
    }

    private var stateLabel: String {
        switch controller.state {
        case .awaitingAcceptance: return "Awaiting license acceptance"
        case let .installing(completed, total): return "Installing \(completed)/\(total)"
        case .ready: return "Ready"
        case let .failed(code): return code
        }
    }
}
