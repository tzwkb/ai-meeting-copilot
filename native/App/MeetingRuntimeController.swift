import AppKit
import CopilotAudio
import CopilotCore
import CopilotFeature
import CopilotIPC
import CopilotPlatform
import CopilotSupervisor
import CopilotUI
import Foundation
import Observation

private let credentialService = "com.tzwkb.meetingcopilot"
private let llmCredentialReferenceID = "primary-llm"

enum ProviderConfigurationSaveState: Equatable {
    case saved
    case unsaved
    case saving
    case invalid
    case failed
}

private actor ProviderCredentialPersistence {
    private let store: CredentialStore

    init(store: CredentialStore) {
        self.store = store
    }

    func save(_ value: Data, for reference: CredentialReference) throws {
        var secret = value
        defer { secret.resetBytes(in: 0..<secret.count) }
        try store.save(secret, for: reference)
    }

    func delete(_ reference: CredentialReference) throws {
        try store.delete(reference)
    }
}

private func defaultMeetingCredentialStore() -> CredentialStore {
#if DEBUG
    let reference = CredentialReference(
        service: credentialService,
        account: llmCredentialReferenceID
    )
    let currentURL = LocalCredentialFileBackend.defaultLLMURL()
    let legacyURL = LocalCredentialFileBackend.defaultDeepSeekURL()
    let fileURL = FileManager.default.fileExists(atPath: currentURL.path)
        || !FileManager.default.fileExists(atPath: legacyURL.path)
        ? currentURL
        : legacyURL
    return CredentialStore(backend: LocalCredentialFileBackend(
        fileURL: fileURL,
        expectedReference: reference
    ))
#else
    return CredentialStore()
#endif
}

private final class KeychainCredentialProvider: @unchecked Sendable {
    private let store: CredentialStore
    private let reference: CredentialReference

    init(store: CredentialStore, reference: CredentialReference) {
        self.store = store
        self.reference = reference
    }

    func load() throws -> ProviderCredential? {
        guard let secret = try store.load(reference), !secret.isEmpty else { return nil }
        return ProviderCredential(providerID: reference.account, secret: secret)
    }
}

private actor RecoveryRelay {
    typealias Handler = @Sendable (IPCRecoveryReason) async -> Void
    private var handler: Handler?

    func install(_ handler: @escaping Handler) {
        self.handler = handler
    }

    func callAsFunction(_ reason: IPCRecoveryReason) async {
        await handler?(reason)
    }
}

@MainActor
final class SessionDesynchronizationRecoveryGate {
    private var task: Task<Void, Never>?

    var isInProgress: Bool { task != nil }

    func begin(_ operation: @escaping @MainActor @Sendable () async -> Void) {
        guard task == nil else { return }
        task = Task { @MainActor [weak self] in
            await operation()
            self?.task = nil
        }
    }

    func waitForCompletion() async {
        await task?.value
    }
}

@MainActor
final class ServiceRecoveryTaskGate {
    private struct CurrentOperation {
        let id: UUID
        let task: Task<Void, Never>
    }

    private var current: CurrentOperation?

    var isInProgress: Bool { current != nil }

    func run(_ operation: @escaping @MainActor @Sendable () async -> Void) async {
        guard current == nil else { return }
        let id = UUID()
        let task = Task { @MainActor [weak self] in
            await operation()
            self?.finish(id)
        }
        current = CurrentOperation(id: id, task: task)
        await task.value
    }

    func cancelCurrent() -> Task<Void, Never>? {
        let task = current?.task
        task?.cancel()
        return task
    }

    private func finish(_ id: UUID) {
        guard current?.id == id else { return }
        current = nil
    }
}

actor MeetingServiceBridge: MeetingSessionServicing {
    private let eventSink: IPCEventSink
    private var client: WebSocketIPCClient?
    private var sessionID: UUID?
    private var recoverable: [CopilotFeature.RecoverableMeeting] = []
    private var recoverableRevision: UInt64 = 0
    private var completedLifecycleOperationIDs: [String] = []

    init(eventSink: @escaping IPCEventSink) {
        self.eventSink = eventSink
    }

    func attach(_ client: WebSocketIPCClient) {
        self.client = client
    }

    func receive(_ event: ServerEvent) async {
        switch event {
        case let .recoverableMeetings(value):
            recoverable = value.meetings.map {
                CopilotFeature.RecoverableMeeting(
                    id: $0.meetingID,
                    title: $0.title,
                    ledgerGeneration: $0.ledgerGeneration
                )
            }
            recoverableRevision &+= 1
        case let .checkpoint(value):
            if let operationID = value.operationID {
                recordLifecycleCompletion(operationID)
            }
        default:
            break
        }
        await eventSink(event)
    }

    func activeSessionID() -> UUID? {
        sessionID
    }

    func startSession(title: String, language: AnswerLanguage) async throws {
        let client = try requireClient()
        let id = UUID()
        var accepted = false
        do {
            try await client.startSession(
                sessionID: id,
                meetingTitle: title,
                language: language.rawValue
            )
            accepted = true
            try Task.checkCancellation()
            await client.activateSession(id)
            try Task.checkCancellation()
            sessionID = id
        } catch {
            if accepted {
                sessionID = id
                let cleanup = Task { await self.abortSession() }
                await cleanup.value
            } else {
                sessionID = nil
            }
            throw error
        }
    }

    func abortSession() async {
        guard let sessionID, let client else { return }
        let operationID = Self.operationID(prefix: "abort")
        do {
            try await client.send(try .endSession(
                sessionID: sessionID,
                operationID: operationID
            ))
            try? await waitForLifecycleCheckpoint(operationID: operationID)
        } catch {}
        self.sessionID = nil
        await client.deactivateSession()
    }

    func pauseInputAndCheckpoint() async throws {
        let client = try requireClient()
        let id = try requireSessionID()
        let operationID = Self.operationID(prefix: "pause")
        guard try await client.togglePause(
            sessionID: id,
            operationID: operationID
        ) else {
            throw MeetingSessionError.service("pause_state_mismatch")
        }
        try await waitForLifecycleCheckpoint(operationID: operationID)
    }

    func resumeInput() async throws {
        let client = try requireClient()
        let paused = try await client.togglePause(
            sessionID: requireSessionID(),
            operationID: Self.operationID(prefix: "resume")
        )
        guard !paused else {
            throw MeetingSessionError.service("resume_state_mismatch")
        }
    }

    func finishSession() async throws {
        let client = try requireClient()
        let id = try requireSessionID()
        let operationID = Self.operationID(prefix: "end")
        try await client.send(try .endSession(
            sessionID: id,
            operationID: operationID
        ))
        try await waitForLifecycleCheckpoint(operationID: operationID)
        sessionID = nil
        await client.deactivateSession()
    }

    func discardSession() async {
        sessionID = nil
        await client?.deactivateSession()
    }

    func forceGenerate() async throws {
        let client = try requireClient()
        let requestID = "forced-\(UUID().uuidString.lowercased())"
        await client.setCurrentRequestID(requestID)
        do {
            try await client.send(.forceGenerate(
                sessionID: try requireSessionID(),
                requestID: requestID
            ))
        } catch {
            await client.setCurrentRequestID(nil)
            throw error
        }
    }

    func regenerate(language: AnswerLanguage) async throws {
        let client = try requireClient()
        try await client.send(.setLanguage(
            sessionID: try requireSessionID(),
            language: language.rawValue
        ))
    }

    func listRecoverableMeetings() async throws -> [CopilotFeature.RecoverableMeeting] {
        let client = try requireClient()
        let revision = recoverableRevision
        try await client.send(.listRecoverableMeetings())
        for _ in 0..<100 {
            if recoverableRevision > revision { return recoverable }
            try await Task.sleep(for: .milliseconds(10))
        }
        throw MeetingSessionError.service("recovery_list_timeout")
    }

    func resumeRecoveredMeeting(id: String) async throws {
        let client = try requireClient()
        let token = try await client.resumeRecoveredMeeting(meetingID: id)
        try await waitForCheckpointRestore(token)
    }

    func archiveRecoveredMeeting(id: String) async throws {
        let client = try requireClient()
        let revision = recoverableRevision
        try await client.send(try .archiveRecoveredMeeting(meetingID: id))
        for _ in 0..<100 {
            if recoverableRevision > revision { return }
            try await Task.sleep(for: .milliseconds(10))
        }
        throw MeetingSessionError.service("recovery_archive_timeout")
    }

    func waitForCheckpointRestore(_ restoreToken: CheckpointRestoreToken) async throws {
        let client = try requireClient()
        do {
            try await client.waitForCheckpointRestore(restoreToken)
        } catch WebSocketIPCClientError.serverRejected("checkpoint_restore_timeout") {
            throw MeetingSessionError.checkpointDeadlineExceeded
        }
    }

    func waitForLifecycleCheckpoint(operationID: String) async throws {
        for _ in 0..<75 {
            if let index = completedLifecycleOperationIDs.firstIndex(of: operationID) {
                completedLifecycleOperationIDs.remove(at: index)
                return
            }
            try await Task.sleep(for: .milliseconds(10))
        }
        throw MeetingSessionError.checkpointDeadlineExceeded
    }

    private func recordLifecycleCompletion(_ operationID: String) {
        guard !completedLifecycleOperationIDs.contains(operationID) else { return }
        completedLifecycleOperationIDs.append(operationID)
        if completedLifecycleOperationIDs.count > 64 {
            completedLifecycleOperationIDs.removeFirst(
                completedLifecycleOperationIDs.count - 64
            )
        }
    }

    private static func operationID(prefix: String) -> String {
        "\(prefix)-\(UUID().uuidString.lowercased())"
    }

    private func requireClient() throws -> WebSocketIPCClient {
        guard let client else { throw MeetingSessionError.service("service_not_connected") }
        return client
    }

    private func requireSessionID() throws -> UUID {
        guard let sessionID else { throw MeetingSessionError.service("session_not_active") }
        return sessionID
    }
}

