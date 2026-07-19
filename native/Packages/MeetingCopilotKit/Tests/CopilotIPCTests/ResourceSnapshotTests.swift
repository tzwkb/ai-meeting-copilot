import CopilotAudio
import CopilotCore
@testable import CopilotIPC
import Foundation
import XCTest

final class ResourceSnapshotTests: XCTestCase {
    func testResourceSnapshotMessagesUseOnlyContentFreeFields() throws {
        let command = ClientCommand.resourceSnapshot(snapshotID: "sample-1")
        let encodedCommand = try XCTUnwrap(
            JSONSerialization.jsonObject(
                with: ControlMessageCodec().encode(command).data(using: .utf8)!
            ) as? [String: Any]
        )
        XCTAssertEqual(
            Set(encodedCommand.keys),
            Set(["protocol_version", "type", "snapshot_id"])
        )

        let event = ServerEvent.resourceSnapshot(ResourceSnapshotEvent(
            protocolVersion: 1,
            type: "resource_snapshot",
            snapshotID: "sample-1",
            queueDepth: 3,
            orphanConnections: 0,
            serviceProcessID: 123,
            serviceRSSMiB: 12.5
        ))
        let encodedEvent = try XCTUnwrap(
            JSONSerialization.jsonObject(with: JSONEncoder().encode(event))
                as? [String: Any]
        )
        XCTAssertEqual(
            Set(encodedEvent.keys),
            Set([
                "protocol_version", "type", "snapshot_id", "queue_depth",
                "orphan_connections", "service_process_id", "service_rss_mib",
            ])
        )
        let decoded = try ControlMessageCodec().decodeServerEvent(
            String(data: JSONEncoder().encode(event), encoding: .utf8)!
        )
        XCTAssertEqual(decoded, event)
    }

    func testResourceSnapshotRejectsMissingOrNegativeServiceRSS() throws {
        let valid: [String: Any] = [
            "protocol_version": 1,
            "type": "resource_snapshot",
            "snapshot_id": "sample-1",
            "queue_depth": 0,
            "orphan_connections": 0,
            "service_process_id": 123,
            "service_rss_mib": 12.5,
        ]
        var missing = valid
        missing.removeValue(forKey: "service_rss_mib")
        XCTAssertThrowsError(try JSONDecoder().decode(
            ServerEvent.self,
            from: JSONSerialization.data(withJSONObject: missing)
        ))

        var negative = valid
        negative["service_rss_mib"] = -0.1
        XCTAssertThrowsError(try JSONDecoder().decode(
            ServerEvent.self,
            from: JSONSerialization.data(withJSONObject: negative)
        ))
    }

    func testResourceCloseBarrierMessagesUseOnlyContentFreeFields() throws {
        let command = ClientCommand.resourceCloseBarrier(barrierID: "barrier-1")
        let encodedCommand = try XCTUnwrap(
            JSONSerialization.jsonObject(
                with: ControlMessageCodec().encode(command).data(using: .utf8)!
            ) as? [String: Any]
        )
        XCTAssertEqual(
            Set(encodedCommand.keys),
            Set(["protocol_version", "type", "barrier_id"])
        )

        let event = ServerEvent.resourceCloseBarrier(ResourceCloseBarrierEvent(
            protocolVersion: 1,
            type: "resource_close_barrier",
            barrierID: "barrier-1",
            lifecycleDrained: true
        ))
        let decoded = try ControlMessageCodec().decodeServerEvent(
            String(data: JSONEncoder().encode(event), encoding: .utf8)!
        )
        XCTAssertEqual(decoded, event)
    }

    func testAudioSendWindowReportsCurrentFramesInsteadOfCapacityOrMaximum() async {
        let sessionID = UUID()
        let window = AudioSendWindow(
            sessionID: sessionID,
            maximumUnacknowledgedNanos: 0
        )
        _ = await window.enqueue(frame(sequence: 0, timestamp: 1))
        _ = await window.enqueue(frame(sequence: 1, timestamp: 2))

        let beforeAcknowledgement = await window.currentDepth
        XCTAssertEqual(beforeAcknowledgement, 2)
        _ = await window.acknowledge(.v1(sessionID: sessionID, sequence: 0))
        let afterAcknowledgement = await window.currentDepth
        XCTAssertEqual(afterAcknowledgement, 1)
    }

    private func frame(sequence: UInt64, timestamp: UInt64) -> AudioFrame {
        AudioFrame(
            channel: .remote,
            sequence: sequence,
            captureMonotonicNanos: timestamp,
            flags: 0,
            pcmS16LE: Data(repeating: 0, count: AudioFrame.payloadBytesPerFrame)
        )
    }
}
