import CopilotCore
import Foundation

public enum AudioCaptureCoordinatorState: Sendable, Equatable {
    case stopped
    case starting
    case running
    case paused
    case recovering
}

public enum AudioCaptureCoordinatorError: Error, Sendable, Equatable {
    case invalidState(AudioCaptureCoordinatorState)
    case ingressAllocationFailed
    case operationSuperseded
}

public typealias AudioDeviceMonitorFactory = @Sendable (
    @escaping AudioDeviceMonitor.EventHandler
) -> any AudioDeviceMonitoring

public actor AudioCaptureCoordinator {
    private let systemCapture: any SystemAudioCapturing
    private let microphoneCapture: any MicrophoneCapturing
    private let router: any AudioFrameRouting
    private let remoteIngress: RealtimeIngressHandle
    private let microphoneIngress: RealtimeIngressHandle
    private let deviceMonitorFactory: AudioDeviceMonitorFactory
    private var deviceMonitor: (any AudioDeviceMonitoring)?
    private var activeScope: CaptureScope?
    private var lifecycleGeneration: UInt64 = 0

    public private(set) var state: AudioCaptureCoordinatorState = .stopped

    public init(
        systemCapture: any SystemAudioCapturing,
        microphoneCapture: any MicrophoneCapturing,
        router: any AudioFrameRouting,
        remoteIngress: RealtimeIngressHandle,
        microphoneIngress: RealtimeIngressHandle,
        deviceMonitorFactory: @escaping AudioDeviceMonitorFactory = { handler in
            AudioDeviceMonitor(handler: handler)
        }
    ) {
        precondition(remoteIngress.channel == .remote)
        precondition(microphoneIngress.channel == .me)
        self.systemCapture = systemCapture
        self.microphoneCapture = microphoneCapture
        self.router = router
        self.remoteIngress = remoteIngress
        self.microphoneIngress = microphoneIngress
        self.deviceMonitorFactory = deviceMonitorFactory
    }

    public init(
        eventSink: @escaping AudioCaptureEventSink,
        systemCapture: any SystemAudioCapturing = SystemAudioTapCapture(),
        microphoneCapture: any MicrophoneCapturing = MicrophoneCapture(),
        remoteIngress: RealtimeIngressHandle? = nil,
        microphoneIngress: RealtimeIngressHandle? = nil,
        replayBuffer: AudioReplayBuffer = AudioReplayBuffer(),
        silenceTracker: SilenceBoundaryTracker = SilenceBoundaryTracker(),
        deviceMonitorFactory: @escaping AudioDeviceMonitorFactory = { handler in
            AudioDeviceMonitor(handler: handler)
        }
    ) {
        guard let resolvedRemoteIngress = remoteIngress ?? RealtimeIngressHandle(
            slotCount: 64,
            bytesPerSlot: 65_536,
            channel: .remote
        ), let resolvedMicrophoneIngress = microphoneIngress ?? RealtimeIngressHandle(
            slotCount: 64,
            bytesPerSlot: 65_536,
            channel: .me
        ) else {
            preconditionFailure("failed to allocate realtime ingress rings")
        }
        self.systemCapture = systemCapture
        self.microphoneCapture = microphoneCapture
        self.remoteIngress = resolvedRemoteIngress
        self.microphoneIngress = resolvedMicrophoneIngress
        self.router = AudioFrameRouter(
            remoteIngress: resolvedRemoteIngress,
            microphoneIngress: resolvedMicrophoneIngress,
            replayBuffer: replayBuffer,
            silenceTracker: silenceTracker,
            eventSink: eventSink
        )
        self.deviceMonitorFactory = deviceMonitorFactory
    }

    public func start(scope: CaptureScope) async throws {
        guard state == .stopped else {
            throw AudioCaptureCoordinatorError.invalidState(state)
        }
        lifecycleGeneration &+= 1
        let generation = lifecycleGeneration
        state = .starting
        activeScope = scope
        do {
            await router.start()
            try requireCurrent(generation, state: .starting)
            try await systemCapture.start(scope: scope, ingress: remoteIngress)
            try requireCurrent(generation, state: .starting)
            try await microphoneCapture.start(ingress: microphoneIngress)
            try requireCurrent(generation, state: .starting)
            let monitor = makeDeviceMonitorIfNeeded()
            try monitor.start()
            try requireCurrent(generation, state: .starting)
            state = .running
        } catch {
            guard generation == lifecycleGeneration else { throw error }
            deviceMonitor?.stop()
            await microphoneCapture.stop()
            await systemCapture.stop()
            await router.stop()
            activeScope = nil
            state = .stopped
            throw error
        }
    }

    public func pause() async {
        guard state == .running else { return }
        lifecycleGeneration &+= 1
        state = .paused
        deviceMonitor?.stop()
        await microphoneCapture.stop()
        await systemCapture.stop()
        await router.pause()
    }

    public func resume(scope: CaptureScope) async throws {
        guard state == .paused else {
            throw AudioCaptureCoordinatorError.invalidState(state)
        }
        lifecycleGeneration &+= 1
        let generation = lifecycleGeneration
        state = .starting
        activeScope = scope
        do {
            await router.resume()
            try requireCurrent(generation, state: .starting)
            try await systemCapture.start(scope: scope, ingress: remoteIngress)
            try requireCurrent(generation, state: .starting)
            try await microphoneCapture.start(ingress: microphoneIngress)
            try requireCurrent(generation, state: .starting)
            try makeDeviceMonitorIfNeeded().start()
            try requireCurrent(generation, state: .starting)
            state = .running
        } catch {
            guard generation == lifecycleGeneration else { throw error }
            deviceMonitor?.stop()
            await microphoneCapture.stop()
            await systemCapture.stop()
            await router.pause()
            state = .paused
            throw error
        }
    }

    public func handleDiscontinuity(reason: AudioStreamResetReason) async {
        guard state == .running, let activeScope else { return }
        lifecycleGeneration &+= 1
        let generation = lifecycleGeneration
        state = .recovering
        await microphoneCapture.stop()
        await systemCapture.stop()
        guard isCurrent(generation, state: .recovering) else { return }
        await router.reset(reason: reason)
        guard isCurrent(generation, state: .recovering) else { return }
        do {
            try await systemCapture.start(scope: activeScope, ingress: remoteIngress)
            guard isCurrent(generation, state: .recovering) else { return }
            try await microphoneCapture.start(ingress: microphoneIngress)
            guard isCurrent(generation, state: .recovering) else { return }
            state = .running
        } catch {
            guard isCurrent(generation, state: .recovering) else { return }
            deviceMonitor?.stop()
            await microphoneCapture.stop()
            await systemCapture.stop()
            await router.pause()
            await router.degraded("audio capture recovery failed: \(error)")
            state = .paused
        }
    }

    public func stop() async {
        guard state != .stopped else { return }
        lifecycleGeneration &+= 1
        state = .stopped
        deviceMonitor?.stop()
        await microphoneCapture.stop()
        await systemCapture.stop()
        await router.stop()
        deviceMonitor = nil
        activeScope = nil
    }

    private func makeDeviceMonitorIfNeeded() -> any AudioDeviceMonitoring {
        if let deviceMonitor {
            return deviceMonitor
        }
        let created = deviceMonitorFactory { [weak self] event in
            Task {
                await self?.handleDiscontinuity(reason: event.reason)
            }
        }
        deviceMonitor = created
        return created
    }

    private func isCurrent(
        _ generation: UInt64,
        state expectedState: AudioCaptureCoordinatorState
    ) -> Bool {
        generation == lifecycleGeneration && state == expectedState
    }

    private func requireCurrent(
        _ generation: UInt64,
        state expectedState: AudioCaptureCoordinatorState
    ) throws {
        guard isCurrent(generation, state: expectedState) else {
            throw AudioCaptureCoordinatorError.operationSuperseded
        }
    }
}
