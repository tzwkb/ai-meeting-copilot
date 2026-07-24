import CopilotCore
import Foundation

public protocol AudioFrameRouting: Sendable {
    func start() async
    func pause() async
    func resume() async
    func reset(reason: AudioStreamResetReason) async
    func degraded(_ message: String) async
    func stop() async
}

public actor AudioFrameRouter: AudioFrameRouting {
    private let remoteIngress: RealtimeIngressHandle
    private let microphoneIngress: RealtimeIngressHandle
    private let remoteConsumer: RealtimeIngressConsumer
    private let microphoneConsumer: RealtimeIngressConsumer
    private let replayBuffer: AudioReplayBuffer
    private let silenceTracker: SilenceBoundaryTracker
    private let eventSink: AudioCaptureEventSink
    private let remoteConverter = AudioFrameConverter()
    private let microphoneConverter = AudioFrameConverter()

    private var worker: Task<Void, Never>?
    private var running = false
    private var workerGeneration: UInt64 = 0
    private var nextSequence: UInt64 = 0
    private var lastRemoteDropCount: UInt64
    private var lastMicrophoneDropCount: UInt64
    private var markNextFrameDiscontinuous = false
    private var resetting = false

    public init(
        remoteIngress: RealtimeIngressHandle,
        microphoneIngress: RealtimeIngressHandle,
        replayBuffer: AudioReplayBuffer = AudioReplayBuffer(),
        silenceTracker: SilenceBoundaryTracker = SilenceBoundaryTracker(),
        eventSink: @escaping AudioCaptureEventSink
    ) {
        precondition(remoteIngress.channel == .remote)
        precondition(microphoneIngress.channel == .me)
        self.remoteIngress = remoteIngress
        self.microphoneIngress = microphoneIngress
        remoteConsumer = remoteIngress.makeConsumer()
        microphoneConsumer = microphoneIngress.makeConsumer()
        self.replayBuffer = replayBuffer
        self.silenceTracker = silenceTracker
        self.eventSink = eventSink
        lastRemoteDropCount = remoteIngress.dropCount
        lastMicrophoneDropCount = microphoneIngress.dropCount
    }

    public func start() async {
        guard !running else { return }
        beginWorker()
    }

    public func pause() async {
        await stopWorker(clearState: false)
    }

    public func resume() async {
        guard !running else { return }
        remoteConverter.reset()
        microphoneConverter.reset()
        beginWorker()
    }

    public func reset(reason: AudioStreamResetReason) async {
        await performReset(reason: reason)
    }

    public func degraded(_ message: String) async {
        await eventSink(.degraded(message))
    }

    public func stop() async {
        await stopWorker(clearState: true)
        nextSequence = 0
    }

    public func replay() -> AudioReplayBuffer {
        replayBuffer
    }

    public func latestSilenceBoundary() async -> UInt64? {
        let oldestSequence = await replayBuffer.oldestSequence()
        return await silenceTracker.latestBoundary(availableFrom: oldestSequence)
    }

    public func drainAvailableFrames() async {
        guard running, !resetting else { return }
        let generation = workerGeneration
        while await drainOneIteration(generation: generation) {}
    }

    private func beginWorker() {
        running = true
        workerGeneration &+= 1
        let generation = workerGeneration
        worker = Task { [weak self] in
            await self?.runLoop(generation: generation)
        }
    }

    private func stopWorker(clearState: Bool) async {
        running = false
        workerGeneration &+= 1
        let activeWorker = worker
        worker = nil
        activeWorker?.cancel()
        await activeWorker?.value
        remoteIngress.clear()
        microphoneIngress.clear()
        remoteConverter.reset()
        microphoneConverter.reset()
        markNextFrameDiscontinuous = false
        resetting = false
        lastRemoteDropCount = remoteIngress.dropCount
        lastMicrophoneDropCount = microphoneIngress.dropCount
        if clearState {
            await replayBuffer.clear()
            await silenceTracker.reset()
        }
    }

    private func runLoop(generation: UInt64) async {
        while running, generation == workerGeneration, !Task.isCancelled {
            let didWork = await drainOneIteration(generation: generation)
            if !didWork {
                try? await Task.sleep(for: .milliseconds(2))
            }
        }
    }

    private func drainOneIteration(generation: UInt64) async -> Bool {
        guard running, generation == workerGeneration, !resetting else { return false }

        let remoteDrops = remoteIngress.dropCount
        let microphoneDrops = microphoneIngress.dropCount
        if remoteDrops != lastRemoteDropCount || microphoneDrops != lastMicrophoneDropCount {
            lastRemoteDropCount = remoteDrops
            lastMicrophoneDropCount = microphoneDrops
            await performReset(reason: .captureOverrun)
            return true
        }

        var didWork = false
        if let remoteFrame = remoteConsumer.pop() {
            didWork = true
            await route(remoteFrame, generation: generation)
        }
        guard running, generation == workerGeneration, !resetting else { return didWork }
        if let microphoneFrame = microphoneConsumer.pop() {
            didWork = true
            await route(microphoneFrame, generation: generation)
        }
        return didWork
    }

    private func route(_ ingressFrame: RealtimeIngressFrame, generation: UInt64) async {
        if ingressFrame.discontinuity {
            await performReset(reason: .clockDiscontinuity)
            return
        }
        let converter = ingressFrame.channel == .remote ? remoteConverter : microphoneConverter
        if converter.requiresDiscontinuity(for: ingressFrame.format) {
            await performReset(reason: .deviceChange)
            return
        }
        if converter.requiresClockDiscontinuity(for: ingressFrame) {
            await performReset(reason: .clockDiscontinuity)
            return
        }
        do {
            let convertedFrames = try converter.convert(ingressFrame)
            for converted in convertedFrames {
                guard running, generation == workerGeneration, !resetting else { return }
                guard nextSequence != UInt64.max else {
                    running = false
                    await eventSink(.degraded("audio sequence space exhausted"))
                    return
                }
                var flags: UInt16 = ingressFrame.channel == .me
                    ? AudioFrameFlag.noTrigger.rawValue
                    : 0
                if markNextFrameDiscontinuous {
                    flags |= AudioFrameFlag.discontinuity.rawValue
                    markNextFrameDiscontinuous = false
                }
                let frame = AudioFrame(
                    channel: ingressFrame.channel,
                    sequence: nextSequence,
                    captureMonotonicNanos: converted.captureMonotonicNanos,
                    flags: flags,
                    pcmS16LE: converted.pcmS16LE
                )
                nextSequence += 1
                await replayBuffer.append(frame)
                if frame.channel == .remote {
                    _ = await silenceTracker.observe(frame)
                }
                guard running, generation == workerGeneration, !resetting else { return }
                await eventSink(.frame(frame))
            }
        } catch {
            await eventSink(.degraded("audio conversion failed: \(error)"))
        }
    }

    private func performReset(reason: AudioStreamResetReason) async {
        guard !resetting else { return }
        resetting = true
        remoteIngress.clear()
        microphoneIngress.clear()
        remoteConverter.reset()
        microphoneConverter.reset()
        await replayBuffer.clear()
        await silenceTracker.reset()
        markNextFrameDiscontinuous = true
        let droppedAfter = nextSequence == 0 ? nil : nextSequence - 1
        await eventSink(.discontinuity(
            reason: reason,
            droppedAfterSequence: droppedAfter,
            resumeFromSequence: nextSequence
        ))
        resetting = false
    }
}
