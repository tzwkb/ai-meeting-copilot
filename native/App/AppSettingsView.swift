import CopilotPlatform
import CopilotUI
import SwiftUI

private enum AISettingsField: Hashable {
    case model
    case apiKey
    case endpoint
    case contextWindow
}

struct AppSettingsView: View {
    @Bindable var runtime: MeetingRuntimeController
    let overlayModel: SuggestionOverlayModel
    let modelInstallController: ModelInstallController?
    let modelInstallErrorCode: String?
    @State private var apiKeyIsVisible = false
    @State private var confirmsCredentialDeletion = false
    @State private var providerAutoSaveTask: Task<Void, Never>?
    @FocusState private var focusedAIField: AISettingsField?

    var body: some View {
        TabView {
            generalSettings
                .tabItem { Label("General", systemImage: "gearshape") }
            aiSettings
                .tabItem { Label("AI", systemImage: "brain.head.profile") }
            SettingsView(model: overlayModel)
                .tabItem { Label("Overlay", systemImage: "rectangle.on.rectangle") }
        }
        .frame(width: 660, height: 620)
    }

    private var generalSettings: some View {
        Form {
            Section("Current meeting") {
                TextField("Optional title", text: $runtime.meetingTitle)
                LabeledContent("State", value: runtime.lifecycleLabel)
                if runtime.runtimeValidationStatus == .provisionalUnvalidated {
                    Label(
                        "Development runtime — benchmark validation pending",
                        systemImage: "exclamationmark.triangle.fill"
                    )
                    .foregroundStyle(.orange)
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
                Text("Your microphone is filtered for near-end speech, used only as local context, and never triggers a draft. Selected applications are verified again when capture starts.")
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
                if code == "root_identity_path_bound" {
                    Section("Knowledge root") {
                        Label(
                            "This knowledge identity is bound to the selected folder path.",
                            systemImage: "info.circle.fill"
                        )
                        .foregroundStyle(.blue)
                        Text("This does not block indexing or meeting answers.")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                } else {
                    Section("Attention") {
                        Label(code, systemImage: "exclamationmark.triangle.fill")
                            .foregroundStyle(.orange)
                            .textSelection(.enabled)
                    }
                }
            }
        }
        .formStyle(.grouped)
        .padding()
    }

    private var aiSettings: some View {
        Form {
            Section("Answer generation (OpenAI-compatible)") {
                TextField("Model ID", text: $runtime.modelID)
                    .focused($focusedAIField, equals: .model)
                    .onSubmit(saveAISettingsIfNeeded)
                LabeledContent("API key") {
                    HStack(spacing: 8) {
                        Group {
                            if apiKeyIsVisible {
                                TextField("API key", text: $runtime.apiKeyDraft)
                                    .labelsHidden()
                                    .focused($focusedAIField, equals: .apiKey)
                                    .onSubmit(saveAISettingsIfNeeded)
                            } else {
                                SecureField("API key", text: $runtime.apiKeyDraft)
                                    .labelsHidden()
                                    .focused($focusedAIField, equals: .apiKey)
                                    .onSubmit(saveAISettingsIfNeeded)
                            }
                        }
                        .textFieldStyle(.roundedBorder)
                        .frame(minWidth: 280)
                        .accessibilityLabel("Cloud LLM API key")

                        Button {
                            apiKeyIsVisible.toggle()
                        } label: {
                            Image(systemName: apiKeyIsVisible ? "eye.slash" : "eye")
                        }
                        .buttonStyle(.borderless)
                        .help(apiKeyIsVisible ? "Hide API key" : "Show API key")
                        .accessibilityLabel(apiKeyIsVisible ? "Hide API key" : "Show API key")
                    }
                }
                Toggle("Adaptive quality pass", isOn: $runtime.adaptiveQualityEnabled)
                DisclosureGroup("Advanced provider settings") {
                    TextField("HTTPS endpoint", text: $runtime.baseURL)
                        .textContentType(.URL)
                        .focused($focusedAIField, equals: .endpoint)
                        .onSubmit(saveAISettingsIfNeeded)
                    TextField(
                        "Context window",
                        value: $runtime.contextWindowTokens,
                        format: .number
                    )
                    .focused($focusedAIField, equals: .contextWindow)
                    .onSubmit(saveAISettingsIfNeeded)
                }
                HStack {
                    providerSaveStatus
                    if runtime.credentialConfigured {
                        Button("Delete Key", role: .destructive) {
                            confirmsCredentialDeletion = true
                        }
                    }
                }
                Text("Changes save automatically when you press Return, leave a field, toggle an option, or close Settings. Only transcript text, bounded meeting context, and top knowledge excerpts are sent to this provider. Raw audio stays local.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            .disabled(runtime.isConfigurationLocked)

            Section("Local processing") {
                LabeledContent("Speech recognition", value: "Whisper · On this Mac")
                LabeledContent("Knowledge matching", value: "E5 + Qdrant · On this Mac")
                Text("Whisper turns meeting audio into text. E5 creates knowledge vectors; Qdrant searches them. These steps run locally.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
#if DEBUG
                Label(
                    "Included with this Debug App and verified automatically at Start.",
                    systemImage: "checkmark.seal.fill"
                )
                .foregroundStyle(.green)
#endif
            }

            if let modelInstallController {
                ModelInstallSettingsSections(
                    controller: modelInstallController,
                    installationDisabled: runtime.isConfigurationLocked
                )
            } else {
#if !DEBUG
                Section("Local model installation") {
                    Label(
                        modelInstallErrorCode ?? "model_install_resources_unavailable",
                        systemImage: "shippingbox.and.arrow.backward"
                    )
                    .foregroundStyle(.orange)
                }
#endif
            }
        }
        .formStyle(.grouped)
        .padding()
        .onChange(of: focusedAIField) { _, _ in
            saveAISettingsIfNeeded()
        }
        .onChange(of: runtime.modelID) { _, _ in
            scheduleAISettingsSave()
        }
        .onChange(of: runtime.apiKeyDraft) { _, _ in
            scheduleAISettingsSave()
        }
        .onChange(of: runtime.baseURL) { _, _ in
            scheduleAISettingsSave()
        }
        .onChange(of: runtime.contextWindowTokens) { _, _ in
            scheduleAISettingsSave()
        }
        .onChange(of: runtime.adaptiveQualityEnabled) { _, _ in
            saveAISettingsIfNeeded()
        }
        .onDisappear {
            providerAutoSaveTask?.cancel()
            saveAISettingsIfNeeded()
        }
        .alert(
            "Delete the saved API key?",
            isPresented: $confirmsCredentialDeletion
        ) {
            Button("Delete Key", role: .destructive) {
                apiKeyIsVisible = false
                providerAutoSaveTask?.cancel()
                Task { @MainActor in
                    await runtime.deleteProviderCredential()
                }
            }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("Meeting Copilot cannot generate cloud answers until you save another key.")
        }
    }

    @ViewBuilder
    private var providerSaveStatus: some View {
        switch runtime.providerConfigurationSaveState {
        case .saved:
            if runtime.credentialConfigured {
                Label("Saved automatically", systemImage: "checkmark.shield.fill")
                    .foregroundStyle(.green)
            } else {
                Label("API key required", systemImage: "key.fill")
                    .foregroundStyle(.orange)
            }
        case .unsaved:
            Label("Unsaved changes", systemImage: "clock")
                .foregroundStyle(.orange)
        case .saving:
            HStack(spacing: 6) {
                ProgressView()
                    .controlSize(.small)
                Text("Saving…")
            }
            .foregroundStyle(.secondary)
        case .invalid:
            Label("Check the AI settings", systemImage: "exclamationmark.triangle.fill")
                .foregroundStyle(.orange)
        case .failed:
            Label("Save failed", systemImage: "xmark.circle.fill")
                .foregroundStyle(.red)
        }
    }

    private func saveAISettingsIfNeeded() {
        providerAutoSaveTask?.cancel()
        providerAutoSaveTask = Task { @MainActor in
            await runtime.saveProviderConfigurationIfNeeded()
        }
    }

    private func scheduleAISettingsSave() {
        providerAutoSaveTask?.cancel()
        providerAutoSaveTask = Task { @MainActor in
            do {
                try await Task.sleep(for: .milliseconds(600))
            } catch {
                return
            }
            await runtime.saveProviderConfigurationIfNeeded()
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

private struct ModelInstallSettingsSections: View {
    @Bindable var controller: ModelInstallController
    let installationDisabled: Bool

    var body: some View {
        Group {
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
