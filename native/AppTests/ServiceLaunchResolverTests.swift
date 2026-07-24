import CopilotSupervisor
import Foundation
import XCTest

final class ServiceLaunchResolverTests: XCTestCase {
    // Assumptions: a packaged Debug App's Info.plist marker is authoritative;
    // the environment is a source-development fallback only when that marker is
    // absent; invalid authoritative values throw; no source value invokes the
    // bundled closure.
    func testInfoDictionaryRootIsUsedWithoutEnvironment() throws {
        let root = try makeRepositoryFixture()
        defer { try? FileManager.default.removeItem(at: root) }

        let spec = try MeetingServiceLaunchResolver.makeLaunchSpec(
            environment: [:],
            infoDictionary: [
                MeetingServiceLaunchResolver.infoDictionaryKey: root.path,
            ],
            bundled: { throw ProbeError.bundledCalled }
        )

        XCTAssertEqual(spec.mode, .source)
        XCTAssertEqual(spec.resourceRoot, root.standardizedFileURL)
    }

    func testInfoDictionaryRootOverridesEnvironmentRoot() throws {
        let environmentRoot = try makeRepositoryFixture()
        let plistRoot = try makeRepositoryFixture()
        defer {
            try? FileManager.default.removeItem(at: environmentRoot)
            try? FileManager.default.removeItem(at: plistRoot)
        }

        let spec = try MeetingServiceLaunchResolver.makeLaunchSpec(
            environment: ["AI_MEETING_COPILOT_REPOSITORY_ROOT": environmentRoot.path],
            infoDictionary: [MeetingServiceLaunchResolver.infoDictionaryKey: plistRoot.path],
            bundled: { throw ProbeError.bundledCalled }
        )

        XCTAssertEqual(spec.resourceRoot, plistRoot.standardizedFileURL)
    }

    func testRelativeEnvironmentRootIsIgnoredWhenInfoDictionaryExists() throws {
        let plistRoot = try makeRepositoryFixture()
        defer { try? FileManager.default.removeItem(at: plistRoot) }

        let spec = try MeetingServiceLaunchResolver.makeLaunchSpec(
            environment: ["AI_MEETING_COPILOT_REPOSITORY_ROOT": "relative-repository"],
            infoDictionary: [MeetingServiceLaunchResolver.infoDictionaryKey: plistRoot.path],
            bundled: { throw ProbeError.bundledCalled }
        )

        XCTAssertEqual(spec.resourceRoot, plistRoot.standardizedFileURL)
    }

    func testRelativeInfoDictionaryRootIsRejectedWithoutBundledFallback() {
        var bundledCalled = false

        XCTAssertThrowsError(try MeetingServiceLaunchResolver.makeLaunchSpec(
            environment: [:],
            infoDictionary: [MeetingServiceLaunchResolver.infoDictionaryKey: "relative-repository"],
            bundled: { bundledCalled = true; throw ProbeError.bundledCalled }
        )) {
            XCTAssertEqual($0 as? ServiceLaunchSpecError, .nonAbsolutePath)
        }

        XCTAssertFalse(bundledCalled)
    }

    func testEmptyEnvironmentRootUsesInfoDictionaryRoot() throws {
        let root = try makeRepositoryFixture()
        defer { try? FileManager.default.removeItem(at: root) }

        let spec = try MeetingServiceLaunchResolver.makeLaunchSpec(
            environment: ["AI_MEETING_COPILOT_REPOSITORY_ROOT": ""],
            infoDictionary: [MeetingServiceLaunchResolver.infoDictionaryKey: root.path],
            bundled: { throw ProbeError.bundledCalled }
        )

        XCTAssertEqual(spec.resourceRoot, root.standardizedFileURL)
    }

    func testMissingEnvironmentRootDoesNotBlockInfoDictionary() throws {
        let plistRoot = try makeRepositoryFixture()
        defer { try? FileManager.default.removeItem(at: plistRoot) }

        let spec = try MeetingServiceLaunchResolver.makeLaunchSpec(
            environment: ["AI_MEETING_COPILOT_REPOSITORY_ROOT": "/missing/repository"],
            infoDictionary: [MeetingServiceLaunchResolver.infoDictionaryKey: plistRoot.path],
            bundled: { throw ProbeError.bundledCalled }
        )

        XCTAssertEqual(spec.resourceRoot, plistRoot.standardizedFileURL)
    }

    func testRelativeEnvironmentRootIsRejectedWhenInfoDictionaryIsAbsent() {
        XCTAssertThrowsError(try MeetingServiceLaunchResolver.makeLaunchSpec(
            environment: ["AI_MEETING_COPILOT_REPOSITORY_ROOT": "relative-repository"],
            infoDictionary: [:],
            bundled: { throw ProbeError.bundledCalled }
        )) {
            XCTAssertEqual($0 as? ServiceLaunchSpecError, .nonAbsolutePath)
        }
    }

    func testMissingInputsUseBundledSpec() throws {
        let resources = try makeBundledServiceFixture()
        defer { try? FileManager.default.removeItem(at: resources) }

        let spec = try MeetingServiceLaunchResolver.makeLaunchSpec(
            environment: [:],
            infoDictionary: [:],
            bundled: { try .bundled(resourcesRoot: resources) }
        )

        XCTAssertEqual(spec.mode, .bundled)
    }

    func testStaleInfoDictionaryRootDoesNotInvokeBundledFallback() {
        var bundledCalled = false

        XCTAssertThrowsError(try MeetingServiceLaunchResolver.makeLaunchSpec(
            environment: [:],
            infoDictionary: [MeetingServiceLaunchResolver.infoDictionaryKey: "/missing/repository"],
            bundled: { bundledCalled = true; throw ProbeError.bundledCalled }
        ))

        XCTAssertFalse(bundledCalled)
    }

    private func makeRepositoryFixture() throws -> URL {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        let python = root.appendingPathComponent("python-service/.venv/bin/python")
        let profile = root.appendingPathComponent("config/debug-runtime-profile.json")
        try FileManager.default.createDirectory(
            at: python.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        try FileManager.default.createDirectory(
            at: profile.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        XCTAssertTrue(FileManager.default.createFile(atPath: python.path, contents: Data()))
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o755],
            ofItemAtPath: python.path
        )
        try Data("{}".utf8).write(to: profile)
        return root
    }

    private func makeBundledServiceFixture() throws -> URL {
        let resources = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        let executable = resources.appendingPathComponent("copilot-service/copilot-service")
        try FileManager.default.createDirectory(
            at: executable.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        XCTAssertTrue(FileManager.default.createFile(atPath: executable.path, contents: Data()))
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o755],
            ofItemAtPath: executable.path
        )
        return resources
    }
}

private enum ProbeError: Error {
    case bundledCalled
}
