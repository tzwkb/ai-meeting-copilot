import CryptoKit
import Foundation

enum AuthorizedFixtureLanguage: String, Codable, Hashable, Sendable {
    case zh
    case en
    case mixed

    var countKey: String {
        switch self {
        case .zh: "language_zh"
        case .en: "language_en"
        case .mixed: "language_mixed"
        }
    }
}

enum AuthorizedFixtureRightsBasis: String, Codable, Sendable {
    case publicLicense = "public_license"
    case employeeConsent = "employee_consent"
    case reconstructedFixture = "reconstructed_fixture"
}

struct AuthorizedRealEndpointTurn: Sendable {
    let turnID: String
    let language: AuthorizedFixtureLanguage
    let noEvidence: Bool
    let remoteAudio: AuthorizedFixtureAudio
    let microphoneContext: AuthorizedFixtureAudio?
}

struct AuthorizedFixtureAudio: Sendable {
    private let fileURL: URL
    private let expectedSHA256: String

    init(fileURL: URL, expectedSHA256: String) {
        self.fileURL = fileURL
        self.expectedSHA256 = expectedSHA256
    }

    func loadPCM() throws -> Data {
        let bytes = try AuthorizedRealEndpointFixture.readRegularFile(
            fileURL,
            maximumBytes: 2 * 1_024 * 1_024
        )
        guard AuthorizedRealEndpointFixture.sha256(bytes) == expectedSHA256 else {
            throw IntegrationDriverError.realEndpointFixtureInvalid
        }
        return try AuthorizedRealEndpointFixture.decodePCM16Mono16KWave(bytes)
    }
}

struct AuthorizedRealEndpointFixture: Sendable {
    private struct Manifest: Decodable {
        let schemaVersion: Int
        let fixtureKind: String
        let knowledge: Knowledge
        let warmupTurn: Turn
        let turns: [Turn]

        enum CodingKeys: String, CodingKey {
            case schemaVersion = "schema_version"
            case fixtureKind = "fixture_kind"
            case knowledge
            case warmupTurn = "warmup_turn"
            case turns
        }
    }

    private struct Knowledge: Decodable {
        let rootPath: String
        let documents: [Asset]

        enum CodingKeys: String, CodingKey {
            case rootPath = "root_path"
            case documents
        }
    }

    private struct Asset: Decodable {
        let path: String
        let sha256: String
    }

    private struct Turn: Decodable {
        let turnID: String
        let language: AuthorizedFixtureLanguage
        let noEvidence: Bool
        let remoteAudio: Asset
        let microphoneContext: Asset?
        let rightsBasis: AuthorizedFixtureRightsBasis
        let consentRecordID: String
        let consentRecordSHA256: String

        enum CodingKeys: String, CodingKey {
            case turnID = "turn_id"
            case language
            case noEvidence = "no_evidence"
            case remoteAudio = "remote_audio"
            case microphoneContext = "microphone_context"
            case rightsBasis = "rights_basis"
            case consentRecordID = "consent_record_id"
            case consentRecordSHA256 = "consent_record_sha256"
        }
    }

    private struct KnowledgeDocument: Sendable {
        let relativePath: String
        let sourceURL: URL
        let sha256: String
    }

    let warmupTurn: AuthorizedRealEndpointTurn
    let measuredTurns: [AuthorizedRealEndpointTurn]
    let manifestSHA256: String
    private let knowledgeDocuments: [KnowledgeDocument]

