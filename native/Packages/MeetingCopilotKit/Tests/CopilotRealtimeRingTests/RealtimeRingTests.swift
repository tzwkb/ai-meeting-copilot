import CopilotRealtimeRing
import Foundation
import XCTest

final class RealtimeRingTests: XCTestCase {
    func testBytePushHotPathContainsNoAllocationLockLoggingOrCallback() throws {
        let packageRoot = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
        let source = try String(
            contentsOf: packageRoot.appendingPathComponent(
                "Sources/CopilotRealtimeRing/CopilotRealtimeRing.c"
            ),
            encoding: .utf8
        )
        let start = try XCTUnwrap(source.range(of: "bool amc_ring_push("))
        let end = try XCTUnwrap(source.range(
            of: "bool amc_ring_push_abl(",
            range: start.upperBound..<source.endIndex
        ))
        let body = String(source[start.lowerBound..<end.lowerBound])
        for symbol in [
            "malloc", "calloc", "realloc", "free(", "pthread_", "os_unfair_lock",
            "dispatch_", "printf", "fprintf", "NSLog", "os_log", "swift_", "callback",
            "atomic_fetch", "atomic_exchange",
        ] {
            XCTAssertFalse(body.contains(symbol), "byte push contains forbidden symbol: \(symbol)")
        }
        XCTAssertTrue(body.contains("memcpy"))
        XCTAssertTrue(body.contains("atomic_load_explicit"))
        XCTAssertTrue(body.contains("atomic_store_explicit"))
    }

    func testFIFOOverflowAndClear() throws {
        let ring = try XCTUnwrap(amc_ring_create(4, 1, 16, 1, 1))
        defer { amc_ring_destroy(ring) }

        for value in UInt8(0)..<4 {
            XCTAssertTrue([value].withUnsafeBytes {
                amc_ring_push(ring, $0.bindMemory(to: UInt8.self).baseAddress, 1, UInt64(value))
            })
        }
        XCTAssertFalse([UInt8(4)].withUnsafeBytes {
            amc_ring_push(ring, $0.bindMemory(to: UInt8.self).baseAddress, 1, 4)
        })
        XCTAssertEqual(amc_ring_dropped(ring), 1)

        for expected in UInt8(0)..<4 {
            let result = pop(ring, capacity: 16)
            XCTAssertEqual(result?.bytes, [expected])
            XCTAssertEqual(result?.timestamp, UInt64(expected))
        }
        XCTAssertNil(pop(ring, capacity: 16))

        XCTAssertTrue([UInt8(9)].withUnsafeBytes {
            amc_ring_push(ring, $0.bindMemory(to: UInt8.self).baseAddress, 1, 9)
        })
        amc_ring_clear(ring)
        XCTAssertNil(pop(ring, capacity: 16))
    }

    func testTenThousandPushPopPairsWrapWithoutCorruption() throws {
        let ring = try XCTUnwrap(amc_ring_create(4, 1, 32, 1, 1))
        defer { amc_ring_destroy(ring) }

        for index in 0..<10_000 {
            var source = UInt64(index).bigEndian
            XCTAssertTrue(withUnsafeBytes(of: &source) {
                amc_ring_push(ring, $0.bindMemory(to: UInt8.self).baseAddress, 8, UInt64(index))
            })
            let result = try XCTUnwrap(pop(ring, capacity: 32))
            XCTAssertEqual(result.bytes, withUnsafeBytes(of: source) { Array($0) })
            XCTAssertEqual(result.timestamp, UInt64(index))
        }
        XCTAssertEqual(amc_ring_dropped(ring), 0)
    }

    private func pop(_ ring: OpaquePointer, capacity: Int) -> (bytes: [UInt8], timestamp: UInt64)? {
        var metadata = AMCRingFrameMetadata()
        var plane = AMCRingPlaneMetadata()
        var payload = Array(repeating: UInt8(0), count: capacity)
        let didPop = payload.withUnsafeMutableBytes {
            amc_ring_pop(ring, &metadata, &plane, 1, $0.baseAddress, UInt32(capacity))
        }
        guard didPop else { return nil }
        return (Array(payload.prefix(Int(metadata.payload_byte_count))), metadata.capture_timestamp_ns)
    }
}
