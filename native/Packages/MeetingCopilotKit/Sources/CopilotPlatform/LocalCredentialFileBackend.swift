#if DEBUG
import Darwin
import Foundation

public struct LocalCredentialFileBackend: CredentialStoreBackend {
    public static let maximumByteCount = 16 * 1024
    public let fileURL: URL
    public let expectedReference: CredentialReference
    private let effectiveUserID: @Sendable () -> uid_t

    public init(fileURL: URL, expectedReference: CredentialReference) {
        self.init(
            fileURL: fileURL,
            expectedReference: expectedReference,
            effectiveUserID: { geteuid() }
        )
    }

    init(
        fileURL: URL,
        expectedReference: CredentialReference,
        effectiveUserID: @escaping @Sendable () -> uid_t
    ) {
        self.fileURL = fileURL.standardizedFileURL
        self.expectedReference = expectedReference
        self.effectiveUserID = effectiveUserID
    }

    public static func defaultDeepSeekURL(
        fileManager: FileManager = .default
    ) -> URL {
        credentialDirectory(fileManager: fileManager)
            .appendingPathComponent("deepseek.key", isDirectory: false)
    }

    public static func defaultLLMURL(
        fileManager: FileManager = .default
    ) -> URL {
        credentialDirectory(fileManager: fileManager)
            .appendingPathComponent("llm.key", isDirectory: false)
    }

    private static func credentialDirectory(
        fileManager: FileManager
    ) -> URL {
        let support = fileManager.urls(
            for: .applicationSupportDirectory,
            in: .userDomainMask
        ).first ?? fileManager.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support", isDirectory: true)
        return support
            .appendingPathComponent("AI-Meeting-Copilot", isDirectory: true)
            .appendingPathComponent("Credentials", isDirectory: true)
    }

    public func load(_ reference: CredentialReference) throws -> Data? {
        try validate(reference)
        let ownerUserID = effectiveUserID()
        guard try validateParent(allowMissing: true, ownerUserID: ownerUserID) else {
            return nil
        }

        let descriptor = open(fileURL.path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC)
        if descriptor == -1 {
            if errno == ENOENT { return nil }
            throw CredentialStoreError.localFileUnavailable
        }
        defer { _ = Darwin.close(descriptor) }

        var metadata = stat()
        guard fstat(descriptor, &metadata) == 0 else {
            throw CredentialStoreError.localFileUnavailable
        }
        guard isRegularFile(metadata),
              metadata.st_nlink == 1,
              metadata.st_uid == ownerUserID,
              permissions(of: metadata) == 0o600
        else {
            throw CredentialStoreError.localFileUnavailable
        }
        guard metadata.st_size > 0,
              metadata.st_size <= off_t(Self.maximumByteCount)
        else {
            throw CredentialStoreError.invalidResult
        }

        let value = try readAll(from: descriptor)
        try validate(value)
        return value
    }

    public func save(_ value: Data, for reference: CredentialReference) throws {
        try validate(reference)
        try validate(value)
        let ownerUserID = effectiveUserID()
        try createOrValidateParent(ownerUserID: ownerUserID)
        try validateExistingTarget(ownerUserID: ownerUserID)

        let temporaryURL = fileURL.deletingLastPathComponent().appendingPathComponent(
            ".\(fileURL.lastPathComponent).\(UUID().uuidString).tmp",
            isDirectory: false
        )
        var descriptor = open(
            temporaryURL.path,
            O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC,
            mode_t(0o600)
        )
        guard descriptor != -1 else { throw CredentialStoreError.localFileUnavailable }

        var shouldRemoveTemporaryFile = true
        defer {
            if descriptor != -1 { _ = Darwin.close(descriptor) }
            if shouldRemoveTemporaryFile { _ = unlink(temporaryURL.path) }
        }

        guard fchmod(descriptor, mode_t(0o600)) == 0 else {
            throw CredentialStoreError.localFileUnavailable
        }
        try writeAll(value, to: descriptor)
        try synchronize(descriptor)

        let closeResult = Darwin.close(descriptor)
        descriptor = -1
        guard closeResult == 0 else { throw CredentialStoreError.localFileUnavailable }
        guard rename(temporaryURL.path, fileURL.path) == 0 else {
            throw CredentialStoreError.localFileUnavailable
        }
        shouldRemoveTemporaryFile = false
    }

    public func delete(_ reference: CredentialReference) throws {
        try validate(reference)
        let ownerUserID = effectiveUserID()
        guard try validateParent(allowMissing: true, ownerUserID: ownerUserID) else {
            return
        }
        guard unlink(fileURL.path) == 0 else {
            if errno == ENOENT { return }
            throw CredentialStoreError.localFileUnavailable
        }
    }

    private var parentURL: URL {
        fileURL.deletingLastPathComponent()
    }