    static func load(
        _ manifestURL: URL?,
        expectedMeasuredTurnCount: Int
    ) throws -> AuthorizedRealEndpointFixture {
        guard expectedMeasuredTurnCount == 100, let manifestURL else {
            throw IntegrationDriverError.realEndpointFixtureInvalid
        }
        let manifestBytes = try readRegularFile(manifestURL, maximumBytes: 1_024 * 1_024)
        guard let object = try JSONSerialization.jsonObject(with: manifestBytes) as? [String: Any],
              validateManifestShape(object),
              let manifest = try? JSONDecoder().decode(Manifest.self, from: manifestBytes),
              manifest.schemaVersion == 1,
              manifest.fixtureKind == "authorized_real_endpoint_audio_v1",
              manifest.turns.count == expectedMeasuredTurnCount else {
            throw IntegrationDriverError.realEndpointFixtureInvalid
        }
        let root = manifestURL.deletingLastPathComponent().standardizedFileURL
        try requireDirectory(root)
        let knowledgeRoot = try safeChild(
            root: root,
            relativePath: manifest.knowledge.rootPath,
            kind: .directory
        )
        let documents = try validateKnowledge(
            manifest.knowledge.documents,
            root: knowledgeRoot
        )
        let rawTurns = [manifest.warmupTurn] + manifest.turns
        let turnIDs = rawTurns.map(\.turnID)
        guard Set(turnIDs).count == turnIDs.count,
              rawTurns.allSatisfy({
                  validOpaqueID($0.turnID)
                      && validOpaqueID($0.consentRecordID)
                      && validSHA256($0.consentRecordSHA256)
              }) else {
            throw IntegrationDriverError.realEndpointFixtureInvalid
        }
        var measuredDistribution: [AuthorizedFixtureLanguage: Int] = [:]
        var noEvidenceCount = 0
        for turn in manifest.turns {
            measuredDistribution[turn.language, default: 0] += 1
            if turn.noEvidence { noEvidenceCount += 1 }
        }
        guard measuredDistribution[.zh, default: 0] >= 30,
              measuredDistribution[.en, default: 0] >= 30,
              measuredDistribution[.mixed, default: 0] >= 30,
              noEvidenceCount == 10 else {
            throw IntegrationDriverError.realEndpointFixtureInvalid
        }
        let verifiedTurns = try rawTurns.map { turn in
            try validateConsent(turn, fixtureRoot: root)
            let remote = try validateAudio(turn.remoteAudio, fixtureRoot: root)
            let microphone = try turn.microphoneContext.map {
                try validateAudio($0, fixtureRoot: root)
            }
            return AuthorizedRealEndpointTurn(
                turnID: turn.turnID,
                language: turn.language,
                noEvidence: turn.noEvidence,
                remoteAudio: remote,
                microphoneContext: microphone
            )
        }
        return AuthorizedRealEndpointFixture(
            warmupTurn: verifiedTurns[0],
            measuredTurns: Array(verifiedTurns.dropFirst()),
            manifestSHA256: sha256(manifestBytes),
            knowledgeDocuments: documents
        )
    }

    func materializeKnowledge(at destination: URL) throws {
        try FileManager.default.createDirectory(
            at: destination,
            withIntermediateDirectories: true
        )
        for document in knowledgeDocuments {
            let bytes = try Self.readRegularFile(
                document.sourceURL,
                maximumBytes: 8 * 1_024 * 1_024
            )
            guard Self.sha256(bytes) == document.sha256,
                  String(data: bytes, encoding: .utf8) != nil else {
                throw IntegrationDriverError.realEndpointFixtureInvalid
            }
            let output = destination.appendingPathComponent(document.relativePath)
            try FileManager.default.createDirectory(
                at: output.deletingLastPathComponent(),
                withIntermediateDirectories: true
            )
            try bytes.write(to: output, options: .atomic)
        }
    }

    private static func validateAudio(
        _ asset: Asset,
        fixtureRoot: URL
    ) throws -> AuthorizedFixtureAudio {
        guard validSHA256(asset.sha256) else {
            throw IntegrationDriverError.realEndpointFixtureInvalid
        }
        let url = try safeChild(root: fixtureRoot, relativePath: asset.path, kind: .file)
        let audio = AuthorizedFixtureAudio(fileURL: url, expectedSHA256: asset.sha256)
        _ = try audio.loadPCM()
        return audio
    }

