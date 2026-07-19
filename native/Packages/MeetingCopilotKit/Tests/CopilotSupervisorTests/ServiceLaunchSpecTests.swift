import Foundation
import XCTest
@testable import CopilotSupervisor

final class ServiceLaunchSpecTests: XCTestCase {
#if DEBUG
    func testSourceModeUsesAbsoluteArgumentsWithoutShellInterpolation() throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("repository with spaces-\(UUID().uuidString)", isDirectory: true)
        let python = root.appendingPathComponent("python-service/.venv/bin/python")
        try FileManager.default.createDirectory(
            at: python.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        XCTAssertTrue(FileManager.default.createFile(atPath: python.path, contents: Data()))
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o755],
            ofItemAtPath: python.path
        )
        let profile = root.appendingPathComponent("config/debug-runtime-profile.json")
        try FileManager.default.createDirectory(
            at: profile.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        try Data("{}".utf8).write(to: profile)
        defer { try? FileManager.default.removeItem(at: root) }

        let spec = try ServiceLaunchSpec.source(repositoryRoot: root)
        XCTAssertEqual(spec.executable.path, python.path)
        XCTAssertEqual(spec.arguments, [
            "-I", "-B", "-m", "copilot_service", "--credential-stdin",
            "--debug-source-profile",
            root.appendingPathComponent("config/debug-runtime-profile.json").path,
        ])
        XCTAssertFalse(spec.arguments.contains { $0.contains("sh -c") })
        XCTAssertFalse(spec.environmentAllowlist.contains("PATH"))
        XCTAssertTrue(spec.resourceRoot.path.hasPrefix(root.path))
        XCTAssertEqual(spec.expectedRuntimeValidationStatus, .provisionalUnvalidated)
    }

    func testSourceModeRejectsMissingDebugRuntimeProfile() throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        let python = root.appendingPathComponent("python-service/.venv/bin/python")
        try FileManager.default.createDirectory(
            at: python.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        XCTAssertTrue(FileManager.default.createFile(atPath: python.path, contents: Data()))
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o755],
            ofItemAtPath: python.path
        )
        defer { try? FileManager.default.removeItem(at: root) }

        XCTAssertThrowsError(try ServiceLaunchSpec.source(repositoryRoot: root)) {
            XCTAssertEqual($0 as? ServiceLaunchSpecError, .serviceMissing)
        }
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
        let python = root.appendingPathComponent("python-service/.venv/bin/python")
        try FileManager.default.createDirectory(
            at: fixture.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        try FileManager.default.createDirectory(
            at: python.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        try Data().write(to: fixture)
        XCTAssertTrue(FileManager.default.createFile(atPath: python.path, contents: Data()))
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o755],
            ofItemAtPath: python.path
        )
        defer { try? FileManager.default.removeItem(at: root) }

        let spec = try ServiceLaunchSpec.sourceFixture(repositoryRoot: root)

        XCTAssertEqual(spec.mode, .sourceFixture)
        XCTAssertEqual(spec.executable.path, python.path)
        XCTAssertEqual(spec.arguments, [
            "-I", "-B", fixture.path, "--credential-stdin",
        ])
        XCTAssertFalse(spec.arguments.contains { $0.contains("sh -c") })
        XCTAssertFalse(spec.environmentAllowlist.contains("PATH"))
        XCTAssertEqual(spec.expectedRuntimeValidationStatus, .provisionalUnvalidated)
    }
#endif
}
