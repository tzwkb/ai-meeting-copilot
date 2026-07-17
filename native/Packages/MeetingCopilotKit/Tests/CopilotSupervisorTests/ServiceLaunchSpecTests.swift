import Foundation
import XCTest
@testable import CopilotSupervisor

final class ServiceLaunchSpecTests: XCTestCase {
#if DEBUG
    func testSourceModeUsesAbsoluteArgumentsWithoutShellInterpolation() throws {
        let root = URL(fileURLWithPath: "/tmp/repository with spaces", isDirectory: true)
        let spec = try ServiceLaunchSpec.source(repositoryRoot: root)
        XCTAssertEqual(spec.executable.path, "/usr/bin/env")
        XCTAssertEqual(spec.arguments, [
            "uv", "run", "--locked",
            "--project", "/tmp/repository with spaces/python-service",
            "--group", "asr-candidates",
            "python", "-m", "copilot_service", "--credential-stdin",
            "--debug-source-profile",
            "/tmp/repository with spaces/config/debug-runtime-profile.json",
        ])
        XCTAssertFalse(spec.arguments.contains { $0.contains("sh -c") })
        XCTAssertTrue(spec.resourceRoot.path.hasPrefix("/tmp/repository with spaces"))
        XCTAssertEqual(spec.expectedRuntimeValidationStatus, .provisionalUnvalidated)
    }
#else
    func testSourceModesAreUnavailableInRelease() {
        let root = URL(fileURLWithPath: "/tmp/repository", isDirectory: true)
        XCTAssertThrowsError(try ServiceLaunchSpec.source(repositoryRoot: root)) {
            XCTAssertEqual($0 as? ServiceLaunchSpecError, .sourceModeUnavailable)
        }
        XCTAssertThrowsError(try ServiceLaunchSpec.sourceFixture(repositoryRoot: root)) {
            XCTAssertEqual($0 as? ServiceLaunchSpecError, .sourceModeUnavailable)
        }
    }
#endif

    func testBundledModeRejectsMissingOrNonExecutableService() {
        XCTAssertThrowsError(try ServiceLaunchSpec.bundled(
            resourcesRoot: URL(fileURLWithPath: "/missing bundle resources")
        ))
    }

#if DEBUG
    func testFixtureModeUsesOnlyTheDebugTestEntrypoint() throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        let fixture = root
            .appendingPathComponent("python-service/tests/e2e", isDirectory: true)
            .appendingPathComponent("native_driver_fixture.py", isDirectory: false)
        try FileManager.default.createDirectory(
            at: fixture.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        try Data().write(to: fixture)
        defer { try? FileManager.default.removeItem(at: root) }

        let spec = try ServiceLaunchSpec.sourceFixture(repositoryRoot: root)

        XCTAssertEqual(spec.mode, .sourceFixture)
        XCTAssertEqual(spec.executable.path, "/usr/bin/env")
        XCTAssertEqual(spec.arguments, [
            "uv", "run", "--locked",
            "--project", root.appendingPathComponent("python-service").path,
            "python", fixture.path, "--credential-stdin",
        ])
        XCTAssertFalse(spec.arguments.contains { $0.contains("sh -c") })
        XCTAssertEqual(spec.expectedRuntimeValidationStatus, .provisionalUnvalidated)
    }
#endif
}
