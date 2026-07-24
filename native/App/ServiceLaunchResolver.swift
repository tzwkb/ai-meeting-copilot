import CopilotSupervisor
import Foundation

enum MeetingServiceLaunchResolver {
#if DEBUG
    static let environmentKey = "AI_MEETING_COPILOT_REPOSITORY_ROOT"
    static let infoDictionaryKey = "AIMeetingCopilotDebugRepositoryRootV1"
#endif

    static func makeLaunchSpec(
        environment: [String: String] = ProcessInfo.processInfo.environment,
        infoDictionary: [String: Any] = Bundle.main.infoDictionary ?? [:],
        bundled: () throws -> ServiceLaunchSpec = { try .bundled() }
    ) throws -> ServiceLaunchSpec {
#if DEBUG
        if let root = nonEmpty(infoDictionary[infoDictionaryKey] as? String) {
            return try .source(repositoryRoot: sourceRoot(root))
        }
        if let root = nonEmpty(environment[environmentKey]) {
            return try .source(repositoryRoot: sourceRoot(root))
        }
#endif
        return try bundled()
    }

#if DEBUG
    private static func nonEmpty(_ value: String?) -> String? {
        guard let value, !value.isEmpty else { return nil }
        return value
    }

    private static func sourceRoot(_ path: String) throws -> URL {
        guard path.hasPrefix("/") else {
            throw ServiceLaunchSpecError.nonAbsolutePath
        }
        return URL(fileURLWithPath: path, isDirectory: true)
    }
#endif
}
