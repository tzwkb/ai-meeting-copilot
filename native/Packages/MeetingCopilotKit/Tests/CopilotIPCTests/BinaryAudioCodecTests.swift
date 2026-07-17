import Foundation
import XCTest
@testable import CopilotIPC

final class BinaryAudioCodecTests: XCTestCase {
    func testHeaderMatchesGoldenFixture() throws {
        let header = AudioFrameHeader(
            channel: .remote, flags: 1, sequence: 1,
            captureMonotonicNanos: 1_000_000, sampleCount: 320, payloadBytes: 640
        )
        let data = try BinaryAudioCodec.encode(header)
        XCTAssertEqual(data.count, 32)
        XCTAssertEqual(data.map { String(format: "%02x", $0) }.joined(),
                       "414d435001010001000000000000000100000000000f42400000014000000280")
        XCTAssertEqual(try BinaryAudioCodec.decode(data), header)
    }

    func testUnknownFlagsAreRejected() throws {
        let header = AudioFrameHeader(
            channel: .me, flags: 0x0008, sequence: 1,
            captureMonotonicNanos: 1_000_000, sampleCount: 320, payloadBytes: 640
        )
        XCTAssertThrowsError(try BinaryAudioCodec.encode(header))
    }

    func testCompleteMessageLengthIsRequired() throws {
        let header = AudioFrameHeader(
            channel: .remote, flags: 0, sequence: 1,
            captureMonotonicNanos: 1_000_000, sampleCount: 320, payloadBytes: 640
        )
        let incomplete = try BinaryAudioCodec.encode(header) + Data(repeating: 0, count: 639)
        XCTAssertThrowsError(try BinaryAudioCodec.decodeFrame(incomplete))
    }

    func testMicrophoneAudioRequiresNoTriggerOnEncode() {
        let header = AudioFrameHeader(
            channel: .me, flags: 0, sequence: 1,
            captureMonotonicNanos: 1_000_000, sampleCount: 320, payloadBytes: 640
        )
        XCTAssertThrowsError(try BinaryAudioCodec.encode(header))
    }

    func testMicrophoneAudioRequiresNoTriggerOnDecode() throws {
        let remote = AudioFrameHeader(
            channel: .remote, flags: 0, sequence: 1,
            captureMonotonicNanos: 1_000_000, sampleCount: 320, payloadBytes: 640
        )
        var data = try BinaryAudioCodec.encode(remote)
        data[5] = 2
        XCTAssertThrowsError(try BinaryAudioCodec.decode(data))
    }

    func testRemoteAudioAllowsReplayAndNoTrigger() throws {
        let header = AudioFrameHeader(
            channel: .remote, flags: 0x0003, sequence: 1,
            captureMonotonicNanos: 1_000_000, sampleCount: 320, payloadBytes: 640
        )
        XCTAssertEqual(try BinaryAudioCodec.decode(BinaryAudioCodec.encode(header)), header)
    }
}