    private static func validateKnowledge(
        _ assets: [Asset],
        root: URL
    ) throws -> [KnowledgeDocument] {
        guard !assets.isEmpty else {
            throw IntegrationDriverError.realEndpointFixtureInvalid
        }
        var documents: [KnowledgeDocument] = []
        var declared = Set<String>()
        for asset in assets {
            guard asset.path.lowercased().hasSuffix(".md"),
                  validSHA256(asset.sha256),
                  declared.insert(asset.path).inserted else {
                throw IntegrationDriverError.realEndpointFixtureInvalid
            }
            let source = try safeChild(root: root, relativePath: asset.path, kind: .file)
            let bytes = try readRegularFile(source, maximumBytes: 8 * 1_024 * 1_024)
            guard sha256(bytes) == asset.sha256,
                  String(data: bytes, encoding: .utf8) != nil else {
                throw IntegrationDriverError.realEndpointFixtureInvalid
            }
            documents.append(KnowledgeDocument(
                relativePath: asset.path,
                sourceURL: source,
                sha256: asset.sha256
            ))
        }
        let actual = try markdownFiles(root: root)
        guard actual == declared else {
            throw IntegrationDriverError.realEndpointFixtureInvalid
        }
        return documents
    }

    private static func markdownFiles(root: URL) throws -> Set<String> {
        var enumerationFailed = false
        guard let enumerator = FileManager.default.enumerator(
            at: root,
            includingPropertiesForKeys: [
                .isDirectoryKey, .isRegularFileKey, .isSymbolicLinkKey,
            ],
            options: [],
            errorHandler: { _, _ in
                enumerationFailed = true
                return false
            }
        ) else {
            throw IntegrationDriverError.realEndpointFixtureInvalid
        }
        var result = Set<String>()
        for case let url as URL in enumerator {
            let values = try url.resourceValues(forKeys: [
                .isDirectoryKey, .isRegularFileKey, .isSymbolicLinkKey,
            ])
            guard values.isSymbolicLink != true else {
                throw IntegrationDriverError.realEndpointFixtureInvalid
            }
            if values.isDirectory == true { continue }
            if url.pathExtension.lowercased() != "md" { continue }
            guard values.isRegularFile == true else {
                throw IntegrationDriverError.realEndpointFixtureInvalid
            }
            let relative = String(url.path.dropFirst(root.path.count + 1))
            guard validRelativePath(relative), result.insert(relative).inserted else {
                throw IntegrationDriverError.realEndpointFixtureInvalid
            }
        }
        guard !enumerationFailed else {
            throw IntegrationDriverError.realEndpointFixtureInvalid
        }
        return result
    }

    private static func validateConsent(_ turn: Turn, fixtureRoot: URL) throws {
        let relative = "consent/\(turn.consentRecordID).json"
        let recordURL = try safeChild(root: fixtureRoot, relativePath: relative, kind: .file)
        let bytes = try readRegularFile(recordURL, maximumBytes: 256 * 1_024)
        guard sha256(bytes) == turn.consentRecordSHA256,
              let record = try JSONSerialization.jsonObject(with: bytes) as? [String: Any],
              validateConsentShape(record, basis: turn.rightsBasis),
              record["schema_version"] as? Int == 1,
              record["consent_record_id"] as? String == turn.consentRecordID,
              record["rights_basis"] as? String == turn.rightsBasis.rawValue,
              record["revoked"] as? Bool == false,
              let expires = record["expires_on"] as? String,
              dateIsCurrent(expires),
              let evidencePath = record["retained_evidence_path"] as? String,
              evidencePath.hasPrefix("rights-evidence/"),
              let evidenceHash = record["retained_evidence_sha256"] as? String,
              validSHA256(evidenceHash) else {
            throw IntegrationDriverError.realEndpointFixtureInvalid
        }
        let evidenceURL = try safeChild(
            root: fixtureRoot,
            relativePath: evidencePath,
            kind: .file
        )
        let evidence = try readRegularFile(evidenceURL, maximumBytes: 8 * 1_024 * 1_024)
        guard sha256(evidence) == evidenceHash,
              validateConsentBasisFields(record, basis: turn.rightsBasis) else {
            throw IntegrationDriverError.realEndpointFixtureInvalid
        }
    }

