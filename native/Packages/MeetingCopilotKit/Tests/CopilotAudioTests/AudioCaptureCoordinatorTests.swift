import AVFAudio
import CopilotCore
import CopilotRealtimeRing
import XCTest
@testable import CopilotAudio

final class AudioCaptureCoordinatorTests: XCTestCase {
    func testDisabledMicrophoneCaptureAllowsMeIngressWithoutOpeningAudioInput() async throws {
        let capture = DisabledMicrophoneCapture()
        let microphone = RealtimeIngressHandle.testing(
            slotCount: 2,
            bytesPerSlot: 16_384,
            channel: .me
        )

        try await capture.start(ingress: microphone)
        await capture.stop()
    }

    func testDisabledMicrophoneCaptureRejectsRemoteIngress() async throws {
        let capture = DisabledMicrophoneCapture()
        let remote = RealtimeIngressHandle.testing(
            slotCount: 2,
            bytesPerSlot: 16_384,
            channel: .remote
        )

        do {
            try await capture.start(ingress: remote)
            XCTFail("disabled microphone must still enforce channel ownership")
        } catch {
            XCTAssertEqual(error as? MicrophoneCaptureError, .invalidIngressChannel)
        }
    }

    func testMicrophoneTapOnlyPushesBorrowedBufferIntoCRing() throws {
        let packageRoot = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
        let source = try String(
            contentsOf: packageRoot.appendingPathComponent(
                "Sources/CopilotAudio/MicrophoneCapture.swift"
            ),
            encoding: .utf8
        )
        let start = try XCTUnwrap(source.range(of: "input.installTap("))
        let end = try XCTUnwrap(source.range(of: "        do {", range: start.upperBound..<source.endIndex))
        let callback = String(source[start.lowerBound..<end.lowerBound])
        XCTAssertTrue(callback.contains("amc_ring_push_abl"))
        for forbidden in ["Data(", "Array(", "FileHandle", "FileManager", ".write(", "print("] {
            XCTAssertFalse(callback.contains(forbidden), "microphone tap contains \(forbidden)")
        }
    }

    func testRouterAssignsOneGlobalSequenceAndKeepsChannelsSeparate() async throws {
        let remote = RealtimeIngressHandle.testing(
            slotCount: 8,
            bytesPerSlot: 16_384,
            channel: .remote
        )
        let microphone = RealtimeIngressHandle.testing(
            slotCount: 8,
            bytesPerSlot: 16_384,
            channel: .me
        )
        let recorder = RouterEventRecorder()
        let router = AudioFrameRouter(
            remoteIngress: remote,
            microphoneIngress: microphone
        ) { event in
            await recorder.record(event)
        }
        await router.start()
        try pushTwentyMilliseconds(to: remote, timestamp: 1_000_000_000)
        try pushTwentyMilliseconds(to: microphone, timestamp: 1_001_000_000)
        guard await waitForEventCount(2, recorder: recorder) else {
            XCTFail("timed out waiting for two routed frames")
            await router.stop()
            return
        }

        let events = await recorder.events
        let frames = events.compactMap { event -> AudioFrame? in
            guard case let .frame(frame) = event else { return nil }
            return frame
        }
        guard frames.count == 2 else {
            XCTFail("expected one frame from each channel, got \(events)")
            await router.stop()
            return
        }
        XCTAssertEqual(frames.map(\.sequence), [0, 1])
        XCTAssertEqual(frames.map(\.channel), [.remote, .me])
        XCTAssertEqual(Set(frames.map(\.sequence)).count, frames.count)
        XCTAssertTrue(frames.allSatisfy { $0.pcmS16LE.count == 640 })
        XCTAssertTrue(frames[1].hasFlag(.noTrigger))

        await router.pause()
        try pushTwentyMilliseconds(to: remote, timestamp: 2_000_000_000)
        try? await Task.sleep(for: .milliseconds(20))
        let countAfterPause = await recorder.events.count
        XCTAssertEqual(countAfterPause, 2)
        await router.stop()
    }

    func testRouterStopThenStartBeginsNewSessionAtSequenceZero() async throws {
        let remote = RealtimeIngressHandle.testing(
            slotCount: 8,
            bytesPerSlot: 16_384,
            channel: .remote
        )
        let microphone = RealtimeIngressHandle.testing(
            slotCount: 8,
            bytesPerSlot: 16_384,
            channel: .me
        )
        let recorder = RouterEventRecorder()
        let router = AudioFrameRouter(
            remoteIngress: remote,
            microphoneIngress: microphone
        ) { event in
            await recorder.record(event)
        }

        await router.start()
        try pushTwentyMilliseconds(to: remote, timestamp: 1_000_000_000)
        guard await waitForEventCount(1, recorder: recorder) else {
            XCTFail("timed out waiting for first-session frame")
            await router.stop()
            return
        }
        await router.stop()

        await router.start()
        try pushTwentyMilliseconds(to: remote, timestamp: 2_000_000_000)
        guard await waitForEventCount(2, recorder: recorder) else {
            XCTFail("timed out waiting for second-session frame")
            await router.stop()
            return
        }

        let frames = await recorder.events.compactMap { event -> AudioFrame? in
            guard case let .frame(frame) = event else { return nil }
            return frame
        }
        XCTAssertEqual(frames.map(\.sequence), [0, 0])
        await router.stop()
    }

