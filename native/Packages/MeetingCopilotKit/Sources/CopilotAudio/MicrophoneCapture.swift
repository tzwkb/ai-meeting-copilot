import AVFAudio
import CopilotCore
import CopilotRealtimeRing
import Foundation

public protocol MicrophoneCapturing: Sendable {
    func start(ingress: RealtimeIngressHandle) async throws
    func stop() async
}

public enum MicrophoneCaptureError: Error, Sendable, Equatable {
    case alreadyRunning
    case invalidIngressChannel
    case unavailableInputFormat
}

public struct DisabledMicrophoneCapture: MicrophoneCapturing {
    public init() {}

    public func start(ingress: RealtimeIngressHandle) async throws {
        guard ingress.channel == .me else {
            throw MicrophoneCaptureError.invalidIngressChannel
        }
    }

    public func stop() async {}
}

public actor MicrophoneCapture: MicrophoneCapturing {
    private let engine: AVAudioEngine
    private let clock: ContinuousTime
    private var running = false

    public init(clock: ContinuousTime = .system) {
        engine = AVAudioEngine()
        self.clock = clock
    }

    public func start(ingress: RealtimeIngressHandle) async throws {
        guard ingress.channel == .me else {
            throw MicrophoneCaptureError.invalidIngressChannel
        }
        guard !running else {
            throw MicrophoneCaptureError.alreadyRunning
        }

        let input = engine.inputNode
        let format = input.outputFormat(forBus: 0)
        guard format.sampleRate > 0, format.channelCount > 0 else {
            throw MicrophoneCaptureError.unavailableInputFormat
        }
        ingress.configure(format: format.streamDescription.pointee)
        let clock = self.clock
        input.installTap(onBus: 0, bufferSize: 960, format: format) { [weak ingress] buffer, time in
            guard let ingress, time.isHostTimeValid else { return }
            var streamDescription = buffer.format.streamDescription.pointee
            let captureNanos = clock.nanoseconds(rawTicks: time.hostTime)
            _ = amc_ring_push_abl(
                ingress.ring,
                buffer.audioBufferList,
                &streamDescription,
                captureNanos
            )
        }
        do {
            engine.prepare()
            try engine.start()
            running = true
        } catch {
            input.removeTap(onBus: 0)
            engine.stop()
            throw error
        }
    }

    public func stop() async {
        guard running else { return }
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
        engine.reset()
        running = false
    }
}
