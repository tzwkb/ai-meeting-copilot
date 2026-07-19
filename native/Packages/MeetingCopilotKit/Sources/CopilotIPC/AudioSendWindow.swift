import CopilotAudio
import CopilotCore
import Foundation

public struct AudioReplayPlan: Sendable, Equatable {
    public let requiresReset: Bool
    public let resumeFromSequence: UInt64?
    public let frames: [AudioFrame]
}

public actor AudioSendWindow {
    private struct PendingReset {
        let resetID: String
        let resumeFromSequence: UInt64
        var frames: [AudioFrame]
    }

    private let sessionID: UUID
    private let maximumUnacknowledgedNanos: UInt64
    private var inFlight: [AudioFrame] = []
    private var pending: [AudioFrame] = []
    private var pendingReset: PendingReset?
    private var lastSequence: UInt64?
    private var acknowledgedSequence: UInt64?

    public init(
        sessionID: UUID,
        maximumUnacknowledgedNanos: UInt64 = 2_000_000_000
    ) {
        self.sessionID = sessionID
        self.maximumUnacknowledgedNanos = maximumUnacknowledgedNanos
    }

    public var currentDepth: Int {
        inFlight.count + pending.count + (pendingReset?.frames.count ?? 0)
    }

    public func enqueue(_ frame: AudioFrame) -> [AudioFrame] {
        guard lastSequence.map({ frame.sequence > $0 }) ?? true,
              acknowledgedSequence.map({ frame.sequence > $0 }) ?? true else { return [] }
        lastSequence = frame.sequence
        if pendingReset != nil {
            pendingReset?.frames.append(frame)
            return []
        }
        pending.append(frame)
        return promoteEligible()
    }

    public func acknowledge(_ cursor: SequenceCursor) -> [AudioFrame] {
        guard cursor.sessionID == sessionID,
              acknowledgedSequence.map({ cursor.sequence > $0 }) ?? true else { return [] }
        acknowledgedSequence = cursor.sequence
        inFlight.removeAll { $0.sequence <= cursor.sequence }
        pending.removeAll { $0.sequence <= cursor.sequence }
        return promoteEligible()
    }

    public func beginReset(resetID: String, resumeFromSequence: UInt64) {
        guard pendingReset == nil else { return }
        inFlight.removeAll(keepingCapacity: false)
        pending.removeAll(keepingCapacity: false)
        acknowledgedSequence = nil
        lastSequence = resumeFromSequence == 0 ? nil : resumeFromSequence - 1
        pendingReset = PendingReset(
            resetID: resetID,
            resumeFromSequence: resumeFromSequence,
            frames: []
        )
    }

    public func completeReset(
        resetID: String,
        sessionID: UUID,
        resumeFromSequence: UInt64
    ) -> [AudioFrame]? {
        guard let reset = pendingReset,
              reset.resetID == resetID,
              self.sessionID == sessionID,
              reset.resumeFromSequence == resumeFromSequence else { return nil }
        pendingReset = nil
        pending = reset.frames.filter { $0.sequence >= resumeFromSequence }
        if let first = pending.first {
            pending[0] = Self.addingFlags(first, AudioFrameFlag.discontinuity.rawValue)
        }
        return promoteEligible()
    }

    public func cancelReset(resetID: String) {
        guard pendingReset?.resetID == resetID else { return }
        clear()
    }

    public func quarantineForDiscontinuity(resetID: String, resumeFrame: AudioFrame) {
        inFlight.removeAll(keepingCapacity: false)
        pending.removeAll(keepingCapacity: false)
        acknowledgedSequence = nil
        pendingReset = PendingReset(
            resetID: resetID,
            resumeFromSequence: resumeFrame.sequence,
            frames: [resumeFrame]
        )
        lastSequence = resumeFrame.sequence
    }

    public func clear() {
        inFlight.removeAll(keepingCapacity: false)
        pending.removeAll(keepingCapacity: false)
        pendingReset = nil
        lastSequence = nil
        acknowledgedSequence = nil
    }

    public static func makeReplayPlan(
        sessionID: UUID,
        retainedFrames: [AudioFrame],
        lastAudioAck: SequenceCursor?,
        latestSilence: SequenceCursor?,
        lastSuggestion: SuggestionCursor?
    ) -> AudioReplayPlan {
        guard let first = retainedFrames.first else {
            return AudioReplayPlan(requiresReset: false, resumeFromSequence: nil, frames: [])
        }
        let matchingAck = lastAudioAck.flatMap { $0.sessionID == sessionID ? $0.sequence : nil }
        let overflow = matchingAck.map { acknowledged in
            acknowledged < first.sequence
                && acknowledged != UInt64.max
                && acknowledged + 1 < first.sequence
        } ?? false
        let silence = latestSilence.flatMap { cursor -> UInt64? in
            guard cursor.sessionID == sessionID, cursor.sequence >= first.sequence,
                  retainedFrames.last.map({ cursor.sequence <= $0.sequence }) == true else { return nil }
            return cursor.sequence
        }
        let resume = overflow ? (silence ?? first.sequence) : nil
        let noTriggerThrough = lastSuggestion.flatMap {
            $0.sessionID == sessionID ? $0.endSequence : nil
        }
        var frames = retainedFrames.filter { frame in
            if let resume { return frame.sequence >= resume }
            if let matchingAck { return frame.sequence > matchingAck }
            return true
        }.map { frame in
            var flags = AudioFrameFlag.replay.rawValue
            if frame.channel == .me || noTriggerThrough.map({ frame.sequence <= $0 }) == true {
                flags |= AudioFrameFlag.noTrigger.rawValue
            }
            return addingFlags(frame, flags)
        }
        if overflow, !frames.isEmpty {
            frames[0] = addingFlags(frames[0], AudioFrameFlag.discontinuity.rawValue)
        }
        return AudioReplayPlan(
            requiresReset: overflow,
            resumeFromSequence: frames.first?.sequence,
            frames: frames
        )
    }

    private func promoteEligible() -> [AudioFrame] {
        var promoted: [AudioFrame] = []
        while let candidate = pending.first {
            let origin = inFlight.first?.captureMonotonicNanos ?? candidate.captureMonotonicNanos
            guard candidate.captureMonotonicNanos >= origin,
                  candidate.captureMonotonicNanos - origin <= maximumUnacknowledgedNanos else {
                break
            }
            pending.removeFirst()
            inFlight.append(candidate)
            promoted.append(candidate)
        }
        return promoted
    }

    private static func addingFlags(_ frame: AudioFrame, _ flags: UInt16) -> AudioFrame {
        AudioFrame(
            channel: frame.channel,
            sequence: frame.sequence,
            captureMonotonicNanos: frame.captureMonotonicNanos,
            flags: frame.flags | flags,
            pcmS16LE: frame.pcmS16LE
        )
    }
}
