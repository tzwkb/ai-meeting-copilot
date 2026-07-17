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
}
