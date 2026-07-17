@testable import CopilotPlatform
import Foundation
import XCTest

@MainActor
final class ModelInstallControllerTests: XCTestCase {
    func testRequiresEveryDistinctLicenseBeforeLaunching() async throws {
        let fixture = try Fixture(licenses: [
            ("license-a", String(repeating: "a", count: 64), "https://example.com/a"),
            ("license-b", String(repeating: "b", count: 64), "https://example.com/b"),
        ])
        let runner = FakeInstallerRunner(lines: [readyLine(total: 2)])
        let controller = try fixture.controller(runner: runner)
        controller.setAccepted(true, licenseID: "license-a")

        await controller.install()

        XCTAssertEqual(controller.state, .failed(code: "model_license_acceptance_incomplete"))
        XCTAssertEqual(runner.calls.count, 0)
    }

    func testPassesOneArgumentPerAcceptedLicenseFromPathContainingSpaces() async throws {
        let fixture = try Fixture(licenses: [
            ("license-b", String(repeating: "b", count: 64), "https://example.com/b"),
            ("license-a", String(repeating: "a", count: 64), "https://example.com/a"),
        ])
        let runner = FakeInstallerRunner(lines: [readyLine(total: 2)])
        let controller = try fixture.controller(runner: runner)
        for license in controller.licenses {
            controller.setAccepted(true, licenseID: license.id)
        }

        await controller.install()

        XCTAssertEqual(controller.state, .ready)
        let call = try XCTUnwrap(runner.calls.first)
        XCTAssertTrue(call.executable.path.contains("path with spaces"))
        XCTAssertEqual(call.arguments.filter { $0 == "--accept-license" }.count, 2)
        XCTAssertEqual(
            values(after: "--accept-license", in: call.arguments),
            ["license-a", "license-b"]
        )
        XCTAssertFalse(call.arguments.contains("python"))
        XCTAssertFalse(call.arguments.contains("uv"))
    }

    func testDuplicateLicenseIdentityIsDisplayedOnce() throws {
        let identity = ("license-a", String(repeating: "a", count: 64), "https://example.com/a")
        let fixture = try Fixture(licenses: [identity, identity])
        let controller = try fixture.controller(runner: FakeInstallerRunner(lines: []))
        XCTAssertEqual(controller.licenses.count, 1)
    }

    func testConflictingLicenseTextHashOrURLIsRejected() throws {
        for conflicting in [
            ("license-a", String(repeating: "b", count: 64), "https://example.com/a"),
            ("license-a", String(repeating: "a", count: 64), "https://example.com/b"),
        ] {
            let fixture = try Fixture(licenses: [
                ("license-a", String(repeating: "a", count: 64), "https://example.com/a"),
                conflicting,
            ])
            XCTAssertThrowsError(
                try fixture.controller(runner: FakeInstallerRunner(lines: []))
            ) { error in
                XCTAssertEqual(
                    error as? ModelInstallControllerError,
                    .licenseIdentityConflict
                )
            }
        }
    }

    func testExitZeroWithoutVerifiedReadyProgressDoesNotBecomeReady() async throws {
        let fixture = try Fixture(licenses: [
            ("license-a", String(repeating: "a", count: 64), "https://example.com/a"),
        ])
        let runner = FakeInstallerRunner(
            lines: ["{\"type\":\"progress\",\"stage\":\"verified\",\"completed\":1,\"total\":1}"]
        )
        let controller = try fixture.controller(runner: runner)
        controller.setAccepted(true, licenseID: "license-a")

        await controller.install()

        XCTAssertEqual(controller.state, .failed(code: "model_install_failed"))
    }

    private func readyLine(total: Int) -> String {
        "{\"type\":\"progress\",\"stage\":\"ready\",\"completed\":\(total),\"total\":\(total)}"
    }

    private func values(after flag: String, in arguments: [String]) -> [String] {
        arguments.indices.compactMap { index in
            guard arguments[index] == flag, arguments.indices.contains(index + 1) else { return nil }
            return arguments[index + 1]
        }
    }
}

private final class FakeInstallerRunner: ModelInstallerRunning, @unchecked Sendable {
    struct Call {
        let executable: URL
        let arguments: [String]
    }

    let lines: [String]
    let status: Int32
    private(set) var calls: [Call] = []

    init(lines: [String], status: Int32 = 0) {
        self.lines = lines
        self.status = status
    }

    func run(
        executable: URL,
        arguments: [String],
        onProgressLine: @escaping @Sendable (String) async -> Void
    ) async throws -> Int32 {
        calls.append(Call(executable: executable, arguments: arguments))
        for line in lines {
            await onProgressLine(line)
        }
        return status
    }
}

private struct Fixture {
    let root: URL
    let resources: FakeResources

    init(licenses: [(String, String, String)]) throws {
        root = FileManager.default.temporaryDirectory
            .appendingPathComponent("model install path with spaces")
            .appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let executable = root.appendingPathComponent("copilot-service")
        FileManager.default.createFile(atPath: executable.path, contents: Data())
        let manifest = root.appendingPathComponent("model-assets.lock.json")
        let artifacts = licenses.enumerated().map { index, license in
            [
                "logical_artifact_id": "model-\(index)",
                "license": [
                    "id": license.0,
                    "text_sha256": license.1,
                    "url": license.2,
                ],
            ] as [String: Any]
        }
        let document: [String: Any] = [
            "schema_version": 1,
            "manifest_type": "model_data",
            "runtime_profile_sha256": String(repeating: "c", count: 64),
            "artifact_set_sha256": String(repeating: "d", count: 64),
            "artifacts": artifacts,
        ]
        try JSONSerialization.data(withJSONObject: document).write(to: manifest)
        resources = FakeResources(executable: executable, manifest: manifest)
    }

    @MainActor
    func controller(runner: FakeInstallerRunner) throws -> ModelInstallController {
        try ModelInstallController(
            resources: resources,
            runner: runner,
            applicationSupportURL: root.appendingPathComponent("Application Support")
        )
    }
}

private struct FakeResources: ModelInstallResourceResolving {
    let executable: URL
    let manifest: URL

    func serviceExecutableURL() throws -> URL { executable }
    func modelManifestURL() throws -> URL { manifest }
}
