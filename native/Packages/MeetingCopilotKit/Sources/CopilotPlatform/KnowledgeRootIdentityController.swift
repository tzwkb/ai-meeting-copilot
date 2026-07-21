import CopilotCore
import CryptoKit
import Darwin
import Foundation

public struct KnowledgeRootResourceSnapshot: Equatable, Sendable {
    public let canonicalURL: URL
    public let volumeUUID: UUID
    public let documentIdentifier: String?

    public init(canonicalURL: URL, volumeUUID: UUID, documentIdentifier: String?) {
        self.canonicalURL = canonicalURL
        self.volumeUUID = volumeUUID
        self.documentIdentifier = documentIdentifier
    }
}

public struct KnowledgeRootSelection: Equatable, Sendable {
    public let canonicalURL: URL
    public let identity: KnowledgeRootIdentity
    public let bookmarkData: Data
    public let warningCode: String?

    public init(
        canonicalURL: URL,
        identity: KnowledgeRootIdentity,
        bookmarkData: Data,
        warningCode: String?
    ) {
        self.canonicalURL = canonicalURL
        self.identity = identity
        self.bookmarkData = bookmarkData
        self.warningCode = warningCode
    }
}

public struct StoredKnowledgeRootIdentity: Codable, Equatable, Sendable {
    public let rootUUID: UUID
    public let volumeUUID: UUID
    public let identityKind: KnowledgeRootIdentityKind
    public let identityProofSHA256: String
    public let canonicalPathSHA256: String
    public let canonicalPath: String
    public let bookmarkData: Data

    public init(
        rootUUID: UUID,
        volumeUUID: UUID,
        identityKind: KnowledgeRootIdentityKind,
        identityProofSHA256: String,
        canonicalPathSHA256: String,
        canonicalPath: String,
        bookmarkData: Data
    ) {
        self.rootUUID = rootUUID
        self.volumeUUID = volumeUUID
        self.identityKind = identityKind
        self.identityProofSHA256 = identityProofSHA256
        self.canonicalPathSHA256 = canonicalPathSHA256
        self.canonicalPath = canonicalPath
        self.bookmarkData = bookmarkData
    }
}

public enum KnowledgeRootIdentityError: Error, Equatable, Sendable {
    case notAbsolute
    case notDirectory
    case missingVolumeUUID
    case mirrorConflict
    case bookmarkResolutionFailed
}

public protocol KnowledgeRootResourceResolving: Sendable {
    func snapshot(for url: URL) throws -> KnowledgeRootResourceSnapshot
}

public protocol KnowledgeRootBookmarking: Sendable {
    func create(for url: URL) throws -> Data
    func resolve(_ data: Data) throws -> (url: URL, stale: Bool)
}

public protocol KnowledgeRootIdentityStoring: Sendable {
    func load() throws -> [StoredKnowledgeRootIdentity]
    func save(_ records: [StoredKnowledgeRootIdentity]) throws
}

public enum KnowledgeRootPathCanonicalizer {
    public static func canonicalDirectoryURL(_ url: URL) throws -> URL {
        guard url.isFileURL, url.path.hasPrefix("/") else {
            throw KnowledgeRootIdentityError.notAbsolute
        }
        guard let resolved = url.path.withCString({
            Darwin.realpath($0, nil)
        }) else {
            throw KnowledgeRootIdentityError.notDirectory
        }
        defer { Darwin.free(resolved) }
        let canonicalURL = URL(
            fileURLWithPath: String(cString: resolved),
            isDirectory: true
        )
        let values = try canonicalURL.resourceValues(forKeys: [.isDirectoryKey])
        guard values.isDirectory == true else {
            throw KnowledgeRootIdentityError.notDirectory
        }
        return canonicalURL
    }
}

public struct FoundationKnowledgeRootResolver: KnowledgeRootResourceResolving {
    public init() {}

