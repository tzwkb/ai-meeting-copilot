import Foundation
import XCTest
@testable import CopilotCore

final class ControlMessageContractTests: XCTestCase {
    private let clientFixtures: Set<String> = [
        "hello", "configure-runtime", "start-session", "resume-checkpoint",
        "list-recoverable-meetings", "resume-recovered-meeting",
        "archive-recovered-meeting", "pause-session", "end-session",
        "set-language", "force-generate", "reset-audio-stream", "heartbeat",
    ]

    func testAllGoldenFixturesRoundTrip() throws {
        let urls = try XCTUnwrap(
            Bundle.module.urls(forResourcesWithExtension: "json", subdirectory: nil)
        ).sorted { $0.lastPathComponent < $1.lastPathComponent }
        XCTAssertEqual(urls.count, 29)

        let decoder = JSONDecoder()
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys]
        for url in urls {
            let input = try Data(contentsOf: url)
            let output: Data
            if clientFixtures.contains(url.deletingPathExtension().lastPathComponent) {
                output = try encoder.encode(decoder.decode(ClientCommand.self, from: input))
            } else {
                output = try encoder.encode(decoder.decode(ServerEvent.self, from: input))
            }
            XCTAssertEqual(try jsonObject(output), try jsonObject(input), url.lastPathComponent)
        }
    }

    func testUnknownCommandTypeIsRejected() {
        let data = Data(#"{"protocol_version":1,"type":"future_type"}"#.utf8)
        XCTAssertThrowsError(try JSONDecoder().decode(ClientCommand.self, from: data))
    }

    func testNestedCursorExtraKeyIsRejected() throws {
        let data = try fixture(named: "resume-checkpoint")
        var object = try XCTUnwrap(try JSONSerialization.jsonObject(with: data) as? [String: Any])
        var cursor = try XCTUnwrap(object["last_audio_ack"] as? [String: Any])
        cursor["bare_sequence"] = 420
        object["last_audio_ack"] = cursor
        XCTAssertThrowsError(
            try JSONDecoder().decode(ClientCommand.self, from: JSONSerialization.data(withJSONObject: object))
        )
    }

    func testConfigureRuntimeRejectsSecretKey() throws {
        let data = try fixture(named: "configure-runtime")
        var object = try XCTUnwrap(try JSONSerialization.jsonObject(with: data) as? [String: Any])
        var llm = try XCTUnwrap(object["llm"] as? [String: Any])
        llm["api_key"] = "must-not-cross-ipc"
        object["llm"] = llm
        XCTAssertThrowsError(
            try JSONDecoder().decode(ClientCommand.self, from: JSONSerialization.data(withJSONObject: object))
        )
    }

    func testEventRequiresSessionScopedIdentity() throws {
        let data = try fixture(named: "transcript-final")
        var object = try XCTUnwrap(try JSONSerialization.jsonObject(with: data) as? [String: Any])
        object.removeValue(forKey: "session_id")
        XCTAssertThrowsError(
            try JSONDecoder().decode(ServerEvent.self, from: JSONSerialization.data(withJSONObject: object))
        )
    }

    func testSuggestionRequiresPresentNonemptyRequestID() throws {
        let data = try fixture(named: "suggestion-final")
        var object = try XCTUnwrap(try JSONSerialization.jsonObject(with: data) as? [String: Any])
        object.removeValue(forKey: "request_id")
        XCTAssertThrowsError(
            try JSONDecoder().decode(ServerEvent.self, from: JSONSerialization.data(withJSONObject: object))
        )

        object = try XCTUnwrap(try JSONSerialization.jsonObject(with: data) as? [String: Any])
        object["request_id"] = ""
        XCTAssertThrowsError(
            try JSONDecoder().decode(ServerEvent.self, from: JSONSerialization.data(withJSONObject: object))
        )

        object = try XCTUnwrap(try JSONSerialization.jsonObject(with: data) as? [String: Any])
        object["request_id"] = NSNull()
        XCTAssertThrowsError(
            try JSONDecoder().decode(ServerEvent.self, from: JSONSerialization.data(withJSONObject: object))
        )
    }

    func testTranscriptRequiresExplicitNullableRequestID() throws {
        let data = try fixture(named: "transcript-final")
        XCTAssertNoThrow(try JSONDecoder().decode(ServerEvent.self, from: data))

        var object = try XCTUnwrap(try JSONSerialization.jsonObject(with: data) as? [String: Any])
        object.removeValue(forKey: "request_id")
        XCTAssertThrowsError(
            try JSONDecoder().decode(ServerEvent.self, from: JSONSerialization.data(withJSONObject: object))
        )
    }

    func testConfigureRuntimeRejectsModelRootOutsideApplicationSupport() throws {
        let data = try fixture(named: "configure-runtime")
        var object = try XCTUnwrap(try JSONSerialization.jsonObject(with: data) as? [String: Any])
        object["model_root"] = "/tmp/models"
        XCTAssertThrowsError(
            try JSONDecoder().decode(ClientCommand.self, from: JSONSerialization.data(withJSONObject: object))
        )
    }

    func testSuggestionReferenceNamespacesAndEvidenceAreStrict() throws {
        let data = try fixture(named: "suggestion-final")
        var object = try XCTUnwrap(try JSONSerialization.jsonObject(with: data) as? [String: Any])
        object["knowledge_source_ids"] = ["M1"]
        XCTAssertThrowsError(
            try JSONDecoder().decode(ServerEvent.self, from: JSONSerialization.data(withJSONObject: object))
        )

        object = try XCTUnwrap(try JSONSerialization.jsonObject(with: data) as? [String: Any])
        object["knowledge_source_ids"] = []
        object["evidence_status"] = "grounded"
        XCTAssertThrowsError(
            try JSONDecoder().decode(ServerEvent.self, from: JSONSerialization.data(withJSONObject: object))
        )
    }

    func testUnknownHealthAndRetrievalStatusesAreRejected() throws {
        for name in ["health", "retrieval-status"] {
            let data = try fixture(named: name)
            var object = try XCTUnwrap(
                try JSONSerialization.jsonObject(with: data) as? [String: Any]
            )
            object["status"] = "future_status"
            XCTAssertThrowsError(
                try JSONDecoder().decode(
                    ServerEvent.self,
                    from: JSONSerialization.data(withJSONObject: object)
                )
            )
        }
    }

    func testRetrievalStatusRequiresPresentNonemptyRequestID() throws {
        let data = try fixture(named: "retrieval-status")
        var object = try XCTUnwrap(try JSONSerialization.jsonObject(with: data) as? [String: Any])
        object["request_id"] = ""
        XCTAssertThrowsError(
            try JSONDecoder().decode(ServerEvent.self, from: JSONSerialization.data(withJSONObject: object))
        )

        object = try XCTUnwrap(try JSONSerialization.jsonObject(with: data) as? [String: Any])
        object.removeValue(forKey: "request_id")
        XCTAssertThrowsError(
            try JSONDecoder().decode(ServerEvent.self, from: JSONSerialization.data(withJSONObject: object))
        )

        object = try XCTUnwrap(try JSONSerialization.jsonObject(with: data) as? [String: Any])
        object["request_id"] = NSNull()
        XCTAssertThrowsError(
            try JSONDecoder().decode(ServerEvent.self, from: JSONSerialization.data(withJSONObject: object))
        )
    }

    private func fixture(named name: String) throws -> Data {
        let url = try XCTUnwrap(Bundle.module.url(forResource: name, withExtension: "json"))
        return try Data(contentsOf: url)
    }

    private func jsonObject(_ data: Data) throws -> NSDictionary {
        try XCTUnwrap(try JSONSerialization.jsonObject(with: data) as? NSDictionary)
    }
}
