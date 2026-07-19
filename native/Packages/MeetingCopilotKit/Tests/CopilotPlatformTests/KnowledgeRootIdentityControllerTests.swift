import CopilotCore
@testable import CopilotPlatform
import XCTest

@MainActor
final class KnowledgeRootIdentityControllerTests: XCTestCase {
    private let volumeA = UUID(uuidString: "11111111-1111-1111-1111-111111111111")!
    private let volumeB = UUID(uuidString: "22222222-2222-2222-2222-222222222222")!

    func testFileStoreRoundTripsWithPrivateMacOSPermissions() throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(
            UUID().uuidString,
            isDirectory: true
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let fileURL = directory.appendingPathComponent("knowledge-roots.json")
        let store = FileKnowledgeRootIdentityStore(fileURL: fileURL)
        let record = StoredKnowledgeRootIdentity(
            rootUUID: UUID(),
            volumeUUID: volumeA,
            identityKind: .launchFallback,
            identityProofSHA256: String(repeating: "a", count: 64),
            canonicalPathSHA256: String(repeating: "b", count: 64),
            canonicalPath: "/vault",
            bookmarkData: Data("bookmark".utf8)
        )

        try store.save([record])

        XCTAssertEqual(try store.load(), [record])
        let directoryMode = try XCTUnwrap(
            FileManager.default.attributesOfItem(atPath: directory.path)[.posixPermissions]
                as? NSNumber
        )
        let fileMode = try XCTUnwrap(
            FileManager.default.attributesOfItem(atPath: fileURL.path)[.posixPermissions]
                as? NSNumber
        )
        XCTAssertEqual(directoryMode.intValue & 0o777, 0o700)
        XCTAssertEqual(fileMode.intValue & 0o777, 0o600)
    }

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

    func testFallbackIdentityReusesUUIDAndProofAcrossControllerRestart() throws {
        let store = MemoryIdentityStore()
        let resolver = FakeRootResolver(
            volume: volumeA,
            documentIdentifier: nil,
            canonicalPath: "/network-vault"
        )
        let firstController = makeController(resolver: resolver, store: store, launch: "aaaaaaaa")
        let first = try firstController.select(URL(fileURLWithPath: "/network-vault"))
        let restarted = makeController(resolver: resolver, store: store, launch: "bbbbbbbb")
        let reopened = try restarted.reopen(bookmarkData: first.bookmarkData)

        XCTAssertEqual(reopened.identity.rootUUID, first.identity.rootUUID)
        XCTAssertEqual(
            reopened.identity.identityProofSHA256,
            first.identity.identityProofSHA256
        )
        XCTAssertEqual(reopened.warningCode, "root_identity_path_bound")
    }

    func testFallbackSelectionKeepsNewestIdentityAndCollapsesDuplicates() throws {
        let store = MemoryIdentityStore()
        let resolver = FakeRootResolver(
            volume: volumeA,
            documentIdentifier: nil,
            canonicalPath: "/network-vault"
        )
        let firstController = makeController(
            resolver: resolver, store: store, launch: "aaaaaaaa"
        )
        let first = try firstController.select(URL(fileURLWithPath: "/network-vault"))
        let old = try XCTUnwrap(try store.load().first)
        let newestUUID = UUID(uuidString: "33333333-3333-3333-3333-333333333333")!
        let newestProof = String(repeating: "f", count: 64)
        let newest = StoredKnowledgeRootIdentity(
            rootUUID: newestUUID,
            volumeUUID: volumeA,
            identityKind: .launchFallback,
            identityProofSHA256: newestProof,
            canonicalPathSHA256: first.identity.canonicalPathSHA256,
            canonicalPath: "/network-vault",
            bookmarkData: Data("newest".utf8)
        )
        let unrelated = StoredKnowledgeRootIdentity(
            rootUUID: UUID(uuidString: "44444444-4444-4444-4444-444444444444")!,
            volumeUUID: volumeB,
            identityKind: .launchFallback,
            identityProofSHA256: String(repeating: "e", count: 64),
            canonicalPathSHA256: String(repeating: "d", count: 64),
            canonicalPath: "/other-vault",
            bookmarkData: Data("other".utf8)
        )
        try store.save([old, unrelated, newest])

        let restarted = makeController(
            resolver: resolver, store: store, launch: "bbbbbbbb"
        )
        let selected = try restarted.reopen(bookmarkData: newest.bookmarkData)
        let stored = try store.load()
        let matching = stored.filter {
            $0.identityKind == .launchFallback
                && $0.volumeUUID == volumeA
                && $0.canonicalPathSHA256 == first.identity.canonicalPathSHA256
        }

        XCTAssertEqual(selected.identity.rootUUID, newestUUID)
        XCTAssertEqual(selected.identity.identityProofSHA256, newestProof)
        XCTAssertEqual(selected.bookmarkData, Data("/network-vault".utf8))
        XCTAssertEqual(matching.map(\.rootUUID), [newestUUID])
        XCTAssertTrue(stored.contains(unrelated))
    }

    func testFallbackSamePathOnDifferentVolumeGetsNewIdentity() throws {
        let store = MemoryIdentityStore()
        let resolver = FakeRootResolver(
            volume: volumeA,
            documentIdentifier: nil,
            canonicalPath: "/network-vault"
        )
        let firstController = makeController(
            resolver: resolver, store: store, launch: "aaaaaaaa"
        )
        let first = try firstController.select(URL(fileURLWithPath: "/network-vault"))

        resolver.volume = volumeB
        let restarted = makeController(
            resolver: resolver, store: store, launch: "bbbbbbbb"
        )
        let second = try restarted.select(URL(fileURLWithPath: "/network-vault"))

        XCTAssertNotEqual(first.identity.rootUUID, second.identity.rootUUID)
        XCTAssertNotEqual(
            first.identity.identityProofSHA256,
            second.identity.identityProofSHA256
        )
        XCTAssertEqual(try store.load().map(\.volumeUUID), [volumeA, volumeB])
    }

    func testStaleBookmarkRefreshUsesPathBoundFallback() throws {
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
        XCTAssertEqual(selection.warningCode, "root_identity_path_bound")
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
