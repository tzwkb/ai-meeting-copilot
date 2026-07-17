import Foundation

public enum RestartDecision: Sendable, Equatable {
    case restart(after: Duration)
    case stopAndRequireUser
}

public struct RestartPolicy: Sendable {
    private let failureWindowSeconds: TimeInterval
    private var failures: [TimeInterval] = []

    public init(failureWindowSeconds: TimeInterval = 60) {
        self.failureWindowSeconds = failureWindowSeconds
    }

    var failureCount: Int { failures.count }

    public mutating func recordFailure(at timestamp: TimeInterval) -> RestartDecision {
        failures.removeAll { timestamp - $0 >= failureWindowSeconds }
        failures.append(timestamp)
        switch failures.count {
        case 1: return .restart(after: .milliseconds(250))
        case 2: return .restart(after: .milliseconds(500))
        default: return .stopAndRequireUser
        }
    }

    public mutating func recordStable(at timestamp: TimeInterval) {
        guard let latest = failures.last, timestamp - latest >= failureWindowSeconds else { return }
        failures.removeAll(keepingCapacity: false)
    }

    public mutating func reset() {
        failures.removeAll(keepingCapacity: false)
    }
}