@MainActor
private final class MeetingCaptureAdapter: MeetingCaptureControlling {
    private let coordinator: AudioCaptureCoordinator
    private let replayBuffer: AudioReplayBuffer
    private let selectedApplicationAdapter: SelectedApplicationCaptureAdapter

    init(
        coordinator: AudioCaptureCoordinator,
        replayBuffer: AudioReplayBuffer,
        applicationLookup: any RunningApplicationLookingUp
    ) {
        self.coordinator = coordinator
        self.replayBuffer = replayBuffer
        selectedApplicationAdapter = SelectedApplicationCaptureAdapter(
            applicationLookup: applicationLookup
        )
    }

    func start(scope: CopilotFeature.CaptureScope) async throws {
        try await selectedApplicationAdapter.perform(scope: scope) { [coordinator] audioScope in
            try await coordinator.start(scope: audioScope)
        }
    }

    func pause() async {
        await coordinator.pause()
    }

    func resume(scope: CopilotFeature.CaptureScope) async throws {
        try await selectedApplicationAdapter.perform(scope: scope) { [coordinator] audioScope in
            try await coordinator.resume(scope: audioScope)
        }
    }

    func stop() async {
        await coordinator.stop()
    }

    func clearReplay() async {
        await replayBuffer.clear()
    }

}

@MainActor
@Observable
final class MeetingRuntimeController {
    static let llmConnectTimeoutMilliseconds = 1_500

    static func providerID(forBaseURL baseURL: String) -> String {
        guard let host = URL(string: baseURL)?.host?.lowercased() else {
            return "openai-compatible"
        }
        return host == "api.deepseek.com" ? "deepseek" : "openai-compatible"
    }

    private enum DefaultsKey {
        static let knowledgeBookmark = "runtime.knowledgeBookmark"
        static let outputBookmark = "runtime.outputBookmark"
        static let obsoleteProviderID = "runtime.providerID"
        static let baseURL = "runtime.baseURL"
        static let modelID = "runtime.modelID"
        static let contextWindow = "runtime.contextWindow"
        static let adaptiveQuality = "runtime.adaptiveQuality"
    }

    let overlayModel: SuggestionOverlayModel
    var meetingTitle = ""
    var apiKeyDraft = "" {
        didSet {
            if !isUpdatingCredentialDraft, apiKeyDraft != oldValue {
                apiKeyHasUnsavedChanges = true
                markProviderConfigurationChanged()
            }
        }
    }
    var baseURL: String {
        didSet {
            if baseURL != oldValue { markProviderConfigurationChanged() }
        }
    }
    var modelID: String {
        didSet {
            if modelID != oldValue { markProviderConfigurationChanged() }
        }
    }
    var contextWindowTokens: Int {
        didSet {
            if contextWindowTokens != oldValue { markProviderConfigurationChanged() }
        }
    }
    var adaptiveQualityEnabled: Bool {
        didSet {
            if adaptiveQualityEnabled != oldValue { markProviderConfigurationChanged() }
        }
    }
    private(set) var knowledgeRootPath: String?
    private(set) var outputRootPath: String?
    private(set) var statusCode: String?
    private(set) var credentialConfigured = false
    private(set) var apiKeyHasUnsavedChanges = false
    private(set) var providerConfigurationSaveState: ProviderConfigurationSaveState = .saved
    private(set) var runtimeValidationStatus: RuntimeValidationStatus?
    private(set) var sessionController: MeetingSessionController?
    private(set) var applicationCandidates: [SelectedApplication] = []
    private(set) var isApplicationPickerPresented = false

    private let defaults: UserDefaults
    private let credentialStore: CredentialStore
    private let credentialPersistence: ProviderCredentialPersistence
    private let rootController: KnowledgeRootIdentityController
    private let applicationCatalog: any RunningApplicationCataloging
    private let applicationLookup: any RunningApplicationLookingUp
    private var knowledgeSelection: KnowledgeRootSelection?
    private var outputURL: URL?
    private var securityScopedURLs: [URL] = []
    private var supervisor: CopilotServiceSupervisor?
    private var quarantinedSupervisor: CopilotServiceSupervisor?
    private var bridge: MeetingServiceBridge?
    private var client: WebSocketIPCClient?
    private var replayBuffer: AudioReplayBuffer?
    private var configureCommand: ClientCommand?
    private var heartbeatTask: Task<Void, Never>?
    private var supervisorStateTask: Task<Void, Never>?
    private var sessionActionTask: Task<Void, Never>?
    private var runtimeTeardownTask: Task<Bool, Never>?
    private let serviceRecovery = ServiceRecoveryTaskGate()
    private let sessionDesynchronization = SessionDesynchronizationRecoveryGate()
    private var runtimeGeneration: UInt64 = 0
    private var recoveredMeetingAwaitingAttach = false
    private var captureEndBySequence: [UInt64: UInt64] = [:]
    private var latencyRecordedRequestID: String?
    private var transcriptByIdentity: [String: TranscriptSnippet] = [:]
    private var externalByRequest: [String: [ExternalKnowledgeSnippet]] = [:]
    private var lastRuntimeErrorCode: String?
    private var isUpdatingCredentialDraft = false
    private var isUpdatingProviderDraft = false
    private var providerDraftRevision: UInt64 = 0

