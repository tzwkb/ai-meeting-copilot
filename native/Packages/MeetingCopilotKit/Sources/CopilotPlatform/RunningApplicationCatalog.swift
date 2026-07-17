import AppKit
import CopilotFeature
import Foundation

public struct RunningApplicationRecord: Sendable, Equatable {
    public let pid: Int32
    public let bundleIdentifier: String
    public let displayName: String
    public let isRegular: Bool
    public let isTerminated: Bool

    public init(pid: Int32, bundleIdentifier: String, displayName: String, isRegular: Bool, isTerminated: Bool) {
        self.pid = pid
        self.bundleIdentifier = bundleIdentifier
        self.displayName = displayName
        self.isRegular = isRegular
        self.isTerminated = isTerminated
    }
}

@MainActor
public protocol RunningApplicationCataloging: AnyObject {
    func candidates() -> [SelectedApplication]
}

@MainActor
public protocol RunningApplicationLookingUp: AnyObject {
    func bundleIdentifier(forPID pid: Int32) -> String?
}

@MainActor
public final class RunningApplicationCatalog: RunningApplicationCataloging {
    private let workspace: NSWorkspace
    private let selfPID: Int32
    private let selfBundleIdentifier: String?

    public init(
        workspace: NSWorkspace = .shared,
        selfPID: Int32 = ProcessInfo.processInfo.processIdentifier,
        selfBundleIdentifier: String? = Bundle.main.bundleIdentifier
    ) {
        self.workspace = workspace
        self.selfPID = selfPID
        self.selfBundleIdentifier = selfBundleIdentifier
    }

    public func candidates() -> [SelectedApplication] {
        Self.candidates(
            from: workspace.runningApplications.map {
                RunningApplicationRecord(
                    pid: $0.processIdentifier,
                    bundleIdentifier: $0.bundleIdentifier ?? "",
                    displayName: $0.localizedName ?? "",
                    isRegular: $0.activationPolicy == .regular,
                    isTerminated: $0.isTerminated
                )
            },
            selfPID: selfPID,
            selfBundleIdentifier: selfBundleIdentifier
        )
    }

    public static func candidates(
        from applications: [RunningApplicationRecord],
        selfPID: Int32,
        selfBundleIdentifier: String?
    ) -> [SelectedApplication] {
        applications.compactMap { application in
            let bundleIdentifier = application.bundleIdentifier.trimmingCharacters(in: .whitespacesAndNewlines)
            let displayName = application.displayName.trimmingCharacters(in: .whitespacesAndNewlines)
            guard application.isRegular,
                  !application.isTerminated,
                  application.pid > 0,
                  !bundleIdentifier.isEmpty,
                  !displayName.isEmpty,
                  application.pid != selfPID,
                  bundleIdentifier != selfBundleIdentifier else {
                return nil
            }
            return SelectedApplication(pid: application.pid, bundleIdentifier: bundleIdentifier, displayName: displayName)
        }
        .sorted { lhs, rhs in
            let nameOrder = lhs.displayName.localizedCaseInsensitiveCompare(rhs.displayName)
            if nameOrder != .orderedSame { return nameOrder == .orderedAscending }
            if lhs.bundleIdentifier != rhs.bundleIdentifier { return lhs.bundleIdentifier < rhs.bundleIdentifier }
            return lhs.pid < rhs.pid
        }
    }
}

@MainActor
public final class RunningApplicationLookup: RunningApplicationLookingUp {
    private let workspace: NSWorkspace

    public init(workspace: NSWorkspace = .shared) {
        self.workspace = workspace
    }

    public func bundleIdentifier(forPID pid: Int32) -> String? {
        workspace.runningApplications.first {
            $0.processIdentifier == pid && !$0.isTerminated
        }?.bundleIdentifier
    }
}

public enum SelectedApplicationValidationError: Error, Equatable, Sendable {
    case processNotFound
    case bundleIdentifierMismatch(expected: String, actual: String)
}

@MainActor
public struct SelectedApplicationValidator {
    private let lookup: any RunningApplicationLookingUp

    public init(lookup: any RunningApplicationLookingUp) {
        self.lookup = lookup
    }

    public func validate(_ application: SelectedApplication) throws {
        guard let bundleIdentifier = lookup.bundleIdentifier(forPID: application.pid) else {
            throw SelectedApplicationValidationError.processNotFound
        }
        guard bundleIdentifier == application.bundleIdentifier else {
            throw SelectedApplicationValidationError.bundleIdentifierMismatch(
                expected: application.bundleIdentifier,
                actual: bundleIdentifier
            )
        }
    }
}
