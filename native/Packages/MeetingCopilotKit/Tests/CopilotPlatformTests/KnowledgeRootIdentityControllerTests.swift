import CopilotCore
@testable import CopilotPlatform
import XCTest

@MainActor
final class KnowledgeRootIdentityControllerTests: XCTestCase {
    private let volumeA = UUID(uuidString: "11111111-1111-1111-1111-111111111111")!
    private let volumeB = UUID(uuidString: "22222222-2222-2222-2222-222222222222")!

    func testStableDocumentIdentitySurvivesRestartAndSameVolumeMove() throws {
        let store = MemoryIdentityStore()
        let resolver = FakeRootResolver(volume: volumeA, documentIdentifier: "document-7")
        let first = makeController(resolver: resolver, store: store, launch: "aaaaaaaa")
        let initial = try first.select(URL(fileURLWithPath: "/vault-a"))

        resolver.canonicalPath = "/moved/vault-a"
        let restarted = makeController(resolver: resolver, store: store, launch: "bbbbbbbb")
        let moved = try restarted.select(URL(fileURLWithPath: "/alias"))

        XCTAssertEqual(initial.identity.rootUUID, moved.identity.rootUUID)
        XCTAssertEqual(initial.identity.identityProofSHA256, moved.identity.identityProofSHA256)
        XCTAssertNotEqual(initial.identity.canonicalPathSHA256, moved.identity.canonicalPathSHA256)
    }

    func testCopyOrReplacementAtSamePathGetsNewRootUUID() throws {
        let store = MemoryIdentityStore()
        let resolver = FakeRootResolver(volume: volumeA, documentIdentifier: "original")
        let controller = makeController(resolver: resolver, store: store, launch: "aaaaaaaa")
        let original = try controller.select(URL(fileURLWithPath: "/vault"))
        resolver.documentIdentifier = "replacement"
        let replacement = try controller.select(URL(fileURLWithPath: "/vault"))
        XCTAssertNotEqual(original.identity.rootUUID, replacement.identity.rootUUID)
    }

    func testCrossVolumeMoveGetsNewIdentity() throws {
        let store = MemoryIdentityStore()
        let resolver = FakeRootResolver(volume: volumeA, documentIdentifier: "document-7")
        let controller = makeController(resolver: resolver, store: store, launch: "aaaaaaaa")
        let first = try controller.select(URL(fileURLWithPath: "/vault"))
        resolver.volume = volumeB
        let second = try controller.select(URL(fileURLWithPath: "/vault"))
        XCTAssertNotEqual(first.identity.rootUUID, second.identity.rootUUID)
    }

    func testFallbackIdentityIsReusedOnlyWithinOneLaunch() throws {
        let store = MemoryIdentityStore()
        let resolver = FakeRootResolver(volume: volumeA, documentIdentifier: nil)
        let firstController = makeController(resolver: resolver, store: store, launch: "aaaaaaaa")
        let first = try firstController.select(URL(fileURLWithPath: "/network-vault"))
        let sameLaunch = try firstController.select(URL(fileURLWithPath: "/network-vault"))
        let nextController = makeController(resolver: resolver, store: store, launch: "bbbbbbbb")
        let nextLaunch = try nextController.select(URL(fileURLWithPath: "/network-vault"))

        XCTAssertEqual(first.identity.rootUUID, sameLaunch.identity.rootUUID)
        XCTAssertNotEqual(first.identity.rootUUID, nextLaunch.identity.rootUUID)
        XCTAssertEqual(nextLaunch.warningCode, "root_identity_not_persistent")
    }

    func testStaleBookmarkRefreshStillCreatesLaunchBoundFallback() throws {
        let store = MemoryIdentityStore()
        let resolver = FakeRootResolver(volume: volumeA, documentIdentifier: nil)
        let bookmarker = FakeBookmarker(resolvedPath: "/network-vault", stale: true)
        let controller = KnowledgeRootIdentityController(
            resolver: resolver,
            bookmarker: bookmarker,
            store: store,
            launchID: UUID(uuidString: "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")!
        )
        let selection = try controller.reopen(bookmarkData: Data("old".utf8))
        XCTAssertEqual(selection.warningCode, "root_identity_not_persistent")
        XCTAssertEqual(bookmarker.createCount, 1)
    }

    func testConflictingPythonMirrorIsRejectedWithoutFilesystemMutation() throws {
        let store = MemoryIdentityStore()
        let resolver = FakeRootResolver(volume: volumeA, documentIdentifier: "document-7")
        let controller = makeController(resolver: resolver, store: store, launch: "aaaaaaaa")
        let selected = try controller.select(URL(fileURLWithPath: "/vault"))
        let forged = KnowledgeRootIdentity(
            rootUUID: UUID(),
            volumeUUID: selected.identity.volumeUUID,
            identityKind: selected.identity.identityKind,
            identityProofSHA256: selected.identity.identityProofSHA256,
            canonicalPathSHA256: selected.identity.canonicalPathSHA256
        )
        XCTAssertThrowsError(try controller.validateMirror(forged, selected: selected))
    }

    private func makeController(
        resolver: FakeRootResolver,
        store: MemoryIdentityStore,
        launch: String
    ) -> KnowledgeRootIdentityController {
        KnowledgeRootIdentityController(
            resolver: resolver,
            bookmarker: FakeBookmarker(resolvedPath: resolver.canonicalPath),
            store: store,
            launchID: UUID(uuidString: "\(launch)-aaaa-aaaa-aaaa-aaaaaaaaaaaa")!
        )
    }
}

private final class FakeRootResolver: KnowledgeRootResourceResolving, @unchecked Sendable {
    var volume: UUID
    var documentIdentifier: String?
    var canonicalPath: String

    init(volume: UUID, documentIdentifier: String?, canonicalPath: String = "/vault") {
        self.volume = volume
        self.documentIdentifier = documentIdentifier
        self.canonicalPath = canonicalPath
    }

    func snapshot(for _: URL) throws -> KnowledgeRootResourceSnapshot {
        KnowledgeRootResourceSnapshot(
            canonicalURL: URL(fileURLWithPath: canonicalPath),
            volumeUUID: volume,
            documentIdentifier: documentIdentifier
        )
    }
}

private final class FakeBookmarker: KnowledgeRootBookmarking, @unchecked Sendable {
    let resolvedPath: String
    let stale: Bool
    private(set) var createCount = 0

    init(resolvedPath: String, stale: Bool = false) {
        self.resolvedPath = resolvedPath
        self.stale = stale
    }

    func create(for url: URL) throws -> Data {
        createCount += 1
        return Data(url.path.utf8)
    }

    func resolve(_: Data) throws -> (url: URL, stale: Bool) {
        (URL(fileURLWithPath: resolvedPath), stale)
    }
}

private final class MemoryIdentityStore: KnowledgeRootIdentityStoring, @unchecked Sendable {
    private var records: [StoredKnowledgeRootIdentity] = []

    func load() throws -> [StoredKnowledgeRootIdentity] { records }
    func save(_ records: [StoredKnowledgeRootIdentity]) throws { self.records = records }
}