    init(
        overlayModel: SuggestionOverlayModel,
        defaults: UserDefaults = .standard,
        credentialStore: CredentialStore = defaultMeetingCredentialStore(),
        applicationCatalog: any RunningApplicationCataloging = RunningApplicationCatalog(),
        applicationLookup: any RunningApplicationLookingUp = RunningApplicationLookup(),
        initialSessionController: MeetingSessionController? = nil
    ) {
        self.overlayModel = overlayModel
        self.defaults = defaults
        self.credentialStore = credentialStore
        credentialPersistence = ProviderCredentialPersistence(store: credentialStore)
        self.applicationCatalog = applicationCatalog
        self.applicationLookup = applicationLookup
        sessionController = initialSessionController
        defaults.removeObject(forKey: DefaultsKey.obsoleteProviderID)
        baseURL = defaults.string(forKey: DefaultsKey.baseURL) ?? "https://api.deepseek.com"
        modelID = defaults.string(forKey: DefaultsKey.modelID) ?? "deepseek-v4-flash"
        let savedWindow = defaults.integer(forKey: DefaultsKey.contextWindow)
        contextWindowTokens = savedWindow >= 2_048 ? savedWindow : 65_536
        adaptiveQualityEnabled = defaults.object(forKey: DefaultsKey.adaptiveQuality) as? Bool ?? true

        let support = FileManager.default.urls(
            for: .applicationSupportDirectory,
            in: .userDomainMask
        ).first ?? FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support", isDirectory: true)
        let applicationSupport = support.appendingPathComponent(
            "AI Meeting Copilot",
            isDirectory: true
        )
        rootController = KnowledgeRootIdentityController(
            store: FileKnowledgeRootIdentityStore(
                fileURL: applicationSupport.appendingPathComponent("knowledge-roots.json")
            )
        )
        restoreSelections()
        restoreDeliveryDefaultRootsIfNeeded()
        refreshCredentialState(populateDraft: true)
        refreshApplicationCandidates()
        installOverlayActions()
        refreshStartAvailability()
    }

    var lifecycleLabel: String {
        guard let state = sessionController?.state else { return "Not started" }
        switch state {
        case .idle: return "Ready"
        case .starting: return "Preparing"
        case .active: return "Listening"
        case .paused: return "Paused"
        case .ending: return "Ending"
        case let .storageError(code), let .requiresAttention(code): return code
        }
    }

    var recoverableMeetings: [CopilotFeature.RecoverableMeeting] {
        sessionController?.recoverableMeetings ?? []
    }

    var recoveredMeetingNeedsAttach: Bool {
        recoveredMeetingAwaitingAttach
    }

    var canStartMeeting: Bool {
        guard knowledgeSelection != nil, outputURL != nil else { return false }
        guard sessionActionTask == nil, !serviceRecovery.isInProgress,
              !sessionDesynchronization.isInProgress else { return false }
        guard sessionController == nil || sessionController?.state == .idle else { return false }
        return true
    }

    var canPauseOrResumeMeeting: Bool {
        guard sessionActionTask == nil, !serviceRecovery.isInProgress,
              !sessionDesynchronization.isInProgress,
              let state = sessionController?.state else { return false }
        return state == .active || state == .paused
    }

    var canEndMeeting: Bool {
        guard sessionActionTask == nil, !serviceRecovery.isInProgress,
              !sessionDesynchronization.isInProgress,
              let state = sessionController?.state else { return false }
        if case .storageError = state { return true }
        return state == .active || state == .paused
    }

    var canForceGenerate: Bool {
        sessionActionTask == nil && !serviceRecovery.isInProgress
            && !sessionDesynchronization.isInProgress
            && sessionController?.state == .active
            && overlayModel.state.hasVisibleSuggestion
            && !overlayModel.state.processingNewUtterance
    }

    var isConfigurationLocked: Bool {
        sessionActionTask != nil || serviceRecovery.isInProgress
            || sessionDesynchronization.isInProgress
            || runtimeTeardownTask != nil || quarantinedSupervisor != nil
            || hasUnfinishedMeeting || recoveredMeetingAwaitingAttach
    }

    var isSelectedApplicationCapture: Bool {
        if case .selectedApplication = overlayModel.captureScope { return true }
        return false
    }

    func selectAllSystemAudio() {
        guard !isConfigurationLocked else {
            statusCode = "end_meeting_before_reconfiguring"
            return
        }
        overlayModel.captureScope = .allSystemAudio
        isApplicationPickerPresented = false
    }

    func showApplicationPicker() {
        guard !isConfigurationLocked else {
            statusCode = "end_meeting_before_reconfiguring"
            return
        }
        isApplicationPickerPresented = true
        refreshApplicationCandidates()
    }

    func selectApplication(_ application: SelectedApplication) {
        guard !isConfigurationLocked else {
            statusCode = "end_meeting_before_reconfiguring"
            return
        }
        overlayModel.captureScope = .selectedApplication(application)
        isApplicationPickerPresented = true
    }

    func refreshApplicationCandidates() {
        guard !isConfigurationLocked else { return }
        applicationCandidates = applicationCatalog.candidates()
    }

    func selectKnowledgeRoot() {
        guard !isConfigurationLocked else {
            statusCode = "end_meeting_before_reconfiguring"
            return
        }
        guard let url = chooseDirectory(title: "Select Markdown knowledge root") else { return }
        do {
            let selection = try rootController.select(url)
            stopAccessing(knowledgeSelection?.canonicalURL)
            beginAccessing(selection.canonicalURL)
            knowledgeSelection = selection
            knowledgeRootPath = selection.canonicalURL.path
            defaults.set(selection.bookmarkData, forKey: DefaultsKey.knowledgeBookmark)
            statusCode = selection.warningCode
            refreshStartAvailability()
            invalidateRuntime()
        } catch {
            statusCode = "knowledge_root_invalid"
            refreshStartAvailability()
        }
    }

    func selectOutputRoot() {
        guard !isConfigurationLocked else {
            statusCode = "end_meeting_before_reconfiguring"
            return
        }
        guard let url = chooseDirectory(title: "Select meeting output root") else { return }
        do {
            let canonical = url.resolvingSymlinksInPath().standardizedFileURL
            let bookmark = try canonical.bookmarkData(
                options: .withSecurityScope,
                includingResourceValuesForKeys: nil,
                relativeTo: nil
            )
            let previous = outputURL
            beginAccessing(canonical)
            outputURL = canonical
            outputRootPath = canonical.path
            defaults.set(bookmark, forKey: DefaultsKey.outputBookmark)
            stopAccessing(previous)
            statusCode = nil
            refreshStartAvailability()
            invalidateRuntime()
        } catch {
            statusCode = "meeting_output_root_invalid"
            refreshStartAvailability()
        }
    }

    func saveProviderConfigurationIfNeeded() async {
        guard !providerSettingsAreSaved
                || providerConfigurationSaveState != .saved else {
            return
        }
        await saveProviderConfiguration()
    }

