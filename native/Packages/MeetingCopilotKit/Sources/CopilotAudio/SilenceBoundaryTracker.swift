import CopilotCore
import Foundation

public actor SilenceBoundaryTracker {
    private let rmsThreshold: Double
    private let minimumSilenceNanos: UInt64
    private var silenceStartNanos: UInt64?
    private var boundarySequence: UInt64?

    public init(
        rmsThreshold: Double = 0.015,
        minimumSilenceNanos: UInt64 = 500_000_000
    ) {
        precondition(rmsThreshold >= 0)
        self.rmsThreshold = rmsThreshold
        self.minimumSilenceNanos = minimumSilenceNanos
    }

    @discardableResult
    public func observe(_ frame: AudioFrame) -> UInt64? {
        guard frame.channel == .remote else { return boundarySequence }
        if rootMeanSquare(frame.pcmS16LE) > rmsThreshold {
            silenceStartNanos = nil
            return boundarySequence
        }

        let frameEnd = frame.captureMonotonicNanos.addingReportingOverflow(AudioFrame.durationNanos)
        let endNanos = frameEnd.overflow ? UInt64.max : frameEnd.partialValue
        if silenceStartNanos == nil {
            silenceStartNanos = frame.captureMonotonicNanos
        }
        if let silenceStartNanos, endNanos >= silenceStartNanos,
           endNanos - silenceStartNanos >= minimumSilenceNanos {
            boundarySequence = frame.sequence
        }
        return boundarySequence
    }

    public func latestBoundary(availableFrom oldestSequence: UInt64?) -> UInt64? {
        guard let boundarySequence else { return nil }
        guard let oldestSequence else { return boundarySequence }
        return boundarySequence >= oldestSequence ? boundarySequence : nil
    }

    public func reset() {
        silenceStartNanos = nil
        boundarySequence = nil
    }

    private func rootMeanSquare(_ pcm: Data) -> Double {
        guard pcm.count >= MemoryLayout<Int16>.size else { return 0 }
        var sum = 0.0
        var count = 0
        pcm.withUnsafeBytes { bytes in
            for offset in stride(from: 0, to: bytes.count - 1, by: 2) {
                let littleEndian = bytes.loadUnaligned(fromByteOffset: offset, as: Int16.self)
                let sample = Int16(littleEndian: littleEndian)
                let normalized = Double(sample) / 32_768.0
                sum += normalized * normalized
                count += 1
            }
        }
        return count == 0 ? 0 : sqrt(sum / Double(count))
    }
}