    private static func validateConsentBasisFields(
        _ record: [String: Any],
        basis: AuthorizedFixtureRightsBasis
    ) -> Bool {
        switch basis {
        case .publicLicense:
            guard let urlText = record["license_url"] as? String,
                  let url = URL(string: urlText),
                  url.scheme?.lowercased() == "https",
                  url.host != nil,
                  url.user == nil,
                  url.password == nil,
                  validOpaqueID(record["license_id"] as? String ?? ""),
                  validOpaqueID(record["source_revision"] as? String ?? ""),
                  let material = record["licensed_material"] as? [String] else {
                return false
            }
            return material.count == 3
                && Set(material).count == material.count
                && Set(material) == Set(["audio", "transcript", "benchmark_use"])
        case .employeeConsent:
            guard validOpaqueID(record["employee_record_id"] as? String ?? ""),
                  let consented = record["consented_on"] as? String,
                  dateIsNotFuture(consented),
                  let scope = record["consent_scope"] as? [String] else {
                return false
            }
            return scope.count == 4
                && Set(scope).count == scope.count
                && Set(scope) == Set([
                    "benchmark_recording", "transcription", "local_processing", "retention",
                ])
        case .reconstructedFixture:
            guard validSHA256(record["reconstruction_script_sha256"] as? String ?? ""),
                  let performerIDs = record["performer_consent_record_ids"] as? [String],
                  !performerIDs.isEmpty,
                  performerIDs.allSatisfy(validOpaqueID),
                  Set(performerIDs).count == performerIDs.count,
                  let performed = record["performed_on"] as? String else {
                return false
            }
            return dateIsNotFuture(performed)
        }
    }

    private static func validateManifestShape(_ object: [String: Any]) -> Bool {
        guard Set(object.keys) == Set([
            "schema_version", "fixture_kind", "knowledge", "warmup_turn", "turns",
        ]),
        let knowledge = object["knowledge"] as? [String: Any],
        Set(knowledge.keys) == Set(["root_path", "documents"]),
        let documents = knowledge["documents"] as? [[String: Any]],
        documents.allSatisfy({ Set($0.keys) == Set(["path", "sha256"]) }),
        let warmup = object["warmup_turn"] as? [String: Any],
        validTurnShape(warmup),
        let turns = object["turns"] as? [[String: Any]],
        turns.allSatisfy(validTurnShape) else {
            return false
        }
        return true
    }

    private static func validTurnShape(_ turn: [String: Any]) -> Bool {
        let required = Set([
            "turn_id", "language", "no_evidence", "remote_audio", "rights_basis",
            "consent_record_id", "consent_record_sha256",
        ])
        let keys = Set(turn.keys)
        guard keys == required || keys == required.union(["microphone_context"]),
              let remote = turn["remote_audio"] as? [String: Any],
              Set(remote.keys) == Set(["path", "sha256"]) else {
            return false
        }
        if let microphone = turn["microphone_context"] {
            guard let value = microphone as? [String: Any],
                  Set(value.keys) == Set(["path", "sha256"]) else {
                return false
            }
        }
        return true
    }

    private static func validateConsentShape(
        _ record: [String: Any],
        basis: AuthorizedFixtureRightsBasis
    ) -> Bool {
        let common = Set([
            "schema_version", "consent_record_id", "rights_basis",
            "retained_evidence_path", "retained_evidence_sha256", "expires_on", "revoked",
        ])
        let basisKeys: Set<String>
        switch basis {
        case .publicLicense:
            basisKeys = ["license_id", "license_url", "source_revision", "licensed_material"]
        case .employeeConsent:
            basisKeys = ["employee_record_id", "consented_on", "consent_scope"]
        case .reconstructedFixture:
            basisKeys = [
                "reconstruction_script_sha256", "performer_consent_record_ids",
                "performed_on",
            ]
        }
        return Set(record.keys) == common.union(basisKeys)
    }