    func testRouterPauseThenResumePreservesSequence() async throws {
        let remote = RealtimeIngressHandle.testing(
            slotCount: 8,
            bytesPerSlot: 16_384,
            channel: .remote
        )
        let microphone = RealtimeIngressHandle.testing(
            slotCount: 8,
            bytesPerSlot: 16_384,
            channel: .me
        )
        let recorder = RouterEventRecorder()
        let replayBuffer = AudioReplayBuffer()
        let router = AudioFrameRouter(
            remoteIngress: remote,
            microphoneIngress: microphone,
            replayBuffer: replayBuffer
        ) { event in
            await recorder.record(event)
        }

        await router.start()
        try pushTwentyMilliseconds(to: remote, timestamp: 1_000_000_000)
        guard await waitForEventCount(1, recorder: recorder) else {
            XCTFail("timed out waiting for pre-pause frame")
            await router.stop()
            return
        }
        await router.pause()
        let replayAfterPause = await replayBuffer.frames(after: nil)
        XCTAssertEqual(
            replayAfterPause.map(\.sequence),
            [0],
            "pause must preserve unacknowledged audio until checkpoint succeeds"
        )

        await router.resume()
        try pushTwentyMilliseconds(to: remote, timestamp: 2_000_000_000)
        guard await waitForEventCount(2, recorder: recorder) else {
            XCTFail("timed out waiting for post-resume frame")
            await router.stop()
            return
        }

        let frames = await recorder.events.compactMap { event -> AudioFrame? in
            guard case let .frame(frame) = event else { return nil }
            return frame
        }
        XCTAssertEqual(frames.map(\.sequence), [0, 1])
        await router.stop()
        let replayAfterStop = await replayBuffer.frames(after: nil)
        XCTAssertTrue(replayAfterStop.isEmpty)
    }

    func testRingOverrunEmitsResetBeforeMarkedPostGapFrame() async throws {
        let remote = RealtimeIngressHandle.testing(
            slotCount: 2,
            bytesPerSlot: 16_384,
            channel: .remote
        )
        let microphone = RealtimeIngressHandle.testing(
            slotCount: 2,
            bytesPerSlot: 16_384,
            channel: .me
        )
        let recorder = RouterEventRecorder()
        let router = AudioFrameRouter(
            remoteIngress: remote,
            microphoneIngress: microphone
        ) { event in
            await recorder.record(event)
        }
        try pushTwentyMilliseconds(to: remote, timestamp: 1_000_000_000)
        try pushTwentyMilliseconds(to: remote, timestamp: 1_020_000_000)
        XCTAssertFalse(try pushTwentyMilliseconds(
            to: remote,
            timestamp: 1_040_000_000,
            requireSuccess: false
        ))

        await router.start()
        guard await waitForEventCount(1, recorder: recorder) else {
            XCTFail("timed out waiting for capture_overrun reset")
            await router.stop()
            return
        }
        try pushTwentyMilliseconds(to: remote, timestamp: 2_000_000_000)
        guard await waitForEventCount(2, recorder: recorder) else {
            XCTFail("timed out waiting for post-overrun frame")
            await router.stop()
            return
        }

        let events = await recorder.events
        guard events.count >= 2,
              case let .discontinuity(reason, droppedAfter, resumeFrom) = events[0],
              case let .frame(frame) = events[1] else {
            XCTFail("expected reset before post-gap frame")
            await router.stop()
            return
        }
        XCTAssertEqual(reason, .captureOverrun)
        XCTAssertNil(droppedAfter)
        XCTAssertEqual(resumeFrom, 0)
        XCTAssertEqual(frame.sequence, 0)
        XCTAssertTrue(frame.hasFlag(.discontinuity))
        await router.stop()
    }

