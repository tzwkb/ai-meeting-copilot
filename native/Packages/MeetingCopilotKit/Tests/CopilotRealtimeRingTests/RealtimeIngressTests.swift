import CoreAudio
import Foundation
import XCTest
import CopilotRealtimeRing

final class RealtimeIngressTests: XCTestCase {
    func testBorrowedPlanesAreCopiedIntoFixedSlotsAndPoppedOnConsumerThread() throws {
        let ring = try XCTUnwrap(amc_ring_create(4, 2, 32, 125, 3))
        let ringOwner = SendableRingOwner(ring)

        let firstBytes: [UInt8] = [1, 2, 3, 4]
        let secondBytes: [UInt8] = [5, 6, 7, 8, 9, 10]
        let first = UnsafeMutableRawPointer.allocate(
            byteCount: firstBytes.count,
            alignment: MemoryLayout<UInt32>.alignment
        )
        let second = UnsafeMutableRawPointer.allocate(
            byteCount: secondBytes.count,
            alignment: MemoryLayout<UInt32>.alignment
        )
        defer {
            first.deallocate()
            second.deallocate()
        }
        firstBytes.withUnsafeBytes {
            first.copyMemory(from: $0.baseAddress!, byteCount: firstBytes.count)
        }
        secondBytes.withUnsafeBytes {
            second.copyMemory(from: $0.baseAddress!, byteCount: secondBytes.count)
        }

        let buffers = AudioBufferList.allocate(maximumBuffers: 2)
        defer { free(buffers.unsafeMutablePointer) }
        buffers.count = 2
        buffers[0] = AudioBuffer(
            mNumberChannels: 1,
            mDataByteSize: UInt32(firstBytes.count),
            mData: first
        )
        buffers[1] = AudioBuffer(
            mNumberChannels: 2,
            mDataByteSize: UInt32(secondBytes.count),
            mData: second
        )
        var format = AudioStreamBasicDescription(
            mSampleRate: 48_000,
            mFormatID: kAudioFormatLinearPCM,
            mFormatFlags: kAudioFormatFlagIsFloat,
            mBytesPerPacket: 8,
            mFramesPerPacket: 1,
            mBytesPerFrame: 8,
            mChannelsPerFrame: 2,
            mBitsPerChannel: 32,
            mReserved: 0
        )

        XCTAssertTrue(amc_ring_push_abl(ring, buffers.unsafePointer, &format, 9_876_543_210))
        first.storeBytes(of: UInt32.max, as: UInt32.self)
        second.storeBytes(of: UInt32.max, as: UInt32.self)

        let result = ConsumerResult()
        let finished = expectation(description: "consumer popped one frame")
        DispatchQueue(label: "RealtimeIngressTests.consumer").async {
            var metadata = AMCRingFrameMetadata()
            var planes = Array(repeating: AMCRingPlaneMetadata(), count: 2)
            var payload = Array(repeating: UInt8(0), count: 32)
            result.popped = planes.withUnsafeMutableBufferPointer { planeBuffer in
                payload.withUnsafeMutableBytes { payloadBuffer in
                    amc_ring_pop(
                        ringOwner.pointer,
                        &metadata,
                        planeBuffer.baseAddress,
                        UInt32(planeBuffer.count),
                        payloadBuffer.baseAddress,
                        UInt32(payloadBuffer.count)
                    )
                }
            }
            result.metadata = metadata
            result.planes = planes
            result.payload = payload
            finished.fulfill()
        }
        wait(for: [finished], timeout: 1)

        XCTAssertTrue(result.popped)
        XCTAssertEqual(result.metadata.capture_timestamp_ns, 9_876_543_210)
        XCTAssertEqual(result.metadata.format.mSampleRate, 48_000)
        XCTAssertEqual(result.metadata.plane_count, 2)
        XCTAssertEqual(result.metadata.payload_byte_count, 10)
        XCTAssertEqual(result.planes.map(\.channel_count), [1, 2])
        XCTAssertEqual(result.planes.map(\.byte_count), [4, 6])
        XCTAssertEqual(Array(result.payload.prefix(10)), firstBytes + secondBytes)
    }

    func testFullRingDropsNewestFrameWithoutOverwritingUnreadSlots() throws {
        let ring = try XCTUnwrap(amc_ring_create(4, 1, 4, 1, 1))
        defer { amc_ring_destroy(ring) }
        let buffers = AudioBufferList.allocate(maximumBuffers: 1)
        defer { free(buffers.unsafeMutablePointer) }
        let payload = UnsafeMutableRawPointer.allocate(byteCount: 4, alignment: 1)
        defer { payload.deallocate() }
        buffers.count = 1
        buffers[0] = AudioBuffer(mNumberChannels: 1, mDataByteSize: 4, mData: payload)
        var format = AudioStreamBasicDescription()

        for timestamp in 0..<4 {
            XCTAssertTrue(amc_ring_push_abl(ring, buffers.unsafePointer, &format, UInt64(timestamp)))
        }
        XCTAssertFalse(amc_ring_push_abl(ring, buffers.unsafePointer, &format, 4))
        XCTAssertEqual(amc_ring_drop_count(ring), 1)
    }