    fileprivate static func decodePCM16Mono16KWave(_ bytes: Data) throws -> Data {
        guard bytes.count >= 44,
              String(data: bytes[0..<4], encoding: .ascii) == "RIFF",
              String(data: bytes[8..<12], encoding: .ascii) == "WAVE",
              let declaredSize = uint32LE(bytes, 4),
              Int(declaredSize) + 8 == bytes.count else {
            throw IntegrationDriverError.realEndpointFixtureInvalid
        }
        var offset = 12
        var formatFound = false
        var pcm: Data?
        while offset < bytes.count {
            guard offset + 8 <= bytes.count,
                  let chunkSizeValue = uint32LE(bytes, offset + 4) else {
                throw IntegrationDriverError.realEndpointFixtureInvalid
            }
            let chunkSize = Int(chunkSizeValue)
            let payloadStart = offset + 8
            let payloadEnd = payloadStart + chunkSize
            guard payloadEnd >= payloadStart, payloadEnd <= bytes.count else {
                throw IntegrationDriverError.realEndpointFixtureInvalid
            }
            let identifier = String(data: bytes[offset..<(offset + 4)], encoding: .ascii)
            if identifier == "fmt " {
                guard !formatFound,
                      chunkSize >= 16,
                      uint16LE(bytes, payloadStart) == 1,
                      uint16LE(bytes, payloadStart + 2) == 1,
                      uint32LE(bytes, payloadStart + 4) == 16_000,
                      uint32LE(bytes, payloadStart + 8) == 32_000,
                      uint16LE(bytes, payloadStart + 12) == 2,
                      uint16LE(bytes, payloadStart + 14) == 16 else {
                    throw IntegrationDriverError.realEndpointFixtureInvalid
                }
                formatFound = true
            } else if identifier == "data" {
                guard pcm == nil else {
                    throw IntegrationDriverError.realEndpointFixtureInvalid
                }
                pcm = Data(bytes[payloadStart..<payloadEnd])
            }
            offset = payloadEnd + (chunkSize.isMultiple(of: 2) ? 0 : 1)
        }
        guard offset == bytes.count,
              formatFound,
              let pcm,
              !pcm.isEmpty,
              pcm.count <= 960_000,
              pcm.count.isMultiple(of: 640) else {
            throw IntegrationDriverError.realEndpointFixtureInvalid
        }
        return pcm
    }

    fileprivate static func readRegularFile(
        _ url: URL,
        maximumBytes: Int
    ) throws -> Data {
        let values = try url.resourceValues(forKeys: [
            .fileSizeKey, .isRegularFileKey, .isSymbolicLinkKey,
        ])
        guard values.isRegularFile == true,
              values.isSymbolicLink != true,
              let size = values.fileSize,
              size > 0,
              size <= maximumBytes else {
            throw IntegrationDriverError.realEndpointFixtureInvalid
        }
        return try Data(contentsOf: url, options: [.mappedIfSafe])
    }