    func testThirtyResetsPreserveUniqueSequencesAndChannelTags() async throws {
        let remote = RealtimeIngressHandle.testing(
            slotCount: 8,
            bytesPerSlot: 16_384,
            channel: .remote
        )
        let microphone = RealtimeIngressHandle.testing(
            slotCount: 8,
            bytesPerSlot: 16_384,
            channel: .me
        )
        let recorder = RouterEventRecorder()
        let router = AudioFrameRouter(
            remoteIngress: remote,
            microphoneIngress: microphone
        ) { event in
            await recorder.record(event)
        }
        await router.start()

        for transition in 0..<30 {
            await router.reset(reason: .deviceChange)
            let ingress = transition.isMultiple(of: 2) ? remote : microphone
            try pushTwentyMilliseconds(
                to: ingress,
                timestamp: 10_000_000_000 + UInt64(transition) * 20_000_000
            )
            guard await waitForEventCount((transition + 1) * 2, recorder: recorder) else {
                XCTFail("timed out during transition \(transition)")
                await router.stop()
                return
            }
        }

        let events = await recorder.events
        let frames = events.compactMap { event -> AudioFrame? in
            guard case let .frame(frame) = event else { return nil }
            return frame
        }
        XCTAssertEqual(frames.map(\.sequence), (0..<30).map(UInt64.init))
        XCTAssertEqual(Set(frames.map(\.sequence)).count, 30)
        XCTAssertEqual(frames.map(\.channel), (0..<30).map {
            $0.isMultiple(of: 2) ? AudioChannel.remote : AudioChannel.me
        })
        XCTAssertTrue(frames.allSatisfy { $0.hasFlag(.discontinuity) })
        await router.stop()
    }

    func testPauseStopsBothChannelsClearsRouterAndResumePreservesSequenceOwner() async throws {
        let system = RecordingSystemCapture()
        let microphone = RecordingMicrophoneCapture()
        let router = RecordingAudioRouter()
        let coordinator = makeCoordinator(system: system, microphone: microphone, router: router)

        try await coordinator.start(scope: .processes([42]))
        await coordinator.pause()
        try await coordinator.resume(scope: .processes([42]))

        let systemActions = await system.actions
        let microphoneActions = await microphone.actions
        let routerActions = await router.actions
        XCTAssertEqual(systemActions, ["start", "stop", "start"])
        XCTAssertEqual(microphoneActions, ["start", "stop", "start"])
        XCTAssertEqual(routerActions, ["start", "pause", "resume"])
    }

    func testCoordinatorStartsMicrophoneBeforeCreatingSystemTapAndStopsInReverseOrder() async throws {
        let actions = CaptureLifecycleRecorder()
        let coordinator = AudioCaptureCoordinator(
            systemCapture: OrderedSystemCapture(actions: actions),
            microphoneCapture: OrderedMicrophoneCapture(actions: actions),
            router: RecordingAudioRouter(),
            remoteIngress: RealtimeIngressHandle.testing(
                slotCount: 8,
                bytesPerSlot: 16_384,
                channel: .remote
            ),
            microphoneIngress: RealtimeIngressHandle.testing(
                slotCount: 8,
                bytesPerSlot: 16_384,
                channel: .me
            ),
            deviceMonitorFactory: { _ in RecordingDeviceMonitor() }
        )

        try await coordinator.start(scope: .allSystem(excluding: []))
        await coordinator.stop()

        let recorded = await actions.values
        XCTAssertEqual(recorded, [
            "microphone.start",
            "system.start",
            "system.stop",
            "microphone.stop",
        ])
    }

    func testThirtyDeviceTransitionsAreSerializedIntoSingleRebuilds() async throws {
        let system = RecordingSystemCapture()
        let microphone = RecordingMicrophoneCapture()
        let router = RecordingAudioRouter()
        let coordinator = makeCoordinator(system: system, microphone: microphone, router: router)
        try await coordinator.start(scope: .allSystem(excluding: []))

        for _ in 0..<30 {
            await coordinator.handleDiscontinuity(reason: .deviceChange)
        }

        let resetCount = await router.resetReasons.count
        let maximumConcurrentResets = await router.maximumConcurrentResets
        let systemStartCount = await system.startCount
        let microphoneStartCount = await microphone.startCount
        XCTAssertEqual(resetCount, 30)
        XCTAssertEqual(maximumConcurrentResets, 1)
        XCTAssertEqual(systemStartCount, 31)
        XCTAssertEqual(microphoneStartCount, 31)
    }

    func testStopReleasesCapturesRouterAndMonitorIdempotently() async throws {
        let system = RecordingSystemCapture()
        let microphone = RecordingMicrophoneCapture()
        let router = RecordingAudioRouter()
        let monitor = RecordingDeviceMonitor()
        let coordinator = makeCoordinator(
            system: system,
            microphone: microphone,
            router: router,
            monitor: monitor
        )
        try await coordinator.start(scope: .processes([42]))
        await coordinator.stop()
        await coordinator.stop()

        let routerActions = await router.actions
        let state = await coordinator.state
        XCTAssertEqual(routerActions, ["start", "stop"])
        XCTAssertEqual(monitor.stopCount, 1)
        XCTAssertEqual(state, .stopped)
    }