    func saveProviderConfiguration() async {
        guard !isConfigurationLocked else {
            statusCode = "end_meeting_before_reconfiguring"
            providerConfigurationSaveState = .failed
            return
        }
        let trimmedModel = modelID.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedModel.isEmpty, trimmedModel.utf8.count <= 256,
              baseURL.utf8.count <= 2_048,
              let endpoint = URL(string: baseURL), endpoint.scheme == "https",
              endpoint.host != nil, endpoint.user == nil, endpoint.password == nil,
              endpoint.query == nil, endpoint.fragment == nil,
              contextWindowTokens >= 2_048,
              apiKeyDraft.utf8.count <= 12 * 1_024,
              !(apiKeyHasUnsavedChanges && apiKeyDraft.isEmpty) else {
            statusCode = "llm_configuration_invalid"
            providerConfigurationSaveState = .invalid
            return
        }
        let normalizedBaseURL = endpoint.absoluteString.trimmingCharacters(
            in: CharacterSet(charactersIn: "/")
        )
        let revision = providerDraftRevision
        var secret = apiKeyHasUnsavedChanges ? Data(apiKeyDraft.utf8) : nil
        defer {
            let byteCount = secret?.count ?? 0
            if byteCount > 0 {
                secret?.resetBytes(in: 0..<byteCount)
            }
        }
        providerConfigurationSaveState = .saving
        if let secret {
            do {
                try await credentialPersistence.save(
                    secret,
                    for: CredentialReference(
                        service: credentialService,
                        account: llmCredentialReferenceID
                    )
                )
            } catch {
                guard revision == providerDraftRevision else {
                    providerConfigurationSaveState = .unsaved
                    return
                }
                statusCode = "credential_save_failed"
                providerConfigurationSaveState = .failed
                return
            }
            credentialConfigured = true
        }
        guard revision == providerDraftRevision else {
            providerConfigurationSaveState = .unsaved
            return
        }
        isUpdatingProviderDraft = true
        modelID = trimmedModel
        baseURL = normalizedBaseURL
        isUpdatingProviderDraft = false
        defaults.set(baseURL, forKey: DefaultsKey.baseURL)
        defaults.set(modelID, forKey: DefaultsKey.modelID)
        defaults.set(contextWindowTokens, forKey: DefaultsKey.contextWindow)
        defaults.set(adaptiveQualityEnabled, forKey: DefaultsKey.adaptiveQuality)
        apiKeyHasUnsavedChanges = false
        providerConfigurationSaveState = .saved
        statusCode = nil
        invalidateRuntime()
    }

    func deleteProviderCredential() async {
        guard !isConfigurationLocked else {
            statusCode = "end_meeting_before_reconfiguring"
            return
        }
        providerDraftRevision &+= 1
        let revision = providerDraftRevision
        providerConfigurationSaveState = .saving
        do {
            try await credentialPersistence.delete(
                CredentialReference(
                    service: credentialService,
                    account: llmCredentialReferenceID
                )
            )
        } catch {
            guard revision == providerDraftRevision else {
                providerConfigurationSaveState = .unsaved
                return
            }
            statusCode = "credential_delete_failed"
            providerConfigurationSaveState = .failed
            return
        }
        guard revision == providerDraftRevision else {
            providerConfigurationSaveState = .unsaved
            return
        }
        replaceAPIKeyDraft("", hasUnsavedChanges: false)
        credentialConfigured = false
        providerConfigurationSaveState = .saved
        statusCode = nil
        invalidateRuntime()
    }

    func startMeeting() {
        guard canStartMeeting else {
            refreshStartAvailability()
            return
        }
        overlayModel.controlStatus = .starting
        sessionActionTask = Task { @MainActor [weak self] in
            guard let self else { return }
            await self.startMeetingNow()
            self.sessionActionTask = nil
        }
    }

    func pauseOrResume() {
        guard canPauseOrResumeMeeting, let sessionController else { return }
        sessionActionTask = Task { @MainActor [weak self, sessionController] in
            guard let self else { return }
            defer { self.sessionActionTask = nil }
            do {
                lastRuntimeErrorCode = nil
                switch sessionController.state {
                case .active:
                    try await sessionController.pause()
                    overlayModel.captureStatus = .paused
                    overlayModel.controlStatus = .paused
                case .paused:
                    try await sessionController.resume()
                    overlayModel.captureStatus = .listening
                    overlayModel.controlStatus = .active
                default:
                    return
                }
                statusCode = nil
            } catch {
                statusCode = lastRuntimeErrorCode
                    ?? normalized(error, fallback: "meeting_pause_failed")
                lastRuntimeErrorCode = nil
                if case .storageError = sessionController.state {
                    overlayModel.captureStatus = .paused
                    overlayModel.controlStatus = .storageError
                }
            }
        }
    }

    func endMeeting() {
        guard canEndMeeting, let sessionController else { return }
        overlayModel.controlStatus = .ending
        sessionActionTask = Task { @MainActor [weak self, sessionController] in
            guard let self else { return }
            defer { self.sessionActionTask = nil }
            do {
                lastRuntimeErrorCode = nil
                try await sessionController.end()
                overlayModel.captureStatus = .idle
                overlayModel.controlStatus = .idle
                recoveredMeetingAwaitingAttach = false
                statusCode = nil
            } catch {
                overlayModel.captureStatus = .paused
                overlayModel.controlStatus = .storageError
                let code = lastRuntimeErrorCode
                    ?? normalized(error, fallback: "meeting_finalize_failed")
                lastRuntimeErrorCode = nil
                statusCode = code
                overlayModel.send(.failed(requestID: nil, code: code))
            }
        }
    }

    func forceGenerate() {
        guard canForceGenerate, let sessionController else { return }
        sessionActionTask = Task { @MainActor [weak self, sessionController] in
            guard let self else { return }
            defer { self.sessionActionTask = nil }
            do {
                try await sessionController.forceGenerate()
            } catch {
                statusCode = normalized(error, fallback: "force_generate_failed")
            }
        }
    }

    func cycleLanguage() {
        setLanguage(sessionController?.language.next ?? overlayModel.state.language.next)
    }

    func setLanguage(_ language: AnswerLanguage) {
        guard sessionActionTask == nil, !serviceRecovery.isInProgress,
              !sessionDesynchronization.isInProgress else { return }
        sessionActionTask = Task { @MainActor [weak self] in
            guard let self else { return }
            defer { self.sessionActionTask = nil }
            do {
                if let sessionController {
                    try await sessionController.setLanguage(language)
                }
                overlayModel.send(.languageChanged(language))
                statusCode = nil
            } catch {
                statusCode = normalized(error, fallback: "language_change_failed")
            }
        }
    }

    func resumeMeeting(_ id: String) {
        guard sessionActionTask == nil, !serviceRecovery.isInProgress,
              !sessionDesynchronization.isInProgress,
              sessionController?.state == .idle,
              recoverableMeetings.contains(where: { $0.id == id }) else { return }
        sessionActionTask = Task { @MainActor [weak self] in
            guard let self else { return }
            defer { self.sessionActionTask = nil }
            do {
                guard let sessionController else { return }
                try await sessionController.resumeRecoveredMeeting(id: id)
                recoveredMeetingAwaitingAttach = true
                statusCode = "meeting_recovered_start_to_attach"
            } catch {
                statusCode = normalized(error, fallback: "meeting_recovery_failed")
            }
        }
    }

    func archiveMeeting(_ id: String) {
        guard sessionActionTask == nil, !serviceRecovery.isInProgress,
              !sessionDesynchronization.isInProgress,
              sessionController?.state == .idle,
              recoverableMeetings.contains(where: { $0.id == id }) else { return }
        sessionActionTask = Task { @MainActor [weak self] in
            guard let self else { return }
            defer { self.sessionActionTask = nil }
            do {
                guard let sessionController else { return }
                try await sessionController.archiveRecoveredMeeting(id: id)
                statusCode = nil
            } catch {
                statusCode = normalized(error, fallback: "meeting_archive_failed")
            }
        }
    }

    func shutdown() async {
        await sessionDesynchronization.waitForCompletion()
        invalidateRuntimeGeneration()
        let activeRecovery = serviceRecovery.cancelCurrent()
        await activeRecovery?.value
        if let activeAction = sessionActionTask {
            let sessionBeforeTeardown = sessionController
            await Self.settleSessionActionForShutdown(
                activeAction,
                sessionBeforeTeardown: sessionBeforeTeardown,
                beginRuntimeTeardown: { self.scheduleRuntimeTeardown() },
                sessionAfterAction: { self.sessionController }
            )
            sessionActionTask = nil
        } else if let sessionController,
                  canFinishForShutdown(sessionController.state) {
            try? await sessionController.end()
        }
        await teardownRuntime()
        stopAccessing(knowledgeSelection?.canonicalURL)
        stopAccessing(outputURL)
    }

