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
}

private final class MemoryCredentialBackend: CredentialStoreBackend, @unchecked Sendable {
    private var values: [CredentialReference: Data] = [:]
    func load(_ reference: CredentialReference) throws -> Data? { values[reference] }
    func save(_ value: Data, for reference: CredentialReference) throws { values[reference] = value }
    func delete(_ reference: CredentialReference) throws { values[reference] = nil }
}
