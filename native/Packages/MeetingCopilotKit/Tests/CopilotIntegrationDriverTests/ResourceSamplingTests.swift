import Darwin
import Foundation
@testable import CopilotIntegrationDriver
import XCTest

final class ResourceSamplingTests: XCTestCase {
    func testResourceSampleEncodesExactlyTheSanctionedFields() throws {
        let sample = ResourceSample(
            monotonicNanos: 1,
            nativeRSSMiB: 2.5,
            serviceRSSMiB: 3.5,
            queueDepth: 3,
            orphanConnections: 4
        )

        let object = try XCTUnwrap(
            JSONSerialization.jsonObject(with: JSONEncoder().encode(sample))
                as? [String: Any]
        )

        XCTAssertEqual(
            Set(object.keys),
            Set([
                "monotonic_nanos", "native_rss_mib", "service_rss_mib",
                "queue_depth", "orphan_connections",
            ])
        )
    }

    func testMachSamplerUsesMonotonicClockAndFiniteResidentMemory() throws {
        let sampler = MachResourceSampler()

        let first = try sampler.sample(
            serviceRSSMiB: 12.5,
            queueDepth: 2,
            orphanConnections: 1
        )
        usleep(1_000)
        let second = try sampler.sample(
            serviceRSSMiB: 13.5,
            queueDepth: 3,
            orphanConnections: 0
        )

        XCTAssertGreaterThan(second.monotonicNanos, first.monotonicNanos)
        XCTAssertTrue(first.nativeRSSMiB.isFinite)
        XCTAssertGreaterThan(first.nativeRSSMiB, 0)
        XCTAssertEqual(first.serviceRSSMiB, 12.5)
        XCTAssertEqual(second.serviceRSSMiB, 13.5)
        XCTAssertEqual(first.queueDepth, 2)
        XCTAssertEqual(first.orphanConnections, 1)
    }

    func testResourceSampleDecoderRejectsInvalidRSSAttribution() throws {
        let valid: [String: Any] = [
            "monotonic_nanos": 1,
            "native_rss_mib": 2.5,
            "service_rss_mib": 3.5,
            "queue_depth": 0,
            "orphan_connections": 0,
        ]
        for key in ["native_rss_mib", "service_rss_mib"] {
            var invalid = valid
            invalid[key] = -0.1
            XCTAssertThrowsError(try JSONDecoder().decode(
                ResourceSample.self,
                from: JSONSerialization.data(withJSONObject: invalid)
            ))
        }
    }
}
