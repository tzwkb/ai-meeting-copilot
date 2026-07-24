import CoreAudio
import XCTest
import CopilotCore
@testable import CopilotAudio

final class ContinuousTimeTests: XCTestCase {
    func testSystemClockSharesCoreAudioCaptureHostTimeDomain() {
        let lowerBound = AudioConvertHostTimeToNanos(AudioGetCurrentHostTime())
        let actual = ContinuousTime.system.nowNanoseconds()
        let upperBound = AudioConvertHostTimeToNanos(AudioGetCurrentHostTime())

        XCTAssertGreaterThanOrEqual(actual, lowerBound)
        XCTAssertLessThanOrEqual(actual, upperBound)
    }

    func testFullWidthMultiplyDivideProducesExactNanoseconds() {
        let clock = ContinuousTime(timebase: .init(numerator: 3, denominator: 7))
        XCTAssertEqual(
            clock.nanoseconds(rawTicks: 9_223_372_036_854_775_807),
            3_952_873_730_080_618_203
        )
    }

    func testNearBoundaryTickDoesNotRoundThroughFloatingPointOrMilliseconds() {
        let clock = ContinuousTime(timebase: .init(numerator: 125, denominator: 3))
        XCTAssertEqual(clock.nanoseconds(rawTicks: 442_721_857_769_029_238), 18_446_744_073_709_551_583)
        XCTAssertEqual(clock.nanoseconds(rawTicks: 1), 41)
    }

    func testInjectedSleepWakeJumpRemainsInContinuousClockDomain() {
        let source = TickSource([10, 11, 1_000_000, 1_000_001])
        let clock = ContinuousTime(
            timebase: .init(numerator: 5, denominator: 2),
            rawClock: { source.next() }
        )
        XCTAssertEqual(
            (0..<4).map { _ in clock.nowNanoseconds() },
            [25, 27, 2_500_000, 2_500_002]
        )
    }

    func testInterleavedChannelsUseOneCaptureDomainWithoutMillisecondQuantization() {
        let source = TickSource([100, 101, 102, 103])
        let clock = ContinuousTime(
            timebase: .init(numerator: 11, denominator: 7),
            rawClock: { source.next() }
        )
        let samples: [(AudioChannel, UInt64)] = [
            (.remote, clock.nowNanoseconds()),
            (.me, clock.nowNanoseconds()),
            (.remote, clock.nowNanoseconds()),
            (.me, clock.nowNanoseconds()),
        ]
        XCTAssertEqual(samples.map(\.1), [157, 158, 160, 161])
        XCTAssertTrue(zip(samples, samples.dropFirst()).allSatisfy { $0.0.1 < $0.1.1 })
        XCTAssertTrue(samples.allSatisfy { !$0.1.isMultiple(of: 1_000_000) })
    }
}

private final class TickSource: @unchecked Sendable {
    private let ticks: [UInt64]
    private var index = 0

    init(_ ticks: [UInt64]) {
        self.ticks = ticks
    }

    func next() -> UInt64 {
        defer { index += 1 }
        return ticks[index]
    }
}
