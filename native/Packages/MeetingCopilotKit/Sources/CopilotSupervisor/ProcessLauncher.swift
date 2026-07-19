import Darwin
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
    case processGroupSetupFailed
    case processCleanupFailed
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
    var processIdentifier: Int32 { get }
    var processGroupIdentifier: Int32 { get }
    func isProcessGroupAlive() -> Bool
    func readReadyLine(maxBytes: Int) async throws -> String
    func waitForExit() async -> Int32
    func terminate()
    func kill()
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
        var credentialEnvelope = try makeCredentialEnvelope(credential)
        defer { credentialEnvelope.resetBytes(in: 0..<credentialEnvelope.count) }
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

        var processGroupValidated = false
        do {
            try process.run()
            let processIdentifier = process.processIdentifier
            guard processIdentifier > 1,
                  Darwin.getpgid(processIdentifier) == processIdentifier else {
                throw ProcessLauncherError.processGroupSetupFailed
            }
            processGroupValidated = true
            try stdin.fileHandleForWriting.write(contentsOf: credentialEnvelope)
            try stdin.fileHandleForWriting.close()
        } catch {
            try? stdin.fileHandleForWriting.close()
            if process.processIdentifier > 1,
               !Self.cleanupSpawnFailure(
                   process,
                   processGroupValidated: processGroupValidated
               ) {
                throw ProcessLauncherError.processCleanupFailed
            }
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
            processGroupIdentifier: process.processIdentifier,
            sessionToken: token,
            stdout: stdout.fileHandleForReading,
            stderr: stderrHandle
        )
    }

    private func makeCredentialEnvelope(
        _ credential: ProviderCredential?
    ) throws -> Data {
        guard let credential else {
            return Data(repeating: 0, count: 4)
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
        var envelope = withUnsafeBytes(of: &length) { Data($0) }
        envelope.append(payload)
        return envelope
    }

    private static func cleanupSpawnFailure(
        _ process: Process,
        processGroupValidated: Bool
    ) -> Bool {
        let processIdentifier = process.processIdentifier
        if processGroupValidated {
            _ = signalProcessGroup(processIdentifier, signal: SIGTERM)
        } else if process.isRunning {
            process.terminate()
        }
        if waitForSpawnCleanup(
            process,
            processGroupIdentifier: processGroupValidated ? processIdentifier : nil,
            iterations: 25
        ) {
            return true
        }
        if processGroupValidated {
            _ = signalProcessGroup(processIdentifier, signal: SIGKILL)
        } else if process.isRunning {
            _ = Darwin.kill(processIdentifier, SIGKILL)
        }
        return waitForSpawnCleanup(
            process,
            processGroupIdentifier: processGroupValidated ? processIdentifier : nil,
            iterations: 100
        )
    }

    private static func waitForSpawnCleanup(
        _ process: Process,
        processGroupIdentifier: Int32?,
        iterations: Int
    ) -> Bool {
        for _ in 0..<iterations {
            let processAlive = process.isRunning
            let groupAlive = processGroupIdentifier.map(processGroupIsAlive) ?? false
            if !processAlive && !groupAlive {
                process.waitUntilExit()
                return true
            }
            usleep(10_000)
        }
        return !process.isRunning
            && !(processGroupIdentifier.map(processGroupIsAlive) ?? false)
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
    var processIdentifier: Int32 { process.processIdentifier }
    let processGroupIdentifier: Int32
    private let process: Process
    private let stdout: FileHandle
    private let stderr: FileHandle
    private let exitTask: Task<Int32, Never>

    init(
        process: Process,
        processGroupIdentifier: Int32,
        sessionToken: Data,
        stdout: FileHandle,
        stderr: FileHandle
    ) {
        self.process = process
        self.processGroupIdentifier = processGroupIdentifier
        self.sessionToken = sessionToken
        self.stdout = stdout
        self.stderr = stderr
        exitTask = Task.detached { [process] in
            process.waitUntilExit()
            return process.terminationStatus
        }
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
        await exitTask.value
    }

    func isProcessGroupAlive() -> Bool {
        processGroupIsAlive(processGroupIdentifier)
    }

    func terminate() {
        stdout.readabilityHandler = nil
        stderr.readabilityHandler = nil
        _ = signalProcessGroup(processGroupIdentifier, signal: SIGTERM)
    }

    func kill() {
        stdout.readabilityHandler = nil
        stderr.readabilityHandler = nil
        _ = signalProcessGroup(processGroupIdentifier, signal: SIGKILL)
    }
}

private func processGroupIsAlive(_ processGroupIdentifier: Int32) -> Bool {
    guard processGroupIdentifier > 1 else { return false }
    if Darwin.kill(-processGroupIdentifier, 0) == 0 { return true }
    return errno == EPERM
}

@discardableResult
private func signalProcessGroup(
    _ processGroupIdentifier: Int32,
    signal: Int32
) -> Bool {
    guard processGroupIdentifier > 1 else { return false }
    if Darwin.kill(-processGroupIdentifier, signal) == 0 { return true }
    return errno == ESRCH
}
