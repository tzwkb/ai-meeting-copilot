import Darwin
import Foundation
import XCTest
@testable import CopilotPlatform

final class CredentialStoreTests: XCTestCase {
    func testExactServiceAndAccountReferenceRoundTripsBytes() throws {
        let backend = MemoryCredentialBackend()
        let store = CredentialStore(backend: backend)
        let reference = CredentialReference(service: "copilot.provider", account: "openai")
        try store.save(Data("secret".utf8), for: reference)
        XCTAssertEqual(try store.load(reference), Data("secret".utf8))
        XCTAssertNil(try store.load(.init(service: "copilot.provider", account: "other")))
        try store.delete(reference)
        XCTAssertNil(try store.load(reference))
    }

    func testLocalBackendRoundTripsWithPrivateModes() throws {
        let fixture = try LocalCredentialFixture()
        let backend = LocalCredentialFileBackend(
            fileURL: fixture.fileURL,
            expectedReference: fixture.reference
        )
        try backend.save(Data("sk-seeded-value".utf8), for: fixture.reference)
        XCTAssertEqual(try backend.load(fixture.reference), Data("sk-seeded-value".utf8))
        XCTAssertEqual(try fixture.mode(of: fixture.directoryURL), 0o700)
        XCTAssertEqual(try fixture.mode(of: fixture.fileURL), 0o600)
        try backend.delete(fixture.reference)
        try backend.delete(fixture.reference)
        XCTAssertNil(try backend.load(fixture.reference))
    }

    func testLocalBackendRejectsUnsafeFilesAndInvalidContentsWithoutLeakingData() throws {
        let secret = Data("sk-do-not-echo".utf8)
        let cases: [(name: String, scenario: LocalCredentialFailureScenario, expected: CredentialStoreError)] = [
            ("mode 0644", .file(secret, mode: 0o644), .localFileUnavailable),
            ("symlink", .symlink(secret), .localFileUnavailable),
            ("directory-as-file", .directory, .localFileUnavailable),
            ("empty data", .file(Data(), mode: 0o600), .invalidResult),
            ("16 KiB + 1 byte", .file(Data(repeating: 0x61, count: 16 * 1024 + 1), mode: 0o600), .invalidResult),
            ("embedded newline", .file(Data("sk-do-not-echo\n".utf8), mode: 0o600), .invalidResult),
            ("NUL", .file(Data("sk-do-not-echo\0".utf8), mode: 0o600), .invalidResult),
            ("surrounding whitespace", .file(Data(" sk-do-not-echo ".utf8), mode: 0o600), .invalidResult),
            ("mismatched reference", .mismatchedReference, .localFileUnavailable),
        ]

        for testCase in cases {
            let fixture = try LocalCredentialFixture()
            try fixture.prepare(testCase.scenario)
            let backend = LocalCredentialFileBackend(
                fileURL: fixture.fileURL,
                expectedReference: fixture.reference
            )

            XCTAssertThrowsError(
                try backend.load(fixture.reference(for: testCase.scenario)),
                testCase.name
            ) { error in
                XCTAssertEqual(error as? CredentialStoreError, testCase.expected, testCase.name)
                XCTAssertFalse(String(describing: error).contains("sk-do-not-echo"), testCase.name)
            }
        }
    }
}

private enum LocalCredentialFailureScenario {
    case file(Data, mode: mode_t)
    case symlink(Data)
    case directory
    case mismatchedReference
}

private final class LocalCredentialFixture {
    let reference = CredentialReference(
        service: "com.tzwkb.meetingcopilot.diagnostic",
        account: "deepseek"
    )
    let rootURL: URL
    let directoryURL: URL
    let fileURL: URL

    init() throws {
        rootURL = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        directoryURL = rootURL.appendingPathComponent("Credentials", isDirectory: true)
        fileURL = directoryURL.appendingPathComponent("deepseek.key", isDirectory: false)
        try FileManager.default.createDirectory(at: rootURL, withIntermediateDirectories: false)
        try setMode(0o700, at: rootURL)
    }

    deinit {
        try? FileManager.default.removeItem(at: rootURL)
    }

    func mode(of url: URL) throws -> mode_t {
        var metadata = stat()
        guard lstat(url.path, &metadata) == 0 else { throw posixError() }
        return metadata.st_mode & mode_t(S_IRWXU | S_IRWXG | S_IRWXO)
    }

    func prepare(_ scenario: LocalCredentialFailureScenario) throws {
        switch scenario {
        case let .file(data, mode):
            try createPrivateDirectory()
            guard FileManager.default.createFile(atPath: fileURL.path, contents: data) else {
                throw CocoaError(.fileWriteUnknown)
            }
            try setMode(mode, at: fileURL)
        case let .symlink(data):
            try createPrivateDirectory()
            let targetURL = rootURL.appendingPathComponent("symlink-target")
            guard FileManager.default.createFile(atPath: targetURL.path, contents: data) else {
                throw CocoaError(.fileWriteUnknown)
            }
            try FileManager.default.createSymbolicLink(at: fileURL, withDestinationURL: targetURL)
        case .directory:
            try createPrivateDirectory()
            try FileManager.default.createDirectory(at: fileURL, withIntermediateDirectories: false)
        case .mismatchedReference:
            break
        }
    }

    func reference(for scenario: LocalCredentialFailureScenario) -> CredentialReference {
        guard case .mismatchedReference = scenario else { return reference }
        return CredentialReference(
            service: "com.tzwkb.meetingcopilot.diagnostic",
            account: "other"
        )
    }

    private func createPrivateDirectory() throws {
        try FileManager.default.createDirectory(at: directoryURL, withIntermediateDirectories: false)
        try setMode(0o700, at: directoryURL)
    }
}

private func setMode(_ mode: mode_t, at url: URL) throws {
    guard chmod(url.path, mode) == 0 else { throw posixError() }
}

private func posixError() -> NSError {
    NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
}

private final class MemoryCredentialBackend: CredentialStoreBackend, @unchecked Sendable {
    private var values: [CredentialReference: Data] = [:]
    func load(_ reference: CredentialReference) throws -> Data? { values[reference] }
    func save(_ value: Data, for reference: CredentialReference) throws { values[reference] = value }
    func delete(_ reference: CredentialReference) throws { values[reference] = nil }
}
