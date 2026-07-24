import XCTest
import CopilotPlatform
import CopilotUI

@MainActor
final class MeetingRuntimeControllerDeliveryDefaultsTests: XCTestCase {
    func testLLMConnectTimeoutAllowsAColdTLSConnection() {
        XCTAssertEqual(MeetingRuntimeController.llmConnectTimeoutMilliseconds, 1_500)
    }

    func testProviderRoutingUsesEndpointWithoutExposingAnEditableProviderID() {
        XCTAssertEqual(
            MeetingRuntimeController.providerID(forBaseURL: "https://api.deepseek.com"),
            "deepseek"
        )
        XCTAssertEqual(
            MeetingRuntimeController.providerID(
                forBaseURL: "https://gateway.example.com/v1"
            ),
            "openai-compatible"
        )
    }

    func testDeliveryDefaultsUseSiblingKnowledgeAndOutputDirectories() throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        let app = root.appendingPathComponent("MeetingCopilot-Debug.app", isDirectory: true)
        let knowledge = root.appendingPathComponent("我的知识库", isDirectory: true)
        let output = root.appendingPathComponent("会议纪要", isDirectory: true)
        try FileManager.default.createDirectory(at: app, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: knowledge, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }

        let defaults = MeetingRuntimeController.deliveryDefaultRoots(appBundleURL: app)

        XCTAssertEqual(defaults?.knowledgeRoot, knowledge.standardizedFileURL)
        XCTAssertEqual(defaults?.outputRoot, output.standardizedFileURL)
    }

    func testDeliveryDefaultsAreAbsentWhenSiblingDirectoriesAreMissing() throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        let app = root.appendingPathComponent("MeetingCopilot-Debug.app", isDirectory: true)
        try FileManager.default.createDirectory(at: app, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }

        XCTAssertNil(MeetingRuntimeController.deliveryDefaultRoots(appBundleURL: app))
    }

    func testSavedCredentialLoadsIntoMaskedEditorWithoutBecomingDirty() throws {
        let backend = RuntimeCredentialBackend(
            reference: .init(
                service: "com.tzwkb.meetingcopilot",
                account: "primary-llm"
            ),
            value: Data("sk-current".utf8)
        )
        let controller = try makeController(backend: backend)

        XCTAssertEqual(controller.apiKeyDraft, "sk-current")
        XCTAssertTrue(controller.credentialConfigured)
        XCTAssertFalse(controller.apiKeyHasUnsavedChanges)
    }

    func testSavingCredentialKeepsCurrentValueVisibleAndClearsDirtyState() async throws {
        let reference = CredentialReference(
            service: "com.tzwkb.meetingcopilot",
            account: "primary-llm"
        )
        let backend = RuntimeCredentialBackend(reference: reference, value: nil)
        let controller = try makeController(backend: backend)
        controller.apiKeyDraft = "sk-new"

        XCTAssertTrue(controller.apiKeyHasUnsavedChanges)
        XCTAssertEqual(controller.providerConfigurationSaveState, .unsaved)
        await controller.saveProviderConfiguration()

        XCTAssertEqual(try backend.load(reference), Data("sk-new".utf8))
        XCTAssertEqual(controller.apiKeyDraft, "sk-new")
        XCTAssertTrue(controller.credentialConfigured)
        XCTAssertFalse(controller.apiKeyHasUnsavedChanges)
        XCTAssertEqual(controller.providerConfigurationSaveState, .saved)
    }

    func testModelAndEndpointPersistWithoutAnEditableProviderID() async throws {
        let reference = CredentialReference(
            service: "com.tzwkb.meetingcopilot",
            account: "primary-llm"
        )
        let backend = RuntimeCredentialBackend(
            reference: reference,
            value: Data("sk-current".utf8)
        )
        let suite = "MeetingRuntimeControllerProviderSettingsTests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defaults.removePersistentDomain(forName: suite)
        defaults.set("obsolete-custom-provider", forKey: "runtime.providerID")
        defer { defaults.removePersistentDomain(forName: suite) }

        let controller = MeetingRuntimeController(
            overlayModel: SuggestionOverlayModel(),
            defaults: defaults,
            credentialStore: CredentialStore(backend: backend)
        )
        controller.modelID = "deepseek-custom-flash"
        controller.baseURL = "https://gateway.example.com/v1/"
        await controller.saveProviderConfiguration()

        XCTAssertNil(controller.statusCode)
        XCTAssertEqual(defaults.string(forKey: "runtime.modelID"), "deepseek-custom-flash")
        XCTAssertEqual(defaults.string(forKey: "runtime.baseURL"), "https://gateway.example.com/v1")
        XCTAssertNil(defaults.object(forKey: "runtime.providerID"))
        XCTAssertEqual(try backend.load(reference), Data("sk-current".utf8))

        let reloaded = MeetingRuntimeController(
            overlayModel: SuggestionOverlayModel(),
            defaults: defaults,
            credentialStore: CredentialStore(backend: backend)
        )
        XCTAssertEqual(reloaded.modelID, "deepseek-custom-flash")
        XCTAssertEqual(reloaded.baseURL, "https://gateway.example.com/v1")
        XCTAssertEqual(reloaded.apiKeyDraft, "sk-current")
    }

    func testDeletingCredentialClearsStoreAndEditor() async throws {
        let reference = CredentialReference(
            service: "com.tzwkb.meetingcopilot",
            account: "primary-llm"
        )
        let backend = RuntimeCredentialBackend(
            reference: reference,
            value: Data("sk-delete-me".utf8)
        )
        let controller = try makeController(backend: backend)

        await controller.deleteProviderCredential()

        XCTAssertNil(try backend.load(reference))
        XCTAssertEqual(controller.apiKeyDraft, "")
        XCTAssertFalse(controller.credentialConfigured)
        XCTAssertFalse(controller.apiKeyHasUnsavedChanges)
    }

    private func makeController(
        backend: RuntimeCredentialBackend
    ) throws -> MeetingRuntimeController {
        let suite = "MeetingRuntimeControllerCredentialTests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defaults.removePersistentDomain(forName: suite)
        return MeetingRuntimeController(
            overlayModel: SuggestionOverlayModel(),
            defaults: defaults,
            credentialStore: CredentialStore(backend: backend)
        )
    }
}

private final class RuntimeCredentialBackend: CredentialStoreBackend, @unchecked Sendable {
    private let lock = NSLock()
    private let reference: CredentialReference
    private var value: Data?

    init(reference: CredentialReference, value: Data?) {
        self.reference = reference
        self.value = value
    }

    func load(_ reference: CredentialReference) throws -> Data? {
        lock.withLock {
            reference == self.reference ? value : nil
        }
    }

    func save(_ value: Data, for reference: CredentialReference) throws {
        guard reference == self.reference else {
            throw CredentialStoreError.invalidResult
        }
        lock.withLock {
            self.value = value
        }
    }

    func delete(_ reference: CredentialReference) throws {
        guard reference == self.reference else {
            throw CredentialStoreError.invalidResult
        }
        lock.withLock {
            value = nil
        }
    }
}
