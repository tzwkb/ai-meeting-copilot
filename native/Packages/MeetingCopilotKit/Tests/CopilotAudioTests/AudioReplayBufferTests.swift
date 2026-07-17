import CopilotCore
import Foundation
import XCTest
@testable import CopilotAudio

final class AudioReplayBufferTests: XCTestCase {
    func testAudioPipelineContainsNoRawAudioPersistenceAPI() throws {
        let packageRoot = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
        for name in [
            "AudioFrameConverter.swift", "AudioFrameRouter.swift", "AudioReplayBuffer.swift",
            "MicrophoneCapture.swift", "AudioCaptureCoordinator.swift",
        ] {
            let source = try String(
                contentsOf: packageRoot.appendingPathComponent("Sources/CopilotAudio/\(name)"),
                encoding: .utf8
            )
            for forbidden in [
                "FileHandle", "createFile", "temporaryDirectory", "NSTemporaryDirectory",
                "write(to:", "write(contentsOf:",
            ] {
                XCTAssertFalse(source.contains(forbidden), "\(name) contains \(forbidden)")
            }
        }
    }

    func testSixteenSecondsExpiresFirstSecondAcrossBothChannelsAndPreservesOrder() async {
        let replay = AudioReplayBuffer()
        for tick in 0..<800 {
            let timestamp = UInt64(tick) * 20_000_000
            await replay.append(frame(
                channel: .remote,
                sequence: UInt64(tick * 2),
                timestamp: timestamp
            ))
            await replay.append(frame(
                channel: .me,
                sequence: UInt64(tick * 2 + 1),
                timestamp: timestamp
            ))
        }

        let all = await replay.frames(after: nil)
        XCTAssertEqual(all.first?.sequence, 98)
        XCTAssertEqual(all.last?.sequence, 1_599)
        XCTAssertEqual(all.map(\.sequence), all.map(\.sequence).sorted())
        let remote = await replay.frames(channel: .remote, after: 100)
        XCTAssertTrue(remote.allSatisfy { $0.channel == .remote && $0.sequence > 100 })
    }

    func testReplayAppliesCumulativeAckAndSessionScopedNoTrigger() async throws {
        let replay = AudioReplayBuffer()
        for index in 0..<8 {
            await replay.append(frame(
                channel: index.isMultiple(of: 2) ? .remote : .me,
                sequence: UInt64(index),
                timestamp: UInt64(index) * 20_000_000
            ))
        }
        let sessionID = UUID()
        let ack = try decode(
            SequenceCursor.self,
            "{\"session_id\":\"\(sessionID.uuidString)\",\"sequence\":3}"
        )
        let suggestion = try decode(
            SuggestionCursor.self,
            "{\"session_id\":\"\(sessionID.uuidString)\",\"trigger_utterance_id\":\"u1\","
                + "\"trigger_revision\":1,\"end_sequence\":5}"
        )

        let frames = await replay.framesForReplay(
            sessionID: sessionID,
            after: ack,
            completedSuggestion: suggestion
        )
        XCTAssertEqual(frames.map(\.sequence), [4, 5, 6, 7])
        XCTAssertTrue(frames.allSatisfy { $0.hasFlag(.replay) })
        XCTAssertTrue(frames.filter { $0.sequence <= 5 }.allSatisfy { $0.hasFlag(.noTrigger) })
        XCTAssertTrue(frames.filter { $0.channel == .me }.allSatisfy { $0.hasFlag(.noTrigger) })
    }

    func testClearReleasesAllFrames() async {
        let replay = AudioReplayBuffer()
        await replay.append(frame(channel: .remote, sequence: 0, timestamp: 0))
        await replay.clear()
        let frames = await replay.frames(after: nil)
        XCTAssertTrue(frames.isEmpty)
    }

    private func frame(channel: AudioChannel, sequence: UInt64, timestamp: UInt64) -> AudioFrame {
        AudioFrame(
            channel: channel,
            sequence: sequence,
            captureMonotonicNanos: timestamp,
            flags: channel == .me ? AudioFrameFlag.noTrigger.rawValue : 0,
            pcmS16LE: Data(repeating: 0, count: 640)
        )
    }

    private func decode<T: Decodable>(_ type: T.Type, _ json: String) throws -> T {
        try JSONDecoder().decode(type, from: Data(json.utf8))
    }
}
