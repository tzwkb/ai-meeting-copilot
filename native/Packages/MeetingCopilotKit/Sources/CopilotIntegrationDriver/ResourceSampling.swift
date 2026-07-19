import CopilotAudio
import Darwin
import Foundation

public struct ResourceSample: Codable, Equatable, Sendable {
    public let monotonicNanos: UInt64
    public let nativeRSSMiB: Double
    public let serviceRSSMiB: Double
    public let queueDepth: Int
    public let orphanConnections: Int

    public init(
        monotonicNanos: UInt64,
        nativeRSSMiB: Double,
        serviceRSSMiB: Double,
        queueDepth: Int,
        orphanConnections: Int
    ) {
        precondition(nativeRSSMiB.isFinite && nativeRSSMiB >= 0)
        precondition(serviceRSSMiB.isFinite && serviceRSSMiB >= 0)
        precondition(queueDepth >= 0 && orphanConnections >= 0)
        self.monotonicNanos = monotonicNanos
        self.nativeRSSMiB = nativeRSSMiB
        self.serviceRSSMiB = serviceRSSMiB
        self.queueDepth = queueDepth
        self.orphanConnections = orphanConnections
    }

    enum CodingKeys: String, CodingKey {
        case monotonicNanos = "monotonic_nanos"
        case nativeRSSMiB = "native_rss_mib"
        case serviceRSSMiB = "service_rss_mib"
        case queueDepth = "queue_depth"
        case orphanConnections = "orphan_connections"
    }

    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let monotonicNanos = try container.decode(UInt64.self, forKey: .monotonicNanos)
        let nativeRSSMiB = try container.decode(Double.self, forKey: .nativeRSSMiB)
        let serviceRSSMiB = try container.decode(Double.self, forKey: .serviceRSSMiB)
        let queueDepth = try container.decode(Int.self, forKey: .queueDepth)
        let orphanConnections = try container.decode(Int.self, forKey: .orphanConnections)
        guard nativeRSSMiB.isFinite, nativeRSSMiB >= 0,
              serviceRSSMiB.isFinite, serviceRSSMiB >= 0,
              queueDepth >= 0, orphanConnections >= 0 else {
            throw DecodingError.dataCorrupted(
                .init(
                    codingPath: decoder.codingPath,
                    debugDescription: "resource sample values must be finite and non-negative"
                )
            )
        }
        self.init(
            monotonicNanos: monotonicNanos,
            nativeRSSMiB: nativeRSSMiB,
            serviceRSSMiB: serviceRSSMiB,
            queueDepth: queueDepth,
            orphanConnections: orphanConnections
        )
    }
}

public enum ResourceSamplingError: Error, Sendable, Equatable {
    case residentMemoryUnavailable
}

public struct MachResourceSampler: Sendable {
    private let clock: ContinuousTime

    public init(clock: ContinuousTime = .system) {
        self.clock = clock
    }

    public func sample(
        serviceRSSMiB: Double,
        queueDepth: Int,
        orphanConnections: Int
    ) throws -> ResourceSample {
        var info = mach_task_basic_info_data_t()
        var count = mach_msg_type_number_t(
            MemoryLayout<mach_task_basic_info_data_t>.size
                / MemoryLayout<natural_t>.size
        )
        let status = withUnsafeMutablePointer(to: &info) { pointer in
            pointer.withMemoryRebound(to: integer_t.self, capacity: Int(count)) {
                task_info(
                    mach_task_self_,
                    task_flavor_t(MACH_TASK_BASIC_INFO),
                    $0,
                    &count
                )
            }
        }
        guard status == KERN_SUCCESS else {
            throw ResourceSamplingError.residentMemoryUnavailable
        }
        return ResourceSample(
            monotonicNanos: clock.nowNanoseconds(),
            nativeRSSMiB: Double(info.resident_size) / 1_048_576,
            serviceRSSMiB: serviceRSSMiB,
            queueDepth: queueDepth,
            orphanConnections: orphanConnections
        )
    }
}
