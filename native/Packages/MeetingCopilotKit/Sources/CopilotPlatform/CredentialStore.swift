import Foundation
import Security

public struct CredentialReference: Hashable, Sendable {
    public let service: String
    public let account: String

    public init(service: String, account: String) {
        precondition(!service.isEmpty && !account.isEmpty)
        self.service = service
        self.account = account
    }
}

public enum CredentialStoreError: Error, Sendable, Equatable {
    case keychain(OSStatus)
    case localFileUnavailable
    case invalidResult
}

public protocol CredentialStoreBackend: Sendable {
    func load(_ reference: CredentialReference) throws -> Data?
    func save(_ value: Data, for reference: CredentialReference) throws
    func delete(_ reference: CredentialReference) throws
}

public struct CredentialStore: Sendable {
    private let backend: any CredentialStoreBackend

    public init(backend: any CredentialStoreBackend = KeychainCredentialBackend()) {
        self.backend = backend
    }

    public func load(_ reference: CredentialReference) throws -> Data? {
        try backend.load(reference)
    }

    public func save(_ value: Data, for reference: CredentialReference) throws {
        try backend.save(value, for: reference)
    }

    public func delete(_ reference: CredentialReference) throws {
        try backend.delete(reference)
    }
}

public struct KeychainCredentialBackend: CredentialStoreBackend {
    public init() {}

    public func load(_ reference: CredentialReference) throws -> Data? {
        var query = baseQuery(reference)
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var result: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &result)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess else { throw CredentialStoreError.keychain(status) }
        guard let value = result as? Data else { throw CredentialStoreError.invalidResult }
        return value
    }

    public func save(_ value: Data, for reference: CredentialReference) throws {
        let query = baseQuery(reference)
        let status = SecItemUpdate(
            query as CFDictionary,
            [kSecValueData as String: value] as CFDictionary
        )
        if status == errSecItemNotFound {
            var insert = query
            insert[kSecValueData as String] = value
            let addStatus = SecItemAdd(insert as CFDictionary, nil)
            guard addStatus == errSecSuccess else {
                throw CredentialStoreError.keychain(addStatus)
            }
            return
        }
        guard status == errSecSuccess else { throw CredentialStoreError.keychain(status) }
    }

    public func delete(_ reference: CredentialReference) throws {
        let status = SecItemDelete(baseQuery(reference) as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else {
            throw CredentialStoreError.keychain(status)
        }
    }

    private func baseQuery(_ reference: CredentialReference) -> [String: Any] {
        [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: reference.service,
            kSecAttrAccount as String: reference.account,
            kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
        ]
    }
}
