import Foundation
import XCTest
@testable import CopilotSupervisor

final class SupervisorIntegrationTests: XCTestCase {
    func testBundledModeRejectsProvisionalRuntimeReadyLine() async throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        let executable = root.appendingPathComponent(
            "copilot-service/copilot-service",
            isDirectory: false
        )
        try FileManager.default.createDirectory(
            at: executable.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        try Data().write(to: executable)
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o755],
            ofItemAtPath: executable.path
        )
        defer { try? FileManager.default.removeItem(at: root) }
        let line = Self.readyLine(status: "provisional_unvalidated")
        let launcher = RecordingProcessLauncher(lines: [line, line, line])
        let supervisor = CopilotServiceSupervisor(
            launchSpec: try ServiceLaunchSpec.bundled(resourcesRoot: root),
            launcher: launcher,
            sleep: { _ in }
        )

        do {
            _ = try await supervisor.start()
            XCTFail("bundled mode must reject a provisional runtime")
        } catch {
            XCTAssertEqual(
                error as? ServiceSupervisorError,
                .automaticRecoveryExhausted
            )
        }
        XCTAssertEqual(launcher.terminateCount, 3)
    }

#if DEBUG
    func testSourceModeRejectsFinalRuntimeReadyLine() async throws {
        let line = Self.readyLine(status: "final_validated")
        let launcher = RecordingProcessLauncher(lines: [line, line, line])
        let supervisor = CopilotServiceSupervisor(
            launchSpec: try ServiceLaunchSpec.source(
                repositoryRoot: URL(fileURLWithPath: "/tmp/repo")
            ),
            launcher: launcher,
            sleep: { _ in }
        )

        do {
            _ = try await supervisor.start()
            XCTFail("source mode must reject a final runtime identity")
        } catch {
            XCTAssertEqual(
                error as? ServiceSupervisorError,
                .automaticRecoveryExhausted
            )
        }
        XCTAssertEqual(launcher.terminateCount, 3)
    }
#endif

    func testTimeoutTerminatesOrphanAndThirdFailureNeedsUserAction() async throws {
        let launcher = RecordingProcessLauncher(lines: [nil, nil, nil])
        let supervisor = CopilotServiceSupervisor(
            launchSpec: ServiceLaunchSpec(
                mode: .bundled,
                executable: URL(fileURLWithPath: "/tmp/fake-service"),
                arguments: [],
                resourceRoot: URL(fileURLWithPath: "/tmp"),
                environmentAllowlist: []
            ),
            launcher: launcher,
            readyTimeout: .milliseconds(1),
            sleep: { _ in }
        )
        for _ in 0..<3 {
            _ = try? await supervisor.start()
        }
        let state = await supervisor.currentState
        XCTAssertEqual(launcher.terminateCount, 3)
        guard case .needsUserAction = state else {
            XCTFail("third startup failure must require user action")
            return
        }
    }

    private static func readyLine(status: String) -> String {
        #"{"type":"ready","port":43125,"protocol_version":1,"runtime_validation_status":"\#(status)"}"#
    }
}

private final class RecordingProcessLauncher: ProcessLaunching, @unchecked Sendable {
    private var lines: [String?]
    private(set) var terminateCount = 0
    init(lines: [String?]) { self.lines = lines }
    func launch(
        spec: ServiceLaunchSpec,
        credential: inout ProviderCredential?
    ) throws -> any LaunchedService {
        let line = lines.isEmpty ? nil : lines.removeFirst()
        return FakeLaunchedService(line: line) { [weak self] in self?.terminateCount += 1 }
    }
}

private final class FakeLaunchedService: LaunchedService, @unchecked Sendable {
    let sessionToken = Data(repeating: 7, count: 32)
    private let line: String?
    private let onTerminate: @Sendable () -> Void
    init(line: String?, onTerminate: @escaping @Sendable () -> Void) {
        self.line = line
        self.onTerminate = onTerminate
    }
    func readReadyLine(maxBytes: Int) async throws -> String {
        guard let line else {
            try await Task.sleep(for: .seconds(60))
            throw ProcessLauncherError.readyStreamClosed
        }
        return line
    }
    func waitForExit() async -> Int32 { 1 }
    func terminate() { onTerminate() }
}