    static func settleSessionActionForShutdown(
        _ activeAction: Task<Void, Never>,
        sessionBeforeTeardown: MeetingSessionController?,
        beginRuntimeTeardown: @MainActor () -> Void,
        sessionAfterAction: @MainActor () -> MeetingSessionController?
    ) async {
        activeAction.cancel()
        beginRuntimeTeardown()
        await activeAction.value
        var finished: Set<ObjectIdentifier> = []
        for session in [sessionBeforeTeardown, sessionAfterAction()].compactMap({ $0 }) {
            guard finished.insert(ObjectIdentifier(session)).inserted else { continue }
            let canFinish: Bool
            if case .storageError = session.state {
                canFinish = true
            } else {
                canFinish = session.state == .active || session.state == .paused
            }
            if canFinish {
                try? await session.end()
            }
        }
    }

    nonisolated static func isTerminalSessionError(_ code: String) -> Bool {
        code == "session_mismatch" || code == "session_not_active"
    }

    static func performSessionDesynchronizationRecovery(
        activeAction: Task<Void, Never>?,
        activeRecovery: Task<Void, Never>? = nil,
        discardLocal: @escaping @MainActor @Sendable () async -> Void,
        discardBridge: @escaping @MainActor @Sendable () async -> Void,
        teardown: @escaping @MainActor @Sendable () async -> Void,
        publishIdle: @escaping @MainActor @Sendable () -> Void
    ) async {
        activeAction?.cancel()
        activeRecovery?.cancel()
        await activeAction?.value
        await discardLocal()
        await discardBridge()
        await activeRecovery?.value
        await teardown()
        publishIdle()
    }

    func waitForSessionDesynchronization() async {
        await sessionDesynchronization.waitForCompletion()
    }

    func runTrackedServiceRecovery(
        _ operation: @escaping @MainActor @Sendable () async -> Void
    ) async {
        await serviceRecovery.run(operation)
    }

    private func startMeetingNow() async {
        do {
            guard providerSettingsAreSaved else {
                overlayModel.controlStatus = .idle
                statusCode = "save_provider_settings_required"
                overlayModel.send(.failed(
                    requestID: nil,
                    code: "save_provider_settings_required"
                ))
                return
            }
            try await prepareRuntimeIfNeeded()
            guard let sessionController else {
                throw MeetingSessionError.service("runtime_not_ready")
            }
            overlayModel.send(.cleared)
            captureEndBySequence.removeAll(keepingCapacity: true)
            transcriptByIdentity.removeAll(keepingCapacity: true)
            externalByRequest.removeAll(keepingCapacity: true)
            let title = String(
                meetingTitle.trimmingCharacters(in: .whitespacesAndNewlines).prefix(200)
            )
            lastRuntimeErrorCode = nil
            try await sessionController.start(
                title: title.isEmpty ? Self.timestampTitle() : title
            )
            overlayModel.captureStatus = .listening
            overlayModel.controlStatus = .active
            recoveredMeetingAwaitingAttach = false
            statusCode = nil
        } catch {
            let code = lastRuntimeErrorCode
                ?? normalized(error, fallback: "meeting_start_failed")
            lastRuntimeErrorCode = nil
            await teardownRuntime()
            let finalCode = statusCode == "service_cleanup_failed"
                ? "service_cleanup_failed"
                : code
            overlayModel.captureStatus = .idle
            overlayModel.controlStatus = .error
            overlayModel.send(.failed(requestID: nil, code: finalCode))
            statusCode = finalCode
        }
    }

    private func prepareRuntimeIfNeeded() async throws {
        if let runtimeTeardownTask {
            let cleanupAttested = await runtimeTeardownTask.value
            self.runtimeTeardownTask = nil
            guard cleanupAttested else {
                throw MeetingSessionError.service("service_cleanup_failed")
            }
        }
        if let quarantinedSupervisor {
            guard await quarantinedSupervisor.stopAndAttestExit() else {
                throw MeetingSessionError.service("service_cleanup_failed")
            }
            self.quarantinedSupervisor = nil
        }
        if sessionController != nil { return }
        guard let knowledgeSelection, let outputURL else {
            throw MeetingSessionError.service("knowledge_and_output_roots_required")
        }
        refreshCredentialState()
        guard credentialConfigured else {
            throw MeetingSessionError.service("llm_credential_required")
        }

        let support = FileManager.default.urls(
            for: .applicationSupportDirectory,
            in: .userDomainMask
        ).first ?? FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support", isDirectory: true)
        let modelRoot = support
            .appendingPathComponent("AI Meeting Copilot", isDirectory: true)
            .appendingPathComponent("models", isDirectory: true)
            .standardizedFileURL
        let llm = LLMConfiguration.v1(
            providerID: Self.providerID(forBaseURL: baseURL),
            baseURL: baseURL,
            modelID: modelID,
            contextWindowTokens: contextWindowTokens,
            connectTimeoutMilliseconds: Self.llmConnectTimeoutMilliseconds,
            totalTimeoutMilliseconds: 5_000,
            credentialReferenceID: llmCredentialReferenceID
        )
        let configuration = try ClientCommand.configureRuntime(
            knowledgeRoot: knowledgeSelection.canonicalURL.path,
            knowledgeRootIdentity: knowledgeSelection.identity,
            meetingOutputRoot: outputURL.path,
            modelRoot: modelRoot.path,
            llm: llm,
            adaptiveQualityEnabled: adaptiveQualityEnabled
        )
        let launchSpec = try Self.serviceLaunchSpec()
        let credentialSource = KeychainCredentialProvider(
            store: credentialStore,
            reference: CredentialReference(
                service: credentialService,
                account: llmCredentialReferenceID
            )
        )
        let supervisor = CopilotServiceSupervisor(
            launchSpec: launchSpec,
            credentialProvider: { try credentialSource.load() }
        )
        invalidateRuntimeGeneration()
        let generation = runtimeGeneration
        let recoveryRelay = RecoveryRelay()
        let bridge = MeetingServiceBridge(eventSink: runtimeEventSink())
        let client = WebSocketIPCClient(
            eventSink: { event in await bridge.receive(event) },
            recoveryHandler: { reason in await recoveryRelay(reason) }
        )
        await bridge.attach(client)
        let replay = AudioReplayBuffer()
        let captureCoordinator = AudioCaptureCoordinator(
            eventSink: { [weak self] event in
                do {
                    try await client.handleCaptureEvent(event)
                    if case let .degraded(reason) = event {
                        await self?.handleCaptureDegraded(reason, runtimeGeneration: generation)
                    }
                } catch {
                    await self?.handleCaptureTransportFailure(runtimeGeneration: generation)
                }
            },
            microphoneCapture: MicrophoneCapture(),
            replayBuffer: replay
        )
        let capture = MeetingCaptureAdapter(
            coordinator: captureCoordinator,
            replayBuffer: replay,
            applicationLookup: applicationLookup
        )
        let session = MeetingSessionController(
            capture: capture,
            service: bridge,
            language: overlayModel.state.language,
            captureScope: overlayModel.captureScope
        )

        self.supervisor = supervisor
        self.bridge = bridge
        self.client = client
        replayBuffer = replay
        configureCommand = configuration
        sessionController = session
        await recoveryRelay.install { [weak self] reason in
            await self?.recoverService(reason, runtimeGeneration: generation)
        }

        do {
            lastRuntimeErrorCode = nil
            let endpoint = try await supervisor.start()
            guard isCurrentRuntime(generation) else { throw CancellationError() }
            runtimeValidationStatus = endpoint.runtimeValidationStatus
            try await client.connect(endpoint: endpoint.url, sessionToken: endpoint.sessionToken)
            guard isCurrentRuntime(generation) else { throw CancellationError() }
            try await client.configure(configuration)
            guard isCurrentRuntime(generation) else { throw CancellationError() }
            await session.loadRecoverableMeetings()
            guard isCurrentRuntime(generation) else { throw CancellationError() }
            if case let .requiresAttention(code) = session.state {
                throw MeetingSessionError.service(code)
            }
            startHeartbeat(client)
            observeSupervisor(supervisor, runtimeGeneration: generation)
        } catch {
            await teardownRuntime()
            throw error
        }
    }

