import XCTest
@testable import CopilotAudio

final class SystemAudioTapCaptureTests: XCTestCase {
    func testSystemCaptureRejectsMicrophoneIngressChannelBeforeHALCalls() async throws {
        let hal = RecordingHAL()
        let capture = SystemAudioTapCapture(hal: hal)
        let ingress = try XCTUnwrap(RealtimeIngressHandle(
            slotCount: 8,
            bytesPerSlot: 16_384,
            channel: .me,
            clock: ContinuousTime(timebase: .init(numerator: 1, denominator: 1))
        ))
        do {
            try await capture.start(scope: .processes([42]), ingress: ingress)
        } catch {
            XCTAssertEqual(error as? SystemAudioTapCaptureError, .invalidIngressChannel)
            XCTAssertEqual(hal.calls, [])
            return
        }
        XCTFail("system capture must use AudioChannel.remote")
    }

    func testStopDestroysResourcesInReverseOrder() async throws {
        let hal = RecordingHAL()
        let capture = SystemAudioTapCapture(hal: hal)
        let ingress = RealtimeIngressHandle.testing(slotCount: 8, bytesPerSlot: 16_384)
        try await capture.start(scope: .allSystem(excluding: [42]), ingress: ingress)
        await capture.stop()
        XCTAssertEqual(hal.calls, [
            "createTap", "createAggregateDevice", "createIOProc", "startDevice",
            "stopDevice", "destroyIOProc", "destroyAggregateDevice", "destroyTap",
        ])
    }

    func testPartialStartFailureCleansUpCreatedTap() async {
        let hal = RecordingHAL(failAt: "createAggregateDevice")
        let capture = SystemAudioTapCapture(hal: hal)
        let ingress = RealtimeIngressHandle.testing(slotCount: 8, bytesPerSlot: 16_384)
        do {
            try await capture.start(scope: .allSystem(excluding: []), ingress: ingress)
        } catch {
            XCTAssertEqual(hal.calls, ["createTap", "createAggregateDevice", "destroyTap"])
            return
        }
        XCTFail("start must fail")
    }

    func testIOProcFailureCleansAggregateAndTap() async {
        let hal = RecordingHAL(failAt: "createIOProc")
        let capture = SystemAudioTapCapture(hal: hal)
        do {
            try await capture.start(
                scope: .processes([42]),
                ingress: .testing(slotCount: 8, bytesPerSlot: 16_384)
            )
        } catch {
            XCTAssertEqual(hal.calls, [
                "createTap", "createAggregateDevice", "createIOProc",
                "destroyAggregateDevice", "destroyTap",
            ])
            return
        }
        XCTFail("start must fail")
    }

    func testStartFailureDestroysIOProcWithoutStoppingUnstartedDevice() async {
        let hal = RecordingHAL(failAt: "startDevice")
        let capture = SystemAudioTapCapture(hal: hal)
        do {
            try await capture.start(
                scope: .processes([42]),
                ingress: .testing(slotCount: 8, bytesPerSlot: 16_384)
            )
        } catch {
            XCTAssertEqual(hal.calls, [
                "createTap", "createAggregateDevice", "createIOProc", "startDevice",
                "destroyIOProc", "destroyAggregateDevice", "destroyTap",
            ])
            return
        }
        XCTFail("start must fail")
    }

    func testStopIsIdempotent() async throws {
        let hal = RecordingHAL()
        let capture = SystemAudioTapCapture(hal: hal)
        try await capture.start(
            scope: .processes([42]),
            ingress: .testing(slotCount: 8, bytesPerSlot: 16_384)
        )
        await capture.stop()
        await capture.stop()
        XCTAssertEqual(hal.calls.filter { $0 == "destroyTap" }.count, 1)
    }

    func testSecondStartWhileActiveIsRejectedWithoutLeakingResources() async throws {
        let hal = RecordingHAL()
        let capture = SystemAudioTapCapture(hal: hal)
        let ingress = RealtimeIngressHandle.testing(slotCount: 8, bytesPerSlot: 16_384)
        try await capture.start(scope: .processes([42]), ingress: ingress)
        do {
            try await capture.start(scope: .processes([43]), ingress: ingress)
        } catch {
            XCTAssertEqual(error as? SystemAudioTapCaptureError, .alreadyRunning)
            await capture.stop()
            return
        }
        XCTFail("second start must fail")
    }

    func testDeviceChangeClosesOldGenerationRequestsOneResetAndRestarts() async throws {
        let hal = RecordingHAL()
        let sink = RecordingResetSink()
        let capture = SystemAudioTapCapture(hal: hal, resetRequester: sink)
        let ingress = RealtimeIngressHandle.testing(slotCount: 8, bytesPerSlot: 16_384)
        try await capture.start(scope: .processes([42]), ingress: ingress)
        try await capture.restartAfterDiscontinuity(.deviceChange)

        let expectedGeneration = [
            "createTap", "createAggregateDevice", "createIOProc", "startDevice",
        ]
        XCTAssertEqual(Array(hal.calls.prefix(4)), expectedGeneration)
        XCTAssertEqual(Array(hal.calls.suffix(4)), expectedGeneration)
        let resetReasons = await sink.reasons
        let generation = await capture.generation
        XCTAssertEqual(resetReasons, [.deviceChange])
        XCTAssertEqual(generation, 2)
        await capture.stop()
    }
}
