import Foundation
import Observation

public struct ModelLicense: Equatable, Hashable, Identifiable, Sendable {
    public let id: String
    public let textSHA256: String
    public let canonicalURL: URL

    public init(id: String, textSHA256: String, canonicalURL: URL) {
        self.id = id
        self.textSHA256 = textSHA256
        self.canonicalURL = canonicalURL
    }
}

public enum ModelInstallState: Equatable, Sendable {
    case awaitingAcceptance
    case installing(completed: Int, total: Int)
    case ready
    case failed(code: String)
}

public enum ModelInstallControllerError: Error, Equatable, Sendable {
    case resourceUnavailable
    case manifestInvalid
    case licenseIdentityConflict
}

public protocol ModelInstallResourceResolving: Sendable {
    func serviceExecutableURL() throws -> URL
    func modelManifestURL() throws -> URL
}

public struct BundleModelInstallResources: ModelInstallResourceResolving {
    private let resourceRoot: URL?

    public init(bundle: Bundle = .main) {
        resourceRoot = bundle.resourceURL
    }

    public func serviceExecutableURL() throws -> URL {
        guard let url = resourceRoot?
            .appendingPathComponent("copilot-service", isDirectory: true)
            .appendingPathComponent("copilot-service", isDirectory: false),
            FileManager.default.isExecutableFile(atPath: url.path)
        else {
            throw ModelInstallControllerError.resourceUnavailable
        }
        return url
    }

    public func modelManifestURL() throws -> URL {
        guard let url = resourceRoot?.appendingPathComponent("model-assets.lock.json"),
            url.isFileURL,
            FileManager.default.fileExists(atPath: url.path)
        else {
            throw ModelInstallControllerError.resourceUnavailable
        }
        return url
    }
}

public protocol ModelInstallerRunning: Sendable {
    func run(
        executable: URL,
        arguments: [String],
        onProgressLine: @escaping @Sendable (String) async -> Void
    ) async throws -> Int32
}

public final class ProcessModelInstallerRunner: ModelInstallerRunning, @unchecked Sendable {
    public init() {}

    public func run(
        executable: URL,
        arguments: [String],
        onProgressLine: @escaping @Sendable (String) async -> Void
    ) async throws -> Int32 {
        let process = Process()
        let output = Pipe()
        process.executableURL = executable
        process.arguments = arguments
        process.standardOutput = output
        process.standardError = FileHandle.nullDevice
        process.environment = [
            "HOME": NSHomeDirectory(),
            "LANG": "en_US.UTF-8",
            "TMPDIR": NSTemporaryDirectory(),
        ]
        try process.run()
        var line = Data()
        for try await byte in output.fileHandleForReading.bytes {
            if byte == 0x0A {
                if let value = String(data: line, encoding: .utf8) {
                    await onProgressLine(value)
                }
                line.removeAll(keepingCapacity: true)
            } else if line.count < 16 * 1024 {
                line.append(byte)
            }
        }
        if !line.isEmpty, let value = String(data: line, encoding: .utf8) {
            await onProgressLine(value)
        }
        process.waitUntilExit()
        return process.terminationStatus
    }
}

@MainActor
@Observable
public final class ModelInstallController {
    public let licenses: [ModelLicense]
    public private(set) var acceptedLicenseIDs: Set<String> = []
    public private(set) var state: ModelInstallState = .awaitingAcceptance

    private let serviceURL: URL
    private let manifestURL: URL
    private let modelRootURL: URL
    private let runner: any ModelInstallerRunning
    private var receivedReadyProgress = false

    public init(
        resources: any ModelInstallResourceResolving = BundleModelInstallResources(),
        runner: any ModelInstallerRunning = ProcessModelInstallerRunner(),
        applicationSupportURL: URL? = nil
    ) throws {
        serviceURL = try resources.serviceExecutableURL()
        manifestURL = try resources.modelManifestURL()
        self.runner = runner
        let support = applicationSupportURL ?? FileManager.default.urls(
            for: .applicationSupportDirectory,
            in: .userDomainMask
        ).first
        guard let support, support.isFileURL else {
            throw ModelInstallControllerError.resourceUnavailable
        }
        modelRootURL = support
            .appendingPathComponent("AI Meeting Copilot", isDirectory: true)
            .appendingPathComponent("models", isDirectory: true)
        licenses = try Self.readLicenses(manifestURL)
    }