    private func recoverService(
        _ reason: IPCRecoveryReason,
        runtimeGeneration generation: UInt64
    ) async {
        guard isCurrentRuntime(generation) else { return }
        await runTrackedServiceRecovery { [weak self] in
            guard let self else { return }
            await self.performServiceRecovery(reason, runtimeGeneration: generation)
        }
    }

    private func performServiceRecovery(
        _ reason: IPCRecoveryReason,
        runtimeGeneration generation: UInt64
    ) async {
        guard isCurrentRuntime(generation),
              let supervisor, let client, let configureCommand else { return }
        overlayModel.captureStatus = .recovering
        overlayModel.send(.failed(requestID: nil, code: "service_recovering"))
        lastRuntimeErrorCode = nil
        do {
            let endpoint = try await supervisor.recover()
            guard isCurrentRuntime(generation) else { return }
            runtimeValidationStatus = endpoint.runtimeValidationStatus
            try await client.connect(endpoint: endpoint.url, sessionToken: endpoint.sessionToken)
            guard isCurrentRuntime(generation) else { return }
            try await client.configure(configureCommand)
            guard isCurrentRuntime(generation) else { return }
            if let bridge, let sessionID = await bridge.activeSessionID() {
                guard isCurrentRuntime(generation) else { return }
                guard let checkpoint = await client.checkpoint, let replayBuffer else {
                    guard isCurrentRuntime(generation) else { return }
                    if let sessionController, sessionController.state == .active {
                        try? await sessionController.pause()
                    }
                    guard isCurrentRuntime(generation) else { return }
                    overlayModel.captureStatus = .paused
                    overlayModel.controlStatus = .storageError
                    throw MeetingSessionError.service("recovery_checkpoint_unavailable")
                }
                let retained = await replayBuffer.framesForReplay(
                    sessionID: sessionID,
                    after: checkpoint.lastAudioAck,
                    completedSuggestion: checkpoint.lastSuggestion
                )
                guard isCurrentRuntime(generation) else { return }
                let command = try ClientCommand.resumeCheckpoint(
                    meetingID: checkpoint.meetingID,
                    ledgerGeneration: checkpoint.ledgerGeneration,
                    lastAudioAck: checkpoint.lastAudioAck,
                    latestSilence: checkpoint.latestSilence,
                    lastContextFinal: checkpoint.lastContextFinal,
                    lastSuggestion: checkpoint.lastSuggestion
                )
                let restoreToken = try await client.resumeCheckpoint(
                    command,
                    sessionID: sessionID,
                    retainedFrames: retained
                )
                guard isCurrentRuntime(generation) else {
                    await client.cancelCheckpointRestore(restoreToken)
                    return
                }
                try await bridge.waitForCheckpointRestore(restoreToken)
                guard isCurrentRuntime(generation) else { return }
                if sessionController?.state == .paused {
                    let operationID = "recovery-pause-\(UUID().uuidString.lowercased())"
                    guard try await client.togglePause(
                        sessionID: sessionID,
                        operationID: operationID
                    ) else {
                        throw MeetingSessionError.service("recovery_pause_state_mismatch")
                    }
                    guard isCurrentRuntime(generation) else { return }
                    try await bridge.waitForLifecycleCheckpoint(
                        operationID: operationID
                    )
                    guard isCurrentRuntime(generation) else { return }
                }
            }
            guard isCurrentRuntime(generation) else { return }
            overlayModel.captureStatus = sessionController?.state == .paused ? .paused : .listening
            overlayModel.send(.serviceRecovered)
            statusCode = nil
        } catch {
            guard isCurrentRuntime(generation) else { return }
            if let sessionController, sessionController.state == .active {
                try? await sessionController.pause()
            }
            guard isCurrentRuntime(generation) else { return }
            let code = lastRuntimeErrorCode ?? normalized(
                    error,
                    fallback: "service_recovery_failed_\(Self.recoveryCode(reason))"
                )
            lastRuntimeErrorCode = nil
            if let state = sessionController?.state, case .storageError = state {
                overlayModel.captureStatus = .paused
                overlayModel.controlStatus = .storageError
            } else {
                overlayModel.captureStatus = .recovering
            }
            overlayModel.send(.failed(requestID: nil, code: code))
            statusCode = code
        }
    }

    func handle(_ event: ServerEvent) {
        handle(event, runtimeGeneration: runtimeGeneration)
    }

    func runtimeEventSink() -> IPCEventSink {
        let generation = runtimeGeneration
        return { [weak self] event in
            await self?.handle(event, runtimeGeneration: generation)
        }
    }

    private func handle(_ event: ServerEvent, runtimeGeneration generation: UInt64) {
        guard generation == runtimeGeneration else { return }
        switch event {
        case let .transcriptPartial(value):
            guard value.channel == .remote else { return }
            if value.shouldInterruptCurrentRequest {
                overlayModel.send(.remoteSpeechStarted)
            }
        case let .transcriptFinal(value):
            if value.channel == .remote, value.shouldInterruptCurrentRequest {
                overlayModel.send(.remoteSpeechStarted)
            }
            let label = Self.shortTime.string(from: Date())
            let line = TranscriptSnippet(
                id: "\(value.sessionID.uuidString):\(value.utteranceID):\(value.revision)",
                timestampLabel: label,
                timelineSortKey: value.serviceEmittedMonotonicNanos,
                channel: value.channel,
                text: value.text
            )
            transcriptByIdentity[Self.transcriptKey(value.sessionID, value.utteranceID)] = line
            captureEndBySequence[value.endSequence] = value.captureEndMonotonicNanos
            overlayModel.send(.transcriptLine(line))
            if value.channel == .remote { overlayModel.send(.transcriptFinal(value.text)) }
        case let .retrievalStatus(value):
            if value.status == .started {
                if overlayModel.state.currentRequestID != value.requestID {
                    latencyRecordedRequestID = nil
                }
                if let assemblyID = value.assemblyID,
                   let assemblyRevision = value.assemblyRevision,
                   let assembledQuestion = value.assembledQuestion {
                    overlayModel.send(.questionAssembled(
                        requestID: value.requestID,
                        assemblyID: assemblyID,
                        revision: assemblyRevision,
                        text: assembledQuestion
                    ))
                } else {
                    overlayModel.send(.requestStarted(requestID: value.requestID))
                }
            }
        case let .evidenceDetail(value):
            let external = value.sources.map {
                ExternalKnowledgeSnippet(
                    id: $0.sourceID,
                    relativePath: $0.relativePath,
                    heading: $0.headingPath.isEmpty ? $0.title : $0.headingPath.joined(separator: " › "),
                    text: $0.content
                )
            }
            externalByRequest[value.requestID] = external
            overlayModel.send(.evidence(
                requestID: value.requestID,
                external: external,
                meeting: [],
                indexVersion: value.indexVersion
            ))
        case let .suggestionDelta(value):
            applyMeetingRefs(value)
            overlayModel.send(.suggestionDelta(value))
            recordFirstVisibleLatency(value)
        case let .suggestionFinal(value):
            applyMeetingRefs(value)
            overlayModel.send(.suggestionFinalReceived(
                value,
                timestampLabel: Self.shortTime.string(from: Date())
            ))
            recordFirstVisibleLatency(value)
        case let .degraded(value):
            let code = "\(value.component)_\(value.reason)"
            overlayModel.send(.failed(requestID: nil, code: code))
            statusCode = code
        case let .error(value):
            if Self.isTerminalSessionError(value.code) {
                recoverFromSessionDesynchronization(value.code)
                return
            }
            overlayModel.send(.failed(requestID: nil, code: value.code))
            lastRuntimeErrorCode = value.code
            statusCode = value.code
        default:
            break
        }
    }

