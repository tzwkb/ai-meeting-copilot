import Foundation

public enum ServiceLaunchMode: Sendable, Equatable {
    case bundled
    case source
    case sourceFixture
}

public enum ServiceLaunchSpecError: Error, Sendable, Equatable {
    case sourceModeUnavailable
    case nonAbsolutePath
    case serviceMissing
    case serviceNotExecutable
}

public struct ServiceLaunchSpec: Sendable, Equatable {
    public let mode: ServiceLaunchMode
    public let executable: URL
    public let arguments: [String]
    public let resourceRoot: URL
    public let environmentAllowlist: Set<String>

    public var expectedRuntimeValidationStatus: RuntimeValidationStatus {
        switch mode {
        case .bundled: .finalValidated
        case .source, .sourceFixture: .provisionalUnvalidated
        }
    }

    public static func bundled(bundle: Bundle = .main) throws -> ServiceLaunchSpec {
        guard let resources = bundle.resourceURL else {
            throw ServiceLaunchSpecError.serviceMissing
        }
        return try bundled(resourcesRoot: resources)
    }

    public static func bundled(resourcesRoot: URL) throws -> ServiceLaunchSpec {
        let root = resourcesRoot.standardizedFileURL
        let executable = root
            .appendingPathComponent("copilot-service", isDirectory: true)
            .appendingPathComponent("copilot-service", isDirectory: false)
        guard executable.path.hasPrefix("/") else { throw ServiceLaunchSpecError.nonAbsolutePath }
        var isDirectory: ObjCBool = false
        guard FileManager.default.fileExists(atPath: executable.path, isDirectory: &isDirectory),
              !isDirectory.boolValue else { throw ServiceLaunchSpecError.serviceMissing }
        guard FileManager.default.isExecutableFile(atPath: executable.path) else {
            throw ServiceLaunchSpecError.serviceNotExecutable
        }
        return ServiceLaunchSpec(
            mode: .bundled,
            executable: executable,
            arguments: ["--credential-stdin"],
            resourceRoot: executable.deletingLastPathComponent(),
            environmentAllowlist: Self.defaultEnvironmentAllowlist
        )
    }

    public static func source(repositoryRoot: URL) throws -> ServiceLaunchSpec {
#if DEBUG
        let root = repositoryRoot.standardizedFileURL
        guard root.path.hasPrefix("/") else { throw ServiceLaunchSpecError.nonAbsolutePath }
        let project = root.appendingPathComponent("python-service", isDirectory: true)
        let executable = try sourcePythonExecutable(project: project)
        let debugProfile = root
            .appendingPathComponent("config", isDirectory: true)
            .appendingPathComponent("debug-runtime-profile.json", isDirectory: false)
        let profileValues = try? debugProfile.resourceValues(forKeys: [
            .isRegularFileKey, .isSymbolicLinkKey,
        ])
        guard profileValues?.isRegularFile == true,
              profileValues?.isSymbolicLink != true else {
            throw ServiceLaunchSpecError.serviceMissing
        }
        return ServiceLaunchSpec(
            mode: .source,
            executable: executable,
            arguments: [
                "-I", "-B", "-m", "copilot_service", "--credential-stdin",
                "--debug-source-profile", debugProfile.path,
            ],
            resourceRoot: root,
            environmentAllowlist: Self.sourceEnvironmentAllowlist
        )
#else
        throw ServiceLaunchSpecError.sourceModeUnavailable
#endif
    }

    public static func sourceFixture(repositoryRoot: URL) throws -> ServiceLaunchSpec {
#if DEBUG
        let root = repositoryRoot.standardizedFileURL
        guard root.path.hasPrefix("/") else { throw ServiceLaunchSpecError.nonAbsolutePath }
        let project = root.appendingPathComponent("python-service", isDirectory: true)
        let executable = try sourcePythonExecutable(project: project)
        let fixture = project
            .appendingPathComponent("tests", isDirectory: true)
            .appendingPathComponent("e2e", isDirectory: true)
            .appendingPathComponent("native_driver_fixture.py", isDirectory: false)
        var isDirectory: ObjCBool = false
        guard FileManager.default.fileExists(atPath: fixture.path, isDirectory: &isDirectory),
              !isDirectory.boolValue else { throw ServiceLaunchSpecError.serviceMissing }
        return ServiceLaunchSpec(
            mode: .sourceFixture,
            executable: executable,
            arguments: [
                "-I", "-B", fixture.path, "--credential-stdin",
            ],
            resourceRoot: root,
            environmentAllowlist: Self.sourceEnvironmentAllowlist
        )
#else
        throw ServiceLaunchSpecError.sourceModeUnavailable
#endif
    }

    private static let defaultEnvironmentAllowlist: Set<String> = [
        "HOME", "LANG", "LC_ALL", "PATH", "TMPDIR",
    ]

    private static let sourceEnvironmentAllowlist: Set<String> = [
        "HOME", "LANG", "LC_ALL", "TMPDIR",
    ]

    private static func sourcePythonExecutable(project: URL) throws -> URL {
        let venv = project.appendingPathComponent(".venv", isDirectory: true)
        let values = try? venv.resourceValues(forKeys: [
            .isDirectoryKey, .isSymbolicLinkKey,
        ])
        guard values?.isDirectory == true, values?.isSymbolicLink != true else {
            throw ServiceLaunchSpecError.serviceMissing
        }
        let executable = venv
            .appendingPathComponent("bin", isDirectory: true)
            .appendingPathComponent("python", isDirectory: false)
        var isDirectory: ObjCBool = false
        guard FileManager.default.fileExists(
            atPath: executable.path,
            isDirectory: &isDirectory
        ), !isDirectory.boolValue else {
            throw ServiceLaunchSpecError.serviceMissing
        }
        guard FileManager.default.isExecutableFile(atPath: executable.path) else {
            throw ServiceLaunchSpecError.serviceNotExecutable
        }
        return executable
    }
}