    fileprivate static func sha256(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    private enum RequiredKind {
        case file
        case directory
    }

    private static func safeChild(
        root: URL,
        relativePath: String,
        kind: RequiredKind
    ) throws -> URL {
        guard validRelativePath(relativePath) else {
            throw IntegrationDriverError.realEndpointFixtureInvalid
        }
        var current = root
        for component in relativePath.split(separator: "/", omittingEmptySubsequences: false) {
            current.appendPathComponent(String(component))
            let values = try current.resourceValues(forKeys: [
                .isDirectoryKey, .isRegularFileKey, .isSymbolicLinkKey,
            ])
            guard values.isSymbolicLink != true else {
                throw IntegrationDriverError.realEndpointFixtureInvalid
            }
        }
        let canonicalRoot = root.resolvingSymlinksInPath().standardizedFileURL
        let canonical = current.resolvingSymlinksInPath().standardizedFileURL
        guard canonical.path.hasPrefix(canonicalRoot.path + "/") else {
            throw IntegrationDriverError.realEndpointFixtureInvalid
        }
        let values = try canonical.resourceValues(forKeys: [
            .isDirectoryKey, .isRegularFileKey,
        ])
        switch kind {
        case .file:
            guard values.isRegularFile == true else {
                throw IntegrationDriverError.realEndpointFixtureInvalid
            }
        case .directory:
            guard values.isDirectory == true else {
                throw IntegrationDriverError.realEndpointFixtureInvalid
            }
        }
        return canonical
    }

    private static func requireDirectory(_ url: URL) throws {
        let values = try url.resourceValues(forKeys: [.isDirectoryKey, .isSymbolicLinkKey])
        guard values.isDirectory == true, values.isSymbolicLink != true else {
            throw IntegrationDriverError.realEndpointFixtureInvalid
        }
    }

    private static func validRelativePath(_ value: String) -> Bool {
        guard !value.isEmpty,
              value.utf8.count <= 512,
              value == value.precomposedStringWithCanonicalMapping,
              !value.hasPrefix("/"),
              !value.contains("\\"),
              !value.unicodeScalars.contains(where: {
                  CharacterSet.controlCharacters.contains($0)
              }) else {
            return false
        }
        let components = value.split(separator: "/", omittingEmptySubsequences: false)
        return components.allSatisfy { !$0.isEmpty && $0 != "." && $0 != ".." }
    }

    private static func validOpaqueID(_ value: String) -> Bool {
        let bytes = Array(value.utf8)
        guard !bytes.isEmpty, bytes.count <= 128,
              isASCIIAlphanumeric(bytes[0]) else {
            return false
        }
        return bytes.allSatisfy {
            isASCIIAlphanumeric($0) || $0 == 0x2E || $0 == 0x5F || $0 == 0x2D
        }
    }

    private static func validSHA256(_ value: String) -> Bool {
        let bytes = Array(value.utf8)
        return bytes.count == 64 && bytes.allSatisfy {
            (0x30...0x39).contains($0) || (0x61...0x66).contains($0)
        }
    }

    private static func isASCIIAlphanumeric(_ value: UInt8) -> Bool {
        (0x30...0x39).contains(value)
            || (0x41...0x5A).contains(value)
            || (0x61...0x7A).contains(value)
    }

    private static func dateIsCurrent(_ value: String) -> Bool {
        guard let date = parseDate(value) else { return false }
        return date >= utcCalendar.startOfDay(for: Date())
    }

    private static func dateIsNotFuture(_ value: String) -> Bool {
        guard let date = parseDate(value) else { return false }
        return date <= utcCalendar.startOfDay(for: Date())
    }

    private static func parseDate(_ value: String) -> Date? {
        let components = value.split(separator: "-", omittingEmptySubsequences: false)
        guard components.count == 3,
              components[0].count == 4,
              components[1].count == 2,
              components[2].count == 2,
              let year = Int(components[0]),
              let month = Int(components[1]),
              let day = Int(components[2]) else {
            return nil
        }
        var dateComponents = DateComponents()
        dateComponents.calendar = Calendar(identifier: .gregorian)
        dateComponents.timeZone = TimeZone(secondsFromGMT: 0)
        dateComponents.year = year
        dateComponents.month = month
        dateComponents.day = day
        guard let date = dateComponents.date else { return nil }
        let roundTrip = dateComponents.calendar?.dateComponents(
            [.year, .month, .day],
            from: date
        )
        return roundTrip?.year == year && roundTrip?.month == month && roundTrip?.day == day
            ? date : nil
    }

    private static var utcCalendar: Calendar {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(secondsFromGMT: 0)!
        return calendar
    }

    private static func uint16LE(_ data: Data, _ offset: Int) -> UInt16? {
        guard offset >= 0, offset + 2 <= data.count else { return nil }
        return UInt16(data[offset]) | (UInt16(data[offset + 1]) << 8)
    }

    private static func uint32LE(_ data: Data, _ offset: Int) -> UInt32? {
        guard offset >= 0, offset + 4 <= data.count else { return nil }
        return UInt32(data[offset])
            | (UInt32(data[offset + 1]) << 8)
            | (UInt32(data[offset + 2]) << 16)
            | (UInt32(data[offset + 3]) << 24)
    }
}
