import AVFAudio
import CopilotCore
import Foundation
import XCTest
@testable import CopilotAudio

final class AudioFrameConverterTests: XCTestCase {
    func testIrregularStereoFloatBlocksProduceExactTwentyMillisecondFrames() throws {
        let converter = AudioFrameConverter()
        let clock = ContinuousTime(timebase: .init(numerator: 125, denominator: 3))
        let start = clock.nanoseconds(rawTicks: 24_000_000)
        var frames: [ConvertedAudioFrame] = []
        var inputOffset = 0

        for count in [701, 907, 1_272] {
            let timestamp = start + UInt64(inputOffset) * 1_000_000_000 / 48_000
            frames += try converter.convert(makeStereoFloatFrame(frameCount: count, timestamp: timestamp))
            inputOffset += count
        }

        XCTAssertEqual(frames.count, 3)
        XCTAssertTrue(frames.allSatisfy { $0.pcmS16LE.count == 640 })
        XCTAssertTrue(frames.allSatisfy { $0.sampleCount == 320 })
        XCTAssertEqual(frames.map(\.captureMonotonicNanos), [
            start,
            start + 20_000_000,
            start + 40_000_000,
        ])
    }

    func testResetDropsPartialDurationAndStartsAtPostGapTimestamp() throws {
        let converter = AudioFrameConverter()
        let beforeGap = makeStereoFloatFrame(frameCount: 480, timestamp: 1_000_000_000)
        _ = try converter.convert(beforeGap)
        let afterGap = makeStereoFloatFrame(frameCount: 960, timestamp: 9_000_000_000)
        XCTAssertTrue(converter.requiresClockDiscontinuity(for: afterGap))
        converter.reset()
        let postGap = try converter.convert(afterGap)

        XCTAssertEqual(postGap.count, 1)
        XCTAssertEqual(postGap.first?.captureMonotonicNanos, 9_000_000_000)
    }

    private func makeStereoFloatFrame(frameCount: Int, timestamp: UInt64) -> RealtimeIngressFrame {
        var samples = [Float]()
        samples.reserveCapacity(frameCount * 2)
        for index in 0..<frameCount {
            let value = Float(sin(Double(index) * 0.03)) * 0.25
            samples.append(value)
            samples.append(value * 0.5)
        }
        let bytes = samples.withUnsafeBytes { Data($0) }
        return RealtimeIngressFrame(
            channel: .remote,
            captureTimestampNanoseconds: timestamp,
            format: AudioStreamBasicDescription(
                mSampleRate: 48_000,
                mFormatID: kAudioFormatLinearPCM,
                mFormatFlags: kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked,
                mBytesPerPacket: 8,
                mFramesPerPacket: 1,
                mBytesPerFrame: 8,
                mChannelsPerFrame: 2,
                mBitsPerChannel: 32,
                mReserved: 0
            ),
            planes: [RealtimeAudioPlane(channelCount: 2, bytes: bytes)],
            discontinuity: false
        )
    }
}
