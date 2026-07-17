import CopilotCore
import Foundation
import XCTest
@testable import CopilotAudio

final class SilenceBoundaryTrackerTests: XCTestCase {
    func testNotificationSpikeRestartsContinuousSilenceWindow() async {
        let tracker = SilenceBoundaryTracker(rmsThreshold: 0.02, minimumSilenceNanos: 100_000_000)
        for index in 0..<4 {
            _ = await tracker.observe(frame(sequence: UInt64(index), timestamp: UInt64(index) * 20_000_000, sample: 20))
        }
        _ = await tracker.observe(frame(sequence: 4, timestamp: 80_000_000, sample: 20_000))
        for index in 5..<9 {
            _ = await tracker.observe(frame(sequence: UInt64(index), timestamp: UInt64(index) * 20_000_000, sample: 20))
        }
        let beforeMinimum = await tracker.latestBoundary(availableFrom: nil)
        XCTAssertNil(beforeMinimum)
        _ = await tracker.observe(frame(sequence: 9, timestamp: 180_000_000, sample: 20))
        let afterMinimum = await tracker.latestBoundary(availableFrom: nil)
        XCTAssertEqual(afterMinimum, 9)
    }

    func testLowVolumeCreatesBoundaryAndEvictionInvalidatesIt() async {
        let tracker = SilenceBoundaryTracker(rmsThreshold: 0.02, minimumSilenceNanos: 40_000_000)
        for index in 0..<3 {
            _ = await tracker.observe(frame(sequence: UInt64(index), timestamp: UInt64(index) * 20_000_000, sample: 100))
        }
        let retained = await tracker.latestBoundary(availableFrom: 0)
        let evicted = await tracker.latestBoundary(availableFrom: 3)
        XCTAssertEqual(retained, 2)
        XCTAssertNil(evicted)
    }

    func testMicrophoneAndSpeechDoNotCreateRemoteSilenceBoundary() async {
        let tracker = SilenceBoundaryTracker(rmsThreshold: 0.02, minimumSilenceNanos: 20_000_000)
        _ = await tracker.observe(frame(channel: .me, sequence: 0, timestamp: 0, sample: 0))
        _ = await tracker.observe(frame(sequence: 1, timestamp: 20_000_000, sample: 20_000))
        let boundary = await tracker.latestBoundary(availableFrom: nil)
        XCTAssertNil(boundary)
    }

    private func frame(
        channel: AudioChannel = .remote,
        sequence: UInt64,
        timestamp: UInt64,
        sample: Int16
    ) -> AudioFrame {
        var values = Array(repeating: sample.littleEndian, count: 320)
        let data = values.withUnsafeBytes { Data($0) }
        return AudioFrame(
            channel: channel,
            sequence: sequence,
            captureMonotonicNanos: timestamp,
            flags: channel == .me ? AudioFrameFlag.noTrigger.rawValue : 0,
            pcmS16LE: data
        )
    }
}
