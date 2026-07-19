import CopilotAudio
import CopilotCore
import Foundation
import XCTest
@testable import CopilotIPC

final class AudioSendWindowTests: XCTestCase {
    func testTwoSecondCaptureTimeWindowAdvancesOnlyAfterCumulativeAck() async {
        let sessionID = UUID()
        let window = AudioSendWindow(sessionID: sessionID)
        var immediatelySendable: [AudioFrame] = []
        for index in 0...101 {
            immediatelySendable += await window.enqueue(frame(
                sequence: UInt64(index),
                timestamp: UInt64(index) * 20_000_000
            ))
        }
        XCTAssertEqual(immediatelySendable.last?.sequence, 100)
        let promoted = await window.acknowledge(.v1(sessionID: sessionID, sequence: 0))
        XCTAssertEqual(promoted.map(\.sequence), [101])
    }

    func testResetBlocksAllFramesUntilExactCorrelatedAck() async {
        let sessionID = UUID()
        let window = AudioSendWindow(sessionID: sessionID)
        await window.beginReset(resetID: "r1", resumeFromSequence: 10)
        let blocked = await window.enqueue(frame(sequence: 10, timestamp: 9_000_000_000))
        let staleAck = await window.completeReset(
            resetID: "wrong", sessionID: sessionID, resumeFromSequence: 10
        )
        let wrongSessionAck = await window.completeReset(
            resetID: "r1", sessionID: UUID(), resumeFromSequence: 10
        )
        let wrongResumeAck = await window.completeReset(
            resetID: "r1", sessionID: sessionID, resumeFromSequence: 11
        )
        XCTAssertTrue(blocked.isEmpty)
        XCTAssertNil(staleAck)
        XCTAssertNil(wrongSessionAck)
        XCTAssertNil(wrongResumeAck)
        let releasedValue = await window.completeReset(
            resetID: "r1", sessionID: sessionID, resumeFromSequence: 10
        )
        guard let released = releasedValue else {
            XCTFail("an exact reset acknowledgement must return released frames")
            return
        }
        XCTAssertEqual(released.map(\.sequence), [10])
        XCTAssertTrue(released.first?.hasFlag(.discontinuity) == true)
    }

    func testExactResetAckWithoutQueuedFramesReturnsPresentEmptyResult() async {
        let sessionID = UUID()
        let window = AudioSendWindow(sessionID: sessionID)
        await window.beginReset(resetID: "r1", resumeFromSequence: 10)

        let result = await window.completeReset(
            resetID: "r1", sessionID: sessionID, resumeFromSequence: 10
        )

        guard let frames = result else {
            XCTFail("an exact reset acknowledgement must return a present result")
            return
        }
        XCTAssertTrue(frames.isEmpty)
    }

    func testReplayOverflowUsesSameSessionSilenceAndNoTriggerCursor() {
        let sessionID = UUID()
        let retained = (50...100).map { frame(
            sequence: UInt64($0),
            timestamp: UInt64($0) * 20_000_000
        ) }
        let plan = AudioSendWindow.makeReplayPlan(
            sessionID: sessionID,
            retainedFrames: retained,
            lastAudioAck: .v1(sessionID: sessionID, sequence: 10),
            latestSilence: .v1(sessionID: sessionID, sequence: 60),
            lastSuggestion: .v1(
                sessionID: sessionID,
                triggerUtteranceID: "u1",
                triggerRevision: 1,
                endSequence: 70
            )
        )
        XCTAssertTrue(plan.requiresReset)
        XCTAssertEqual(plan.resumeFromSequence, 60)
        XCTAssertTrue(plan.frames.first?.hasFlag(.replay) == true)
        XCTAssertTrue(plan.frames.first?.hasFlag(.discontinuity) == true)
        XCTAssertTrue(plan.frames.first { $0.sequence == 70 }?.hasFlag(.noTrigger) == true)
        XCTAssertFalse(plan.frames.first { $0.sequence == 71 }?.hasFlag(.noTrigger) == true)
    }

    func testOldSessionCursorCannotMarkNewSessionNoTrigger() {
        let current = UUID()
        let old = UUID()
        let plan = AudioSendWindow.makeReplayPlan(
            sessionID: current,
            retainedFrames: [frame(sequence: 0, timestamp: 0)],
            lastAudioAck: .v1(sessionID: old, sequence: 99),
            latestSilence: nil,
            lastSuggestion: .v1(
                sessionID: old,
                triggerUtteranceID: "u1",
                triggerRevision: 1,
                endSequence: 99
            )
        )
        XCTAssertFalse(plan.frames[0].hasFlag(.noTrigger))
    }

    private func frame(sequence: UInt64, timestamp: UInt64) -> AudioFrame {
        AudioFrame(
            channel: .remote,
            sequence: sequence,
            captureMonotonicNanos: timestamp,
            flags: 0,
            pcmS16LE: Data(repeating: 0, count: 640)
        )
    }
}