    public func snapshot(for url: URL) throws -> KnowledgeRootResourceSnapshot {
        let canonicalURL = try KnowledgeRootPathCanonicalizer.canonicalDirectoryURL(url)
        let values = try canonicalURL.resourceValues(forKeys: [
            .isDirectoryKey,
            .volumeUUIDStringKey,
            .documentIdentifierKey,
        ])
        guard values.isDirectory == true else {
            throw KnowledgeRootIdentityError.notDirectory
        }
        guard let volume = values.volumeUUIDString.flatMap(UUID.init(uuidString:)) else {
            throw KnowledgeRootIdentityError.missingVolumeUUID
        }
        let identifier = values.documentIdentifier.map(String.init)
        return KnowledgeRootResourceSnapshot(
            canonicalURL: canonicalURL,
            volumeUUID: volume,
            documentIdentifier: identifier
        )
    }
}

public struct SecurityScopedKnowledgeRootBookmarker: KnowledgeRootBookmarking {
    public init() {}

    public func create(for url: URL) throws -> Data {
        if let scoped = try? url.bookmarkData(
            options: .withSecurityScope,
            includingResourceValuesForKeys: nil,
            relativeTo: nil
        ) {
            return scoped
        }
        return try url.bookmarkData(
            options: [],
            includingResourceValuesForKeys: nil,
            relativeTo: nil
        )
    }

    public func resolve(_ data: Data) throws -> (url: URL, stale: Bool) {
        var stale = false
        if let url = try? URL(
            resolvingBookmarkData: data,
            options: [.withSecurityScope, .withoutUI],
            relativeTo: nil,
            bookmarkDataIsStale: &stale
        ) {
            return (url, stale)
        }
        stale = false
        let url = try URL(
            resolvingBookmarkData: data,
            options: .withoutUI,
            relativeTo: nil,
            bookmarkDataIsStale: &stale
        )
        return (url, stale)
    }
}

public final class FileKnowledgeRootIdentityStore: KnowledgeRootIdentityStoring, @unchecked Sendable {
    private let fileURL: URL
    private let lock = NSLock()

    public init(fileURL: URL) {
        self.fileURL = fileURL
    }

    public func load() throws -> [StoredKnowledgeRootIdentity] {
        lock.lock()
        defer { lock.unlock() }
        guard FileManager.default.fileExists(atPath: fileURL.path) else { return [] }
        return try JSONDecoder().decode(
            [StoredKnowledgeRootIdentity].self,
            from: Data(contentsOf: fileURL)
        )
    }

    public func save(_ records: [StoredKnowledgeRootIdentity]) throws {
        lock.lock()
        defer { lock.unlock() }
        let directory = fileURL.deletingLastPathComponent()
        try FileManager.default.createDirectory(
            at: directory,
            withIntermediateDirectories: true,
            attributes: [.posixPermissions: 0o700]
        )
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o700],
            ofItemAtPath: directory.path
        )
        let data = try JSONEncoder().encode(records)
        try data.write(to: fileURL, options: .atomic)
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o600],
            ofItemAtPath: fileURL.path
        )
    }
}

@MainActor
public final class KnowledgeRootIdentityController {
    private let resolver: any KnowledgeRootResourceResolving
    private let bookmarker: any KnowledgeRootBookmarking
    private let store: any KnowledgeRootIdentityStoring
    private let launchID: UUID

    public init(
        resolver: any KnowledgeRootResourceResolving = FoundationKnowledgeRootResolver(),
        bookmarker: any KnowledgeRootBookmarking = SecurityScopedKnowledgeRootBookmarker(),
        store: any KnowledgeRootIdentityStoring,
        launchID: UUID = UUID()
    ) {
        self.resolver = resolver
        self.bookmarker = bookmarker
        self.store = store
        self.launchID = launchID
    }