    private var containerURL: URL {
        parentURL.deletingLastPathComponent()
    }

    private func validate(_ reference: CredentialReference) throws {
        guard reference == expectedReference else {
            throw CredentialStoreError.localFileUnavailable
        }
    }

    private func validate(_ value: Data) throws {
        guard !value.isEmpty,
              value.count <= Self.maximumByteCount,
              !value.contains(0),
              !value.contains(0x0A),
              !value.contains(0x0D),
              let text = String(data: value, encoding: .utf8),
              text.trimmingCharacters(in: .whitespacesAndNewlines) == text
        else {
            throw CredentialStoreError.invalidResult
        }
    }

    private func createOrValidateParent(ownerUserID: uid_t) throws {
        try createOrValidateDirectory(at: containerURL, ownerUserID: ownerUserID)
        try createOrValidateDirectory(at: parentURL, ownerUserID: ownerUserID)
    }

    private func createOrValidateDirectory(at url: URL, ownerUserID: uid_t) throws {
        if try validateDirectory(at: url, allowMissing: true, ownerUserID: ownerUserID) {
            return
        }

        if mkdir(url.path, mode_t(0o700)) != 0, errno != EEXIST {
            throw CredentialStoreError.localFileUnavailable
        }
        guard try validateDirectory(
            at: url,
            allowMissing: false,
            ownerUserID: ownerUserID
        ) else {
            throw CredentialStoreError.localFileUnavailable
        }
    }

    private func validateParent(allowMissing: Bool, ownerUserID: uid_t) throws -> Bool {
        guard try validateDirectory(
            at: containerURL,
            allowMissing: allowMissing,
            ownerUserID: ownerUserID
        ) else {
            return false
        }
        return try validateDirectory(
            at: parentURL,
            allowMissing: allowMissing,
            ownerUserID: ownerUserID
        )
    }

    private func validateDirectory(
        at url: URL,
        allowMissing: Bool,
        ownerUserID: uid_t
    ) throws -> Bool {
        var metadata = stat()
        if lstat(url.path, &metadata) != 0 {
            if allowMissing, errno == ENOENT { return false }
            throw CredentialStoreError.localFileUnavailable
        }
        guard isDirectory(metadata),
              metadata.st_uid == ownerUserID,
              permissions(of: metadata) == 0o700
        else {
            throw CredentialStoreError.localFileUnavailable
        }
        return true
    }

    private func validateExistingTarget(ownerUserID: uid_t) throws {
        var metadata = stat()
        if lstat(fileURL.path, &metadata) != 0 {
            if errno == ENOENT { return }
            throw CredentialStoreError.localFileUnavailable
        }
        guard isRegularFile(metadata),
              metadata.st_nlink == 1,
              metadata.st_uid == ownerUserID,
              permissions(of: metadata) == 0o600
        else {
            throw CredentialStoreError.localFileUnavailable
        }
    }

    private func readAll(from descriptor: Int32) throws -> Data {
        var value = Data()
        var buffer = [UInt8](repeating: 0, count: 4096)

        while true {
            let count = buffer.withUnsafeMutableBytes { bytes in
                Darwin.read(descriptor, bytes.baseAddress, bytes.count)
            }
            if count == 0 { return value }
            if count == -1 {
                if errno == EINTR { continue }
                throw CredentialStoreError.localFileUnavailable
            }
            guard value.count + count <= Self.maximumByteCount else {
                throw CredentialStoreError.invalidResult
            }
            value.append(buffer, count: count)
        }
    }

    private func writeAll(_ value: Data, to descriptor: Int32) throws {
        try value.withUnsafeBytes { bytes in
            var offset = 0
            while offset < bytes.count {
                let count = Darwin.write(
                    descriptor,
                    bytes.baseAddress?.advanced(by: offset),
                    bytes.count - offset
                )
                if count == -1 {
                    if errno == EINTR { continue }
                    throw CredentialStoreError.localFileUnavailable
                }
                guard count > 0 else { throw CredentialStoreError.localFileUnavailable }
                offset += count
            }
        }
    }

    private func synchronize(_ descriptor: Int32) throws {
        while fsync(descriptor) != 0 {
            if errno == EINTR { continue }
            throw CredentialStoreError.localFileUnavailable
        }
    }

    private func permissions(of metadata: stat) -> mode_t {
        metadata.st_mode & mode_t(S_IRWXU | S_IRWXG | S_IRWXO)
    }

    private func isDirectory(_ metadata: stat) -> Bool {
        metadata.st_mode & mode_t(S_IFMT) == mode_t(S_IFDIR)
    }

    private func isRegularFile(_ metadata: stat) -> Bool {
        metadata.st_mode & mode_t(S_IFMT) == mode_t(S_IFREG)
    }
}
#endif