    public func setAccepted(_ accepted: Bool, licenseID: String) {
        guard licenses.contains(where: { $0.id == licenseID }) else { return }
        if accepted {
            acceptedLicenseIDs.insert(licenseID)
        } else {
            acceptedLicenseIDs.remove(licenseID)
        }
        if case .failed = state {
            state = .awaitingAcceptance
        }
    }

    public func install() async {
        let required = Set(licenses.map(\.id))
        guard acceptedLicenseIDs == required else {
            state = .failed(code: "model_license_acceptance_incomplete")
            return
        }
        guard case .installing = state else {
            receivedReadyProgress = false
            state = .installing(completed: 0, total: licenses.count)
            var arguments = [
                "models",
                "install",
                "--manifest",
                manifestURL.path,
                "--destination",
                modelRootURL.path,
            ]
            for identifier in required.sorted() {
                arguments.append(contentsOf: ["--accept-license", identifier])
            }
            arguments.append("--json-progress")
            do {
                let status = try await runner.run(
                    executable: serviceURL,
                    arguments: arguments
                ) { [weak self] line in
                    await self?.consumeProgress(line)
                }
                guard status == 0, receivedReadyProgress else {
                    state = .failed(code: "model_install_failed")
                    return
                }
                state = .ready
            } catch {
                state = .failed(code: "model_install_failed")
            }
            return
        }
    }

    private func consumeProgress(_ line: String) {
        guard let data = line.data(using: .utf8),
            let progress = try? JSONDecoder().decode(ProgressLine.self, from: data),
            progress.type == "progress",
            progress.completed >= 0,
            progress.total >= progress.completed
        else { return }
        if progress.stage == "ready" {
            receivedReadyProgress = true
        }
        state = .installing(completed: progress.completed, total: progress.total)
    }

    private static func readLicenses(_ manifestURL: URL) throws -> [ModelLicense] {
        let document: ModelManifestDocument
        do {
            document = try JSONDecoder().decode(
                ModelManifestDocument.self,
                from: Data(contentsOf: manifestURL)
            )
        } catch {
            throw ModelInstallControllerError.manifestInvalid
        }
        guard document.schemaVersion == 1,
            document.manifestType == "model_data",
            document.runtimeProfileSHA256.isSHA256,
            document.artifactSetSHA256.isSHA256,
            !document.artifacts.isEmpty
        else {
            throw ModelInstallControllerError.manifestInvalid
        }
        var identities: [String: ModelLicense] = [:]
        for artifact in document.artifacts {
            let license = artifact.license
            guard !license.id.isEmpty,
                license.textSHA256.isSHA256,
                let url = URL(string: license.url),
                url.scheme == "https",
                url.host != nil
            else {
                throw ModelInstallControllerError.manifestInvalid
            }
            let value = ModelLicense(
                id: license.id,
                textSHA256: license.textSHA256,
                canonicalURL: url
            )
            if let existing = identities[license.id], existing != value {
                throw ModelInstallControllerError.licenseIdentityConflict
            }
            identities[license.id] = value
        }
        return identities.values.sorted { $0.id < $1.id }
    }
}

private struct ModelManifestDocument: Decodable {
    let schemaVersion: Int
    let manifestType: String
    let runtimeProfileSHA256: String
    let artifactSetSHA256: String
    let artifacts: [Artifact]

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version"
        case manifestType = "manifest_type"
        case runtimeProfileSHA256 = "runtime_profile_sha256"
        case artifactSetSHA256 = "artifact_set_sha256"
        case artifacts
    }

    struct Artifact: Decodable {
        let license: License
    }

    struct License: Decodable {
        let id: String
        let textSHA256: String
        let url: String

        enum CodingKeys: String, CodingKey {
            case id
            case textSHA256 = "text_sha256"
            case url
        }
    }
}

private struct ProgressLine: Decodable {
    let type: String
    let stage: String
    let completed: Int
    let total: Int
}

private extension String {
    var isSHA256: Bool {
        count == 64 && allSatisfy {
            ("0" ... "9").contains($0) || ("a" ... "f").contains($0)
        }
    }
}