    public func select(_ url: URL) throws -> KnowledgeRootSelection {
        let snapshot = try resolver.snapshot(for: url)
        let bookmark = try bookmarker.create(for: snapshot.canonicalURL)
        var records = try store.load()
        let path = snapshot.canonicalURL.path.precomposedStringWithCanonicalMapping
        let pathHash = Self.sha256(path)

        let record: StoredKnowledgeRootIdentity
        let warning: String?
        if let documentIdentifier = snapshot.documentIdentifier {
            let proof = Self.sha256([
                "document_identifier_v1",
                snapshot.volumeUUID.uuidString.lowercased(),
                documentIdentifier,
            ])
            let existing = records.first {
                $0.identityKind == .documentIdentifier
                    && $0.volumeUUID == snapshot.volumeUUID
                    && $0.identityProofSHA256 == proof
            }
            record = StoredKnowledgeRootIdentity(
                rootUUID: existing?.rootUUID ?? UUID(),
                volumeUUID: snapshot.volumeUUID,
                identityKind: .documentIdentifier,
                identityProofSHA256: proof,
                canonicalPathSHA256: pathHash,
                canonicalPath: path,
                bookmarkData: bookmark
            )
            warning = nil
            records.removeAll {
                $0.identityKind == .documentIdentifier
                    && $0.volumeUUID == snapshot.volumeUUID
                    && $0.identityProofSHA256 == proof
            }
        } else {
            let existing = records.reversed().first {
                $0.identityKind == .launchFallback
                    && $0.volumeUUID == snapshot.volumeUUID
                    && $0.canonicalPathSHA256 == pathHash
            }
            let rootUUID = existing?.rootUUID ?? UUID()
            let proof = existing?.identityProofSHA256 ?? Self.sha256([
                "launch_bound_fallback_v1",
                launchID.uuidString.lowercased(),
                snapshot.volumeUUID.uuidString.lowercased(),
                path,
            ])
            record = StoredKnowledgeRootIdentity(
                rootUUID: rootUUID,
                volumeUUID: snapshot.volumeUUID,
                identityKind: .launchFallback,
                identityProofSHA256: proof,
                canonicalPathSHA256: pathHash,
                canonicalPath: path,
                bookmarkData: bookmark
            )
            warning = "root_identity_path_bound"
            records.removeAll {
                $0.identityKind == .launchFallback
                    && $0.volumeUUID == snapshot.volumeUUID
                    && $0.canonicalPathSHA256 == pathHash
            }
        }
        records.append(record)
        try store.save(records)
        return selection(record: record, url: snapshot.canonicalURL, warning: warning)
    }

    public func reopen(bookmarkData: Data) throws -> KnowledgeRootSelection {
        let resolved: (url: URL, stale: Bool)
        do {
            resolved = try bookmarker.resolve(bookmarkData)
        } catch {
            throw KnowledgeRootIdentityError.bookmarkResolutionFailed
        }
        return try select(resolved.url)
    }

    public func validateMirror(
        _ mirrored: KnowledgeRootIdentity,
        selected: KnowledgeRootSelection
    ) throws {
        guard mirrored == selected.identity else {
            throw KnowledgeRootIdentityError.mirrorConflict
        }
    }

    private func selection(
        record: StoredKnowledgeRootIdentity,
        url: URL,
        warning: String?
    ) -> KnowledgeRootSelection {
        KnowledgeRootSelection(
            canonicalURL: url,
            identity: KnowledgeRootIdentity(
                rootUUID: record.rootUUID,
                volumeUUID: record.identityKind == .documentIdentifier ? record.volumeUUID : nil,
                identityKind: record.identityKind,
                identityProofSHA256: record.identityProofSHA256,
                canonicalPathSHA256: record.canonicalPathSHA256
            ),
            bookmarkData: record.bookmarkData,
            warningCode: warning
        )
    }

    private static func sha256(_ fields: [String]) -> String {
        let encoded = (try? JSONEncoder().encode(fields)) ?? Data()
        return SHA256.hash(data: encoded).map { String(format: "%02x", $0) }.joined()
    }

    private static func sha256(_ value: String) -> String {
        SHA256.hash(data: Data(value.utf8)).map { String(format: "%02x", $0) }.joined()
    }
}