    private func recoverFromSessionDesynchronization(_ code: String) {
        invalidateRuntimeGeneration()
        let action = sessionActionTask
        let recovery = serviceRecovery.cancelCurrent()
        sessionDesynchronization.begin { @MainActor [weak self] in
            guard let self else { return }
            await Self.performSessionDesynchronizationRecovery(
                activeAction: action,
                activeRecovery: recovery,
                discardLocal: { [weak self] in
                    guard let session = self?.sessionController else { return }
                    await session.discardAfterServiceLoss()
                },
                discardBridge: { [weak self] in
                    guard let bridge = self?.bridge else { return }
                    await bridge.discardSession()
                },
                teardown: { [weak self] in
                    guard let self else { return }
                    await self.teardownRuntime()
                },
                publishIdle: { [weak self] in
                    guard let self else { return }
                    let finalCode = self.statusCode == "service_cleanup_failed"
                        ? "service_cleanup_failed" : code
                    self.overlayModel.send(.cleared)
                    self.overlayModel.captureStatus = .idle
                    self.overlayModel.controlStatus = .idle
                    self.statusCode = finalCode
                }
            )
        }
    }

    private func applyMeetingRefs(_ event: SuggestionEvent) {
        let meeting = event.meetingRefs.compactMap { reference -> MeetingContextSnippet? in
            guard let transcript = transcriptByIdentity[
                Self.transcriptKey(reference.sessionID, reference.utteranceID)
            ] else { return nil }
            return MeetingContextSnippet(
                id: reference.refID,
                timestampLabel: transcript.timestampLabel,
                channel: reference.channel,
                text: transcript.text
            )
        }
        overlayModel.send(.evidence(
            requestID: event.requestID,
            external: externalByRequest[event.requestID] ?? [],
            meeting: meeting,
            indexVersion: overlayModel.state.indexVersion
        ))
    }

    private func recordFirstVisibleLatency(_ event: SuggestionEvent) {
        guard latencyRecordedRequestID != event.requestID,
              event.requestID == overlayModel.state.currentRequestID,
              let captureEnd = captureEndBySequence[event.endSequence] else { return }
        let now = ContinuousTime.system.nowNanoseconds()
        guard now >= captureEnd else { return }
        overlayModel.send(.latency(
            requestID: event.requestID,
            milliseconds: Int((now - captureEnd) / 1_000_000)
        ))
        latencyRecordedRequestID = event.requestID
    }

