import CopilotCore
import Foundation

public typealias AudioStreamResetReason = AudioResetReason

public struct AudioFrame: Sendable, Equatable {
    public static let durationNanos: UInt64 = 20_000_000
    public static let sampleRate: UInt32 = 16_000
    public static let samplesPerFrame: UInt32 = 320
    public static let payloadBytesPerFrame: Int = 640

    public let channel: AudioChannel
    public let sequence: UInt64
    public let captureMonotonicNanos: UInt64
    public let flags: UInt16
    public let pcmS16LE: Data

    public var sampleCount: UInt32 {
        UInt32(pcmS16LE.count / MemoryLayout<Int16>.size)
    }

    public init(
        channel: AudioChannel,
        sequence: UInt64,
        captureMonotonicNanos: UInt64,
        flags: UInt16,
        pcmS16LE: Data
    ) {
        self.channel = channel
        self.sequence = sequence
        self.captureMonotonicNanos = captureMonotonicNanos
        self.flags = flags | (channel == .me ? AudioFrameFlag.noTrigger.rawValue : 0)
        self.pcmS16LE = pcmS16LE
    }

    public func hasFlag(_ flag: AudioFrameFlag) -> Bool {
        flags & flag.rawValue != 0
    }

    func addingFlags(_ additionalFlags: UInt16) -> AudioFrame {
        AudioFrame(
            channel: channel,
            sequence: sequence,
            captureMonotonicNanos: captureMonotonicNanos,
            flags: flags | additionalFlags,
            pcmS16LE: pcmS16LE
        )
    }
}

public struct ConvertedAudioFrame: Sendable, Equatable {
    public let captureMonotonicNanos: UInt64
    public let pcmS16LE: Data

    public var sampleCount: UInt32 {
        UInt32(pcmS16LE.count / MemoryLayout<Int16>.size)
    }
}

public enum AudioCaptureEvent: Sendable, Equatable {
    case frame(AudioFrame)
    case discontinuity(
        reason: AudioStreamResetReason,
        droppedAfterSequence: UInt64?,
        resumeFromSequence: UInt64
    )
    case degraded(String)
}

public typealias AudioCaptureEventSink = @Sendable (AudioCaptureEvent) async -> Void
