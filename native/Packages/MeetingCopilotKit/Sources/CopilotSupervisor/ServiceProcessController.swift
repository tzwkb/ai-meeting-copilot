import Darwin
import Foundation

public protocol ServiceProcessControlling: Sendable {
    func isLiveSameProcessOrDescendant(
        _ processIdentifier: Int32,
        of launcherProcessIdentifier: Int32
    ) -> Bool
    func isAlive(_ processIdentifier: Int32) -> Bool
    @discardableResult func terminate(_ processIdentifier: Int32) -> Bool
    @discardableResult func kill(_ processIdentifier: Int32) -> Bool
}

public struct DarwinServiceProcessController: ServiceProcessControlling {
    public init() {}

    public func isLiveSameProcessOrDescendant(
        _ processIdentifier: Int32,
        of launcherProcessIdentifier: Int32
    ) -> Bool {
        guard processIdentifier > 1, launcherProcessIdentifier > 1,
              isAlive(processIdentifier), isAlive(launcherProcessIdentifier) else {
            return false
        }
        var candidate = processIdentifier
        var visited: Set<Int32> = []
        for _ in 0..<128 {
            guard visited.insert(candidate).inserted else { return false }
            if candidate == launcherProcessIdentifier { return true }
            guard let parent = parentProcessIdentifier(of: candidate), parent > 1 else {
                return false
            }
            candidate = parent
        }
        return false
    }

    public func isAlive(_ processIdentifier: Int32) -> Bool {
        guard processIdentifier > 1 else { return false }
        if Darwin.kill(processIdentifier, 0) == 0 { return true }
        return errno == EPERM
    }

    @discardableResult
    public func terminate(_ processIdentifier: Int32) -> Bool {
        signal(processIdentifier, signal: SIGTERM)
    }

    @discardableResult
    public func kill(_ processIdentifier: Int32) -> Bool {
        signal(processIdentifier, signal: SIGKILL)
    }

    private func signal(_ processIdentifier: Int32, signal: Int32) -> Bool {
        guard processIdentifier > 1 else { return false }
        if Darwin.kill(processIdentifier, signal) == 0 { return true }
        return errno == ESRCH
    }

    private func parentProcessIdentifier(of processIdentifier: Int32) -> Int32? {
        var info = proc_bsdinfo()
        let expectedSize = MemoryLayout<proc_bsdinfo>.size
        let byteCount = proc_pidinfo(
            processIdentifier,
            PROC_PIDTBSDINFO,
            0,
            &info,
            Int32(expectedSize)
        )
        guard byteCount == Int32(expectedSize) else { return nil }
        return Int32(bitPattern: info.pbi_ppid)
    }
}