    private func startHeartbeat(_ client: WebSocketIPCClient) {
        heartbeatTask?.cancel()
        heartbeatTask = Task { @MainActor in
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(2))
                guard !Task.isCancelled else { return }
                await client.heartbeatTick(nowNanos: ContinuousTime.system.nowNanoseconds())
            }
        }
    }

    private func observeSupervisor(
        _ supervisor: CopilotServiceSupervisor,
        runtimeGeneration generation: UInt64
    ) {
        supervisorStateTask?.cancel()
        supervisorStateTask = Task { @MainActor [weak self] in
            for await state in supervisor.states() {
                guard let self, self.runtimeGeneration == generation else { return }
                switch state {
                case .recovering, .starting:
                    self.overlayModel.captureStatus = .recovering
                case let .needsUserAction(code):
                    self.statusCode = code
                    self.overlayModel.captureStatus = .recovering
                case .ready:
                    break
                case .stopped:
                    if self.sessionController?.state == .idle {
                        self.overlayModel.captureStatus = .idle
                    }
                }
            }
        }
    }

    private func restoreSelections() {
        if let bookmark = defaults.data(forKey: DefaultsKey.knowledgeBookmark),
           let selection = try? rootController.reopen(bookmarkData: bookmark) {
            knowledgeSelection = selection
            knowledgeRootPath = selection.canonicalURL.path
            beginAccessing(selection.canonicalURL)
            defaults.set(selection.bookmarkData, forKey: DefaultsKey.knowledgeBookmark)
            statusCode = selection.warningCode
        }
        if let bookmark = defaults.data(forKey: DefaultsKey.outputBookmark),
           let resolved = Self.resolveBookmark(bookmark) {
            let url = resolved.url
            outputURL = url
            outputRootPath = url.path
            beginAccessing(url)
            if resolved.stale,
               let refreshed = try? url.bookmarkData(
                    options: .withSecurityScope,
                    includingResourceValuesForKeys: nil,
                    relativeTo: nil
               ) {
                defaults.set(refreshed, forKey: DefaultsKey.outputBookmark)
            }
        }
        refreshStartAvailability()
    }

    static func deliveryDefaultRoots(
        appBundleURL: URL
    ) -> (knowledgeRoot: URL, outputRoot: URL)? {
#if DEBUG
        let deliveryRoot = appBundleURL.deletingLastPathComponent()
        let knowledge = deliveryRoot
            .appendingPathComponent("我的知识库", isDirectory: true)
            .standardizedFileURL
        let output = deliveryRoot
            .appendingPathComponent("会议纪要", isDirectory: true)
            .standardizedFileURL
        let keys: Set<URLResourceKey> = [.isDirectoryKey]
        guard (try? knowledge.resourceValues(forKeys: keys).isDirectory) == true,
              (try? output.resourceValues(forKeys: keys).isDirectory) == true else {
            return nil
        }
        return (knowledgeRoot: knowledge, outputRoot: output)
#else
        return nil
#endif
    }

    private func restoreDeliveryDefaultRootsIfNeeded() {
        guard knowledgeSelection == nil || outputURL == nil,
              let roots = Self.deliveryDefaultRoots(appBundleURL: Bundle.main.bundleURL) else {
            return
        }
        if knowledgeSelection == nil,
           let selection = try? rootController.select(roots.knowledgeRoot) {
            knowledgeSelection = selection
            knowledgeRootPath = selection.canonicalURL.path
            beginAccessing(selection.canonicalURL)
            defaults.set(selection.bookmarkData, forKey: DefaultsKey.knowledgeBookmark)
        }
        if outputURL == nil {
            outputURL = roots.outputRoot
            outputRootPath = roots.outputRoot.path
            if let bookmark = try? roots.outputRoot.bookmarkData(
                options: [], includingResourceValuesForKeys: nil, relativeTo: nil
            ) {
                defaults.set(bookmark, forKey: DefaultsKey.outputBookmark)
            }
            beginAccessing(roots.outputRoot)
        }
        refreshStartAvailability()
    }

    private func refreshStartAvailability() {
        if knowledgeSelection == nil || outputURL == nil {
            overlayModel.startDisabledReason = "Setup required: select knowledge and notes roots."
        } else {
            overlayModel.startDisabledReason = nil
        }
    }

    private func refreshCredentialState(populateDraft: Bool = false) {
        let reference = CredentialReference(
            service: credentialService,
            account: llmCredentialReferenceID
        )
        var stored = try? credentialStore.load(reference)
        defer {
            let storedByteCount = stored?.count ?? 0
            if storedByteCount > 0 {
                stored?.resetBytes(in: 0..<storedByteCount)
            }
        }
        credentialConfigured = stored?.isEmpty == false
        guard populateDraft else { return }
        let value = stored.flatMap { String(data: $0, encoding: .utf8) } ?? ""
        replaceAPIKeyDraft(value, hasUnsavedChanges: false)
    }

    private func replaceAPIKeyDraft(
        _ value: String,
        hasUnsavedChanges: Bool
    ) {
        isUpdatingCredentialDraft = true
        apiKeyDraft = value
        isUpdatingCredentialDraft = false
        apiKeyHasUnsavedChanges = hasUnsavedChanges
    }

    private func markProviderConfigurationChanged() {
        guard !isUpdatingProviderDraft, !isUpdatingCredentialDraft else { return }
        providerDraftRevision &+= 1
        providerConfigurationSaveState = .unsaved
        if statusCode == "llm_configuration_invalid"
            || statusCode == "credential_save_failed" {
            statusCode = nil
        }
    }

    private func installOverlayActions() {
        overlayModel.configureMeetingActions(
            start: { [weak self] in self?.startMeeting() },
            pauseResume: { [weak self] in self?.pauseOrResume() },
            end: { [weak self] in self?.endMeeting() },
            forceGenerate: { [weak self] in self?.forceGenerate() },
            setLanguage: { [weak self] language in self?.setLanguage(language) }
        )
    }

    private func invalidateRuntime() {
        guard !hasUnfinishedMeeting, sessionActionTask == nil else {
            statusCode = "end_meeting_before_reconfiguring"
            return
        }
        scheduleRuntimeTeardown()
    }

    private func teardownRuntime() async {
        scheduleRuntimeTeardown()
        if let runtimeTeardownTask {
            let cleanupAttested = await runtimeTeardownTask.value
            self.runtimeTeardownTask = nil
            if !cleanupAttested {
                statusCode = "service_cleanup_failed"
            }
        }
    }

    private func scheduleRuntimeTeardown() {
        invalidateRuntimeGeneration()
        heartbeatTask?.cancel()
        supervisorStateTask?.cancel()
        let client = self.client
        let activeSupervisor = self.supervisor
        let previous = runtimeTeardownTask
        runtimeTeardownTask = Task { @MainActor in
            _ = await previous?.value
            await client?.close()
            let target = activeSupervisor ?? self.quarantinedSupervisor
            self.quarantinedSupervisor = nil
            let cleanupAttested = await target?.stopAndAttestExit() ?? true
            if cleanupAttested {
                if self.statusCode == "service_cleanup_failed" {
                    self.statusCode = nil
                }
            } else {
                self.quarantinedSupervisor = target
                self.statusCode = "service_cleanup_failed"
            }
            return cleanupAttested
        }
        heartbeatTask = nil
        supervisorStateTask = nil
        self.client = nil
        self.supervisor = nil
        bridge = nil
        replayBuffer = nil
        configureCommand = nil
        sessionController = nil
        runtimeValidationStatus = nil
        recoveredMeetingAwaitingAttach = false
        overlayModel.captureStatus = .idle
        overlayModel.controlStatus = .idle
    }

    private var hasUnfinishedMeeting: Bool {
        guard let state = sessionController?.state else { return false }
        switch state {
        case .starting, .active, .paused, .ending, .storageError:
            return true
        case .idle, .requiresAttention:
            return false
        }
    }

    private var providerSettingsAreSaved: Bool {
        let savedBaseURL = defaults.string(forKey: DefaultsKey.baseURL) ?? "https://api.deepseek.com"
        let savedModel = defaults.string(forKey: DefaultsKey.modelID) ?? "deepseek-v4-flash"
        let savedWindowValue = defaults.integer(forKey: DefaultsKey.contextWindow)
        let savedWindow = savedWindowValue >= 2_048 ? savedWindowValue : 65_536
        let savedAdaptive = defaults.object(forKey: DefaultsKey.adaptiveQuality) as? Bool ?? true
        return baseURL == savedBaseURL
            && modelID == savedModel
            && contextWindowTokens == savedWindow
            && adaptiveQualityEnabled == savedAdaptive
            && !apiKeyHasUnsavedChanges
    }

    private func canFinishForShutdown(_ state: MeetingLifecycleState) -> Bool {
        if case .storageError = state { return true }
        return state == .active || state == .paused
    }

    private func handleCaptureDegraded(_: String, runtimeGeneration generation: UInt64) {
        guard generation == runtimeGeneration else { return }
        statusCode = "audio_capture_degraded"
        overlayModel.captureStatus = .recovering
    }

    private func handleCaptureTransportFailure(runtimeGeneration generation: UInt64) {
        guard generation == runtimeGeneration else { return }
        statusCode = "audio_transport_send_failed"
        overlayModel.captureStatus = .recovering
    }

    private func chooseDirectory(title: String) -> URL? {
        let panel = NSOpenPanel()
        panel.title = title
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.canCreateDirectories = true
        return panel.runModal() == .OK ? panel.url : nil
    }

    private func beginAccessing(_ url: URL) {
        if url.startAccessingSecurityScopedResource() {
            securityScopedURLs.append(url)
        }
    }

    private func stopAccessing(_ url: URL?) {
        guard let url, let index = securityScopedURLs.firstIndex(of: url) else { return }
        securityScopedURLs.remove(at: index).stopAccessingSecurityScopedResource()
    }

    private func normalized(_ error: Error, fallback: String) -> String {
        if let error = error as? MeetingSessionError {
            switch error {
            case .checkpointDeadlineExceeded: return "checkpoint_timeout"
            case let .service(code), let .capture(code): return code
            case .invalidTransition: return "invalid_transition"
            }
        }
        return fallback
    }

    private static func resolveBookmark(_ data: Data) -> (url: URL, stale: Bool)? {
        var stale = false
        if let url = try? URL(
            resolvingBookmarkData: data,
            options: [.withSecurityScope, .withoutUI],
            relativeTo: nil,
            bookmarkDataIsStale: &stale
        ).resolvingSymlinksInPath().standardizedFileURL {
            return (url, stale)
        }
        stale = false
        guard let url = try? URL(
            resolvingBookmarkData: data,
            options: .withoutUI,
            relativeTo: nil,
            bookmarkDataIsStale: &stale
        ).resolvingSymlinksInPath().standardizedFileURL else { return nil }
        return (url, stale)
    }

    private static func serviceLaunchSpec() throws -> ServiceLaunchSpec {
        try MeetingServiceLaunchResolver.makeLaunchSpec()
    }

    private static func timestampTitle() -> String {
        "Meeting \(shortTime.string(from: Date()))"
    }

    private static func recoveryCode(_ reason: IPCRecoveryReason) -> String {
        switch reason {
        case .transportClosed: "transport_closed"
        case .heartbeatTimeout: "heartbeat_timeout"
        case .protocolViolation: "protocol_violation"
        }
    }

    private static func transcriptKey(_ sessionID: UUID, _ utteranceID: String) -> String {
        "\(sessionID.uuidString):\(utteranceID)"
    }

    private func invalidateRuntimeGeneration() {
        runtimeGeneration &+= 1
    }

    private func isCurrentRuntime(_ generation: UInt64) -> Bool {
        generation == runtimeGeneration && !Task.isCancelled
    }

    private static let shortTime: DateFormatter = {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.dateFormat = "HH:mm:ss"
        return formatter
    }()
}