    private func makeCoordinator(
        system: RecordingSystemCapture,
        microphone: RecordingMicrophoneCapture,
        router: RecordingAudioRouter,
        monitor: RecordingDeviceMonitor = RecordingDeviceMonitor()
    ) -> AudioCaptureCoordinator {
        AudioCaptureCoordinator(
            systemCapture: system,
            microphoneCapture: microphone,
            router: router,
            remoteIngress: RealtimeIngressHandle.testing(
                slotCount: 8,
                bytesPerSlot: 16_384,
                channel: .remote
            ),
            microphoneIngress: RealtimeIngressHandle.testing(
                slotCount: 8,
                bytesPerSlot: 16_384,
                channel: .me
            ),
            deviceMonitorFactory: { _ in monitor }
        )
    }

    @discardableResult
    private func pushTwentyMilliseconds(
        to ingress: RealtimeIngressHandle,
        timestamp: UInt64,
        requireSuccess: Bool = true
    ) throws -> Bool {
        let format = try XCTUnwrap(AVAudioFormat(
            commonFormat: .pcmFormatFloat32,
            sampleRate: 48_000,
            channels: 2,
            interleaved: true
        ))
        let buffer = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 960))
        buffer.frameLength = 960
        let audioBuffers = UnsafeMutableAudioBufferListPointer(buffer.mutableAudioBufferList)
        for index in audioBuffers.indices {
            guard let bytes = audioBuffers[index].mData else { continue }
            _ = bytes.initializeMemory(
                as: UInt8.self,
                repeating: 0,
                count: Int(audioBuffers[index].mDataByteSize)
            )
        }
        var streamDescription = format.streamDescription.pointee
        ingress.configure(format: streamDescription)
        let pushed = amc_ring_push_abl(
            ingress.ring,
            buffer.audioBufferList,
            &streamDescription,
            timestamp
        )
        if requireSuccess {
            XCTAssertTrue(pushed)
        }
        return pushed
    }

    private func waitForEventCount(_ count: Int, recorder: RouterEventRecorder) async -> Bool {
        for _ in 0..<200 {
            if await recorder.events.count >= count { return true }
            try? await Task.sleep(for: .milliseconds(5))
        }
        return false
    }
}

private actor RouterEventRecorder {
    private(set) var events: [AudioCaptureEvent] = []
    func record(_ event: AudioCaptureEvent) { events.append(event) }
}

private actor RecordingSystemCapture: SystemAudioCapturing {
    private(set) var actions: [String] = []
    var startCount: Int { actions.filter { $0 == "start" }.count }
    func start(scope: CaptureScope, ingress: RealtimeIngressHandle) async throws { actions.append("start") }
    func stop() async { actions.append("stop") }
}

private actor RecordingMicrophoneCapture: MicrophoneCapturing {
    private(set) var actions: [String] = []
    var startCount: Int { actions.filter { $0 == "start" }.count }
    func start(ingress: RealtimeIngressHandle) async throws { actions.append("start") }
    func stop() async { actions.append("stop") }
}

private actor CaptureLifecycleRecorder {
    private(set) var values: [String] = []
    func append(_ value: String) { values.append(value) }
}

private actor OrderedSystemCapture: SystemAudioCapturing {
    let actions: CaptureLifecycleRecorder
    init(actions: CaptureLifecycleRecorder) { self.actions = actions }
    func start(scope: CaptureScope, ingress: RealtimeIngressHandle) async throws {
        await actions.append("system.start")
    }
    func stop() async { await actions.append("system.stop") }
}

private actor OrderedMicrophoneCapture: MicrophoneCapturing {
    let actions: CaptureLifecycleRecorder
    init(actions: CaptureLifecycleRecorder) { self.actions = actions }
    func start(ingress: RealtimeIngressHandle) async throws {
        await actions.append("microphone.start")
    }
    func stop() async { await actions.append("microphone.stop") }
}

private actor RecordingAudioRouter: AudioFrameRouting {
    private(set) var actions: [String] = []
    private(set) var resetReasons: [AudioStreamResetReason] = []
    private(set) var maximumConcurrentResets = 0
    private var resetsInFlight = 0

    func start() async { actions.append("start") }
    func pause() async { actions.append("pause") }
    func resume() async { actions.append("resume") }
    func reset(reason: AudioStreamResetReason) async {
        resetsInFlight += 1
        maximumConcurrentResets = max(maximumConcurrentResets, resetsInFlight)
        resetReasons.append(reason)
        await Task.yield()
        resetsInFlight -= 1
    }
    func degraded(_ message: String) async {}
    func stop() async { actions.append("stop") }
}

private final class RecordingDeviceMonitor: AudioDeviceMonitoring, @unchecked Sendable {
    private(set) var startCount = 0
    private(set) var stopCount = 0
    func start() throws { startCount += 1 }
    func stop() { stopCount += 1 }
}
