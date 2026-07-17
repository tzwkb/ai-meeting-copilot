import Foundation
import Security

public struct ProviderCredential: Sendable, Equatable {
    public let providerID: String
    public var secret: Data

    public init(providerID: String, secret: Data) {
        self.providerID = providerID
        self.secret = secret
    }
}

public enum ProcessLauncherError: Error, Sendable, Equatable {
    case randomTokenFailed
    case invalidCredential
    case credentialEnvelopeTooLarge
    case launchFailed
    case readyLineTooLong
    case readyStreamClosed
}

public protocol ContentFreeDiagnosticSink: Sendable {
    func recordStderrByteCount(_ byteCount: Int)
}

public struct NoopDiagnosticSink: ContentFreeDiagnosticSink {
    public init() {}
    public func recordStderrByteCount(_ byteCount: Int) {}
}

public protocol LaunchedService: Sendable {
    var sessionToken: Data { get }
    func readReadyLine(maxBytes: Int) async throws -> String
    func waitForExit() async -> Int32
    func terminate()
}

public protocol ProcessLaunching: Sendable {
    func launch(
        spec: ServiceLaunchSpec,
        credential: inout ProviderCredential?
    ) throws -> any LaunchedService
}

public final class ProcessLauncher: ProcessLaunching, @unchecked Sendable {
    private let parentEnvironment: [String: String]
    private let diagnosticSink: any ContentFreeDiagnosticSink

    public init(
        parentEnvironment: [String: String] = ProcessInfo.processInfo.environment,
        diagnosticSink: any ContentFreeDiagnosticSink = NoopDiagnosticSink()
    ) {
        self.parentEnvironment = parentEnvironment
        self.diagnosticSink = diagnosticSink
    }

    public func launch(
        spec: ServiceLaunchSpec,
        credential: inout ProviderCredential?
    ) throws -> any LaunchedService {
        defer {
            if let byteCount = credential?.secret.count {
                credential?.secret.resetBytes(in: 0..<byteCount)
            }
            credential = nil
        }
        var token = Data(repeating: 0, count: 32)
        let randomStatus = token.withUnsafeMutableBytes { bytes in
            SecRandomCopyBytes(kSecRandomDefault, bytes.count, bytes.baseAddress!)
        }
        guard randomStatus == errSecSuccess else { throw ProcessLauncherError.randomTokenFailed }

        let process = Process()
        process.executableURL = spec.executable
        process.arguments = spec.arguments
        process.currentDirectoryURL = spec.resourceRoot
        var environment = parentEnvironment.filter { spec.environmentAllowlist.contains($0.key) }
        environment["AI_MEETING_COPILOT_SESSION_TOKEN"] = Self.base64URL(token)
        process.environment = environment

        let stdin = Pipe()
        let stdout = Pipe()
        let stderr = Pipe()
        process.standardInput = stdin
        process.standardOutput = stdout
        process.standardError = stderr

        do {
            try process.run()
            try writeCredentialEnvelope(&credential, to: stdin.fileHandleForWriting)
        } catch {
            if process.isRunning { process.terminate() }
            if let launcherError = error as? ProcessLauncherError {
                throw launcherError
            }
            throw ProcessLauncherError.launchFailed
        }
        let stderrHandle = stderr.fileHandleForReading
        stderrHandle.readabilityHandler = { [diagnosticSink] handle in
            let byteCount = handle.availableData.count
            if byteCount == 0 {
                handle.readabilityHandler = nil
                return
            }
            diagnosticSink.recordStderrByteCount(byteCount)
        }
        return ProcessHandle(
            process: process,
            sessionToken: token,
            stdout: stdout.fileHandleForReading,
            stderr: stderrHandle
        )
    }

    private func writeCredentialEnvelope(
        _ credential: inout ProviderCredential?,
        to handle: FileHandle
    ) throws {
        defer {
            if let byteCount = credential?.secret.count {
                credential?.secret.resetBytes(in: 0..<byteCount)
            }
            credential = nil
            try? handle.close()
        }
        guard let credential else {
            try handle.write(contentsOf: Data(repeating: 0, count: 4))
            return
        }
        guard !credential.providerID.isEmpty,
              let secret = String(data: credential.secret, encoding: .utf8),
              !secret.isEmpty else { throw ProcessLauncherError.invalidCredential }
        var payload = try JSONSerialization.data(withJSONObject: [
            "provider_id": credential.providerID,
            "api_key": secret,
        ], options: [.sortedKeys])
        defer { payload.resetBytes(in: 0..<payload.count) }
        guard payload.count <= 16 * 1_024 else {
            throw ProcessLauncherError.credentialEnvelopeTooLarge
        }
        var length = UInt32(payload.count).bigEndian
        try withUnsafeBytes(of: &length) { try handle.write(contentsOf: Data($0)) }
        try handle.write(contentsOf: payload)
    }

    private static func base64URL(_ bytes: Data) -> String {
        bytes.base64EncodedString()
            .replacingOccurrences(of: "+", with: "-")
            .replacingOccurrences(of: "/", with: "_")
            .replacingOccurrences(of: "=", with: "")
    }
}

private final class ProcessHandle: LaunchedService, @unchecked Sendable {
    let sessionToken: Data
    private let process: Process
    private let stdout: FileHandle
    private let stderr: FileHandle

    init(process: Process, sessionToken: Data, stdout: FileHandle, stderr: FileHandle) {
        self.process = process
        self.sessionToken = sessionToken
        self.stdout = stdout
        self.stderr = stderr
    }

    func readReadyLine(maxBytes: Int) async throws -> String {
        try await Task.detached { [stdout] in
            var bytes = Data()
            while bytes.count <= maxBytes {
                guard let next = try stdout.read(upToCount: 1), !next.isEmpty else {
                    throw ProcessLauncherError.readyStreamClosed
                }
                if next[0] == 0x0A {
                    guard let line = String(data: bytes, encoding: .utf8) else {
                        throw ProcessLauncherError.readyStreamClosed
                    }
                    return line
                }
                bytes.append(next)
            }
            throw ProcessLauncherError.readyLineTooLong
        }.value
    }

    func waitForExit() async -> Int32 {
        await Task.detached { [process] in
            process.waitUntilExit()
            return process.terminationStatus
        }.value
    }

    func terminate() {
        stdout.readabilityHandler = nil
        stderr.readabilityHandler = nil
        if process.isRunning { process.terminate() }
    }
}
