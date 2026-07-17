import CopilotCore
import Foundation

public actor AudioReplayBuffer {
    private let windowNanos: UInt64
    private var storage: [AudioFrame] = []
    private var captureHighWatermark: UInt64?

    public init(windowNanos: UInt64 = 15_000_000_000) {
        self.windowNanos = windowNanos
    }

    public func append(_ frame: AudioFrame) {
        precondition(storage.last.map { frame.sequence > $0.sequence } ?? true)
        storage.append(frame)
        captureHighWatermark = max(captureHighWatermark ?? 0, frame.captureMonotonicNanos)
        evictExpiredFrames()
    }

    public func frames(channel: AudioChannel, after sequence: UInt64?) -> [AudioFrame] {
        storage.filter { frame in
            frame.channel == channel && (sequence.map { frame.sequence > $0 } ?? true)
        }
    }

    public func frames(after sequence: UInt64?) -> [AudioFrame] {
        storage.filter { frame in
            sequence.map { frame.sequence > $0 } ?? true
        }
    }

    public func framesForReplay(
        sessionID: UUID,
        after acknowledged: SequenceCursor?,
        completedSuggestion: SuggestionCursor?
    ) -> [AudioFrame] {
        let acknowledgedSequence = acknowledged.flatMap {
            $0.sessionID == sessionID ? $0.sequence : nil
        }
        let noTriggerThrough = completedSuggestion.flatMap {
            $0.sessionID == sessionID ? $0.endSequence : nil
        }
        return storage.compactMap { frame in
            if let acknowledgedSequence, frame.sequence <= acknowledgedSequence {
                return nil
            }
            var flags = AudioFrameFlag.replay.rawValue
            if frame.channel == .me || noTriggerThrough.map({ frame.sequence <= $0 }) == true {
                flags |= AudioFrameFlag.noTrigger.rawValue
            }
            return frame.addingFlags(flags)
        }
    }

    public func oldestSequence() -> UInt64? {
        storage.first?.sequence
    }

    public func latestSequence() -> UInt64? {
        storage.last?.sequence
    }

    public func clear() {
        storage.removeAll(keepingCapacity: false)
        captureHighWatermark = nil
    }

    private func evictExpiredFrames() {
        guard let captureHighWatermark, captureHighWatermark > windowNanos else { return }
        let cutoff = captureHighWatermark - windowNanos
        storage.removeAll { $0.captureMonotonicNanos < cutoff }
    }
}