    func testNextFrameCarriesDiscontinuityExactlyOnce() throws {
        let ring = try XCTUnwrap(amc_ring_create(4, 1, 4, 1, 1))
        defer { amc_ring_destroy(ring) }
        let buffers = AudioBufferList.allocate(maximumBuffers: 1)
        defer { free(buffers.unsafeMutablePointer) }
        let payload = UnsafeMutableRawPointer.allocate(byteCount: 4, alignment: 1)
        defer { payload.deallocate() }
        buffers.count = 1
        buffers[0] = AudioBuffer(mNumberChannels: 1, mDataByteSize: 4, mData: payload)
        var format = AudioStreamBasicDescription()
        amc_ring_mark_discontinuity(ring)
        XCTAssertTrue(amc_ring_push_abl(ring, buffers.unsafePointer, &format, 1))
        XCTAssertTrue(amc_ring_push_abl(ring, buffers.unsafePointer, &format, 2))

        var metadata = AMCRingFrameMetadata()
        var plane = AMCRingPlaneMetadata()
        var bytes = Array(repeating: UInt8(0), count: 4)
        XCTAssertTrue(bytes.withUnsafeMutableBytes {
            amc_ring_pop(ring, &metadata, &plane, 1, $0.baseAddress, 4)
        })
        XCTAssertEqual(metadata.flags & UInt32(AMC_RING_FRAME_DISCONTINUITY), UInt32(AMC_RING_FRAME_DISCONTINUITY))
        XCTAssertTrue(bytes.withUnsafeMutableBytes {
            amc_ring_pop(ring, &metadata, &plane, 1, $0.baseAddress, 4)
        })
        XCTAssertEqual(metadata.flags & UInt32(AMC_RING_FRAME_DISCONTINUITY), 0)
    }

    func testRealtimePushSourceContainsNoForbiddenOperationsOrCallbacks() throws {
        let packageRoot = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
        let sourceURL = packageRoot
            .appendingPathComponent("Sources/CopilotRealtimeRing/CopilotRealtimeRing.c")
        let source = try String(contentsOf: sourceURL, encoding: .utf8)
        let start = try XCTUnwrap(source.range(of: "bool amc_ring_push_abl("))
        let end = try XCTUnwrap(source.range(of: "bool amc_ring_pop(", range: start.upperBound..<source.endIndex))
        let body = String(source[start.lowerBound..<end.lowerBound])
        let forbidden = [
            "malloc", "calloc", "realloc", "free(", "pthread_", "os_unfair_lock",
            "dispatch_", "printf", "fprintf", "NSLog", "os_log", "swift_", "callback",
            "atomic_fetch", "atomic_exchange",
        ]
        for symbol in forbidden {
            XCTAssertFalse(body.contains(symbol), "realtime push contains forbidden symbol: \(symbol)")
        }
        XCTAssertTrue(body.contains("memcpy"))
        XCTAssertTrue(body.contains("atomic_load_explicit"))
        XCTAssertTrue(body.contains("atomic_store_explicit"))
    }

    func testIOProcIsCOnlyAndContainsNoRuntimeAllocationLockOrLoggingSymbols() throws {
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
        let start = try XCTUnwrap(source.range(of: "OSStatus amc_ring_io_proc("))
        let end = try XCTUnwrap(source.range(
            of: "AMCAudioIOProcHandle *amc_ring_io_proc_create(",
            range: start.upperBound..<source.endIndex
        ))
        let body = String(source[start.lowerBound..<end.lowerBound])
        for symbol in [
            "malloc", "calloc", "realloc", "free(", "pthread_", "os_unfair_lock",
            "dispatch_", "printf", "fprintf", "NSLog", "os_log", "swift_",
        ] {
            XCTAssertFalse(body.contains(symbol), "IOProc contains forbidden symbol: \(symbol)")
        }
        XCTAssertTrue(body.contains("amc_ring_push_abl"))
        XCTAssertFalse(body.contains("unsigned __int128"))
    }
}

private final class SendableRingOwner: @unchecked Sendable {
    let pointer: OpaquePointer

    init(_ pointer: OpaquePointer) {
        self.pointer = pointer
    }

    deinit {
        amc_ring_destroy(pointer)
    }
}

private final class ConsumerResult: @unchecked Sendable {
    var popped = false
    var metadata = AMCRingFrameMetadata()
    var planes: [AMCRingPlaneMetadata] = []
    var payload: [UInt8] = []
}
