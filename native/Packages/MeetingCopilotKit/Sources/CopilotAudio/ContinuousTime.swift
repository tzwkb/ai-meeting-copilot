import Darwin

public struct ContinuousTime: Sendable {
    public struct Timebase: Sendable, Equatable {
        public let numerator: UInt32
        public let denominator: UInt32

        public init(numerator: UInt32, denominator: UInt32) {
            precondition(denominator != 0)
            self.numerator = numerator
            self.denominator = denominator
        }
    }

    public static let system: ContinuousTime = {
        var info = mach_timebase_info_data_t()
        precondition(mach_timebase_info(&info) == KERN_SUCCESS)
        return ContinuousTime(
            timebase: Timebase(numerator: info.numer, denominator: info.denom),
            rawClock: { mach_continuous_time() }
        )
    }()

    public let timebase: Timebase
    private let rawClock: @Sendable () -> UInt64

    public init(
        timebase: Timebase,
        rawClock: @escaping @Sendable () -> UInt64 = { mach_continuous_time() }
    ) {
        self.timebase = timebase
        self.rawClock = rawClock
    }

    public func nowNanoseconds() -> UInt64 {
        nanoseconds(rawTicks: rawClock())
    }

    public func nanoseconds(rawTicks: UInt64) -> UInt64 {
        let product = rawTicks.multipliedFullWidth(by: UInt64(timebase.numerator))
        return UInt64(timebase.denominator).dividingFullWidth(product).quotient
    }
}
