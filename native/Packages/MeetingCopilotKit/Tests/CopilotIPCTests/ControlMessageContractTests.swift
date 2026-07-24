import Foundation
import XCTest
@testable import CopilotCore

final class ControlMessageContractTests: XCTestCase {
    private let clientFixtures: Set<String> = [
        "hello", "configure-runtime", "start-session", "resume-checkpoint",
        "list-recoverable-meetings", "resume-recovered-meeting",
        "archive-recovered-meeting", "pause-session", "end-session",
        "set-language", "force-generate", "reset-audio-stream", "heartbeat",
        "resource-snapshot",
    ]

    func testAllGoldenFixturesRoundTrip() throws {
        let urls = try XCTUnwrap(
            Bundle.module.urls(forResourcesWithExtension: "json", subdirectory: nil)
        ).sorted { $0.lastPathComponent < $1.lastPathComponent }
        XCTAssertEqual(urls.count, 32)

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

    func testSuggestionRequiresStrictGenerationAttestation() throws {
        let data = try fixture(named: "suggestion-final")
        var object = try XCTUnwrap(
            try JSONSerialization.jsonObject(with: data) as? [String: Any]
        )
        object["generation_pass"] = "initial"
        object["generation_origin"] = "cloud_grounded"
        object["llm_attempted"] = true
        object["llm_succeeded"] = true
        let validData = try JSONSerialization.data(withJSONObject: object)
        guard case let .suggestionFinal(event) = try JSONDecoder().decode(
            ServerEvent.self,
            from: validData
        ) else {
            return XCTFail("expected suggestion final")
        }
        XCTAssertEqual(event.generationPass, .initial)
        XCTAssertEqual(event.generationOrigin, .cloudGrounded)
        XCTAssertTrue(event.llmAttempted)
        XCTAssertTrue(event.llmSucceeded)

        for field in [
            "generation_pass", "generation_origin", "llm_attempted", "llm_succeeded",
        ] {
            var missing = object
            missing.removeValue(forKey: field)
            XCTAssertThrowsError(try JSONDecoder().decode(
                ServerEvent.self,
                from: JSONSerialization.data(withJSONObject: missing)
            ))
        }
        for (field, value) in [
            ("generation_pass", "retry"),
            ("generation_origin", "remote_unknown"),
        ] {
            var invalid = object
            invalid[field] = value
            XCTAssertThrowsError(try JSONDecoder().decode(
                ServerEvent.self,
                from: JSONSerialization.data(withJSONObject: invalid)
            ))
        }
        var integerBoolean = object
        integerBoolean["llm_attempted"] = 1
        XCTAssertThrowsError(try JSONDecoder().decode(
            ServerEvent.self,
            from: JSONSerialization.data(withJSONObject: integerBoolean)
        ))
        for invalid in [
            ["llm_attempted": false, "llm_succeeded": true],
            ["generation_origin": "local_provisional", "llm_attempted": true],
            ["generation_origin": "cloud_grounded", "llm_succeeded": false],
        ] as [[String: Any]] {
            var invalidObject = object
            invalid.forEach { invalidObject[$0.key] = $0.value }
            XCTAssertThrowsError(try JSONDecoder().decode(
                ServerEvent.self,
                from: JSONSerialization.data(withJSONObject: invalidObject)
            ))
        }
    }

    func testStreamingSuggestionDeltaHasDistinctIncompleteAttestation() throws {
        let data = try fixture(named: "suggestion-final")
        var object = try XCTUnwrap(
            try JSONSerialization.jsonObject(with: data) as? [String: Any]
        )
        object["type"] = "suggestion_delta"
        object["generation_origin"] = "cloud_streaming"
        object["llm_attempted"] = true
        object["llm_succeeded"] = false
        object["evidence_status"] = "no_knowledge_evidence"
        object["knowledge_source_ids"] = []
        object["meeting_refs"] = []

        let validData = try JSONSerialization.data(withJSONObject: object)
        guard case let .suggestionDelta(event) = try JSONDecoder().decode(
            ServerEvent.self,
            from: validData
        ) else {
            return XCTFail("expected streaming suggestion delta")
        }
        XCTAssertEqual(event.generationOrigin, .cloudStreaming)
        XCTAssertTrue(event.llmAttempted)
        XCTAssertFalse(event.llmSucceeded)

        for invalid in [
            ["type": "suggestion_final"],
            ["llm_attempted": false],
            ["llm_succeeded": true],
            ["generation_origin": "cloud_streaming", "knowledge_source_ids": ["S1"]],
        ] as [[String: Any]] {
            var invalidObject = object
            invalid.forEach { invalidObject[$0.key] = $0.value }
            if invalidObject["knowledge_source_ids"] as? [String] == ["S1"] {
                invalidObject["evidence_status"] = "grounded"
            }
            XCTAssertThrowsError(try JSONDecoder().decode(
                ServerEvent.self,
                from: JSONSerialization.data(withJSONObject: invalidObject)
            ))
        }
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

    func testLifecycleOperationIDIsRequiredAndBounded() throws {
        for name in ["pause-session", "end-session"] {
            let data = try fixture(named: name)
            var object = try XCTUnwrap(
                try JSONSerialization.jsonObject(with: data) as? [String: Any]
            )
            object.removeValue(forKey: "operation_id")
            XCTAssertThrowsError(
                try JSONDecoder().decode(
                    ClientCommand.self,
                    from: JSONSerialization.data(withJSONObject: object)
                )
            )

            object = try XCTUnwrap(
                try JSONSerialization.jsonObject(with: data) as? [String: Any]
            )
            object["operation_id"] = String(repeating: "x", count: 65)
            XCTAssertThrowsError(
                try JSONDecoder().decode(
                    ClientCommand.self,
                    from: JSONSerialization.data(withJSONObject: object)
                )
            )
        }
    }

    func testCheckpointOperationIDCannotMasqueradeAsRestoreCorrelation() throws {
        let checkpointData = try fixture(named: "checkpoint")
        var checkpoint = try XCTUnwrap(
            try JSONSerialization.jsonObject(with: checkpointData) as? [String: Any]
        )
        XCTAssertNoThrow(
            try JSONDecoder().decode(
                ServerEvent.self,
                from: JSONSerialization.data(withJSONObject: checkpoint)
            )
        )
        checkpoint.removeValue(forKey: "operation_id")
        XCTAssertNoThrow(
            try JSONDecoder().decode(
                ServerEvent.self,
                from: JSONSerialization.data(withJSONObject: checkpoint)
            )
        )

        let restoredData = try fixture(named: "checkpoint-restored")
        var restored = try XCTUnwrap(
            try JSONSerialization.jsonObject(with: restoredData) as? [String: Any]
        )
        restored["operation_id"] = "pause-1"
        XCTAssertThrowsError(
            try JSONDecoder().decode(
                ServerEvent.self,
                from: JSONSerialization.data(withJSONObject: restored)
            )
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

    func testLaunchFallbackIdentityRequiresAndEncodesExplicitNullVolumeUUID() throws {
        let identity = KnowledgeRootIdentity(
            rootUUID: UUID(),
            volumeUUID: nil,
            identityKind: .launchFallback,
            identityProofSHA256: String(repeating: "a", count: 64),
            canonicalPathSHA256: String(repeating: "b", count: 64)
        )
        let encoded = try XCTUnwrap(
            JSONSerialization.jsonObject(with: JSONEncoder().encode(identity))
                as? [String: Any]
        )
        XCTAssertTrue(encoded["volume_uuid"] is NSNull)

        var missing = encoded
        missing.removeValue(forKey: "volume_uuid")
        XCTAssertThrowsError(
            try JSONDecoder().decode(
                KnowledgeRootIdentity.self,
                from: JSONSerialization.data(withJSONObject: missing)
            )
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

    func testConfigureRuntimeAcceptsPOSIXRealPathWithoutFoundationAliasRewriting() throws {
        let identity = KnowledgeRootIdentity(
            rootUUID: UUID(),
            volumeUUID: nil,
            identityKind: .launchFallback,
            identityProofSHA256: String(repeating: "a", count: 64),
            canonicalPathSHA256: String(repeating: "b", count: 64)
        )
        XCTAssertNoThrow(try ClientCommand.configureRuntime(
            knowledgeRoot: "/private/var/folders/fixture/knowledge",
            knowledgeRootIdentity: identity,
            meetingOutputRoot: "/private/var/folders/fixture/meetings",
            modelRoot: NSHomeDirectory()
                + "/Library/Application Support/AI Meeting Copilot/tests/models",
            llm: .v1(
                providerID: "fixture",
                baseURL: "https://fixture.invalid",
                modelID: "fixture",
                contextWindowTokens: 2_048,
                connectTimeoutMilliseconds: 100,
                totalTimeoutMilliseconds: 200,
                credentialReferenceID: "fixture"
            ),
            adaptiveQualityEnabled: false
        ))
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

    func testRetrievalStatusDecodesOnlyCompleteContentFreeDiagnosticTuple() throws {
        let data = try fixture(named: "retrieval-status")
        var object = try XCTUnwrap(
            try JSONSerialization.jsonObject(with: data) as? [String: Any]
        )
        object["query_sha256"] = String(repeating: "a", count: 64)
        object["snapshot_sha256"] = String(repeating: "b", count: 64)
        object["dense_top_score"] = 0.81
        object["sparse_top_score"] = 1.2
        object["gate_passed"] = true

        guard case let .retrievalStatus(event) = try JSONDecoder().decode(
            ServerEvent.self,
            from: JSONSerialization.data(withJSONObject: object)
        ) else {
            return XCTFail("expected retrieval status")
        }
        XCTAssertEqual(event.querySHA256, String(repeating: "a", count: 64))
        XCTAssertEqual(event.snapshotSHA256, String(repeating: "b", count: 64))
        XCTAssertEqual(event.denseTopScore, 0.81)
        XCTAssertEqual(event.sparseTopScore, 1.2)
        XCTAssertEqual(event.gatePassed, true)

        for field in ["query_sha256", "snapshot_sha256", "gate_passed"] {
            var incomplete = object
            incomplete.removeValue(forKey: field)
            XCTAssertThrowsError(try JSONDecoder().decode(
                ServerEvent.self,
                from: JSONSerialization.data(withJSONObject: incomplete)
            ))
        }
        var started = object
        started["status"] = "started"
        XCTAssertThrowsError(try JSONDecoder().decode(
            ServerEvent.self,
            from: JSONSerialization.data(withJSONObject: started)
        ))
    }

    func testAssemblyProvenanceIsAllOrNothingForRetrievalAndSuggestions() throws {
        for fixtureName in ["retrieval-status", "suggestion-final"] {
            let data = try fixture(named: fixtureName)
            var object = try XCTUnwrap(
                try JSONSerialization.jsonObject(with: data) as? [String: Any]
            )
            object["assembly_id"] = "assembly-1"
            object["assembly_revision"] = 2
            object["assembled_question"] = "First fragment\nsecond fragment"

            let decoded = try JSONDecoder().decode(
                ServerEvent.self,
                from: JSONSerialization.data(withJSONObject: object)
            )
            switch decoded {
            case let .retrievalStatus(event):
                XCTAssertEqual(event.assemblyID, "assembly-1")
                XCTAssertEqual(event.assemblyRevision, 2)
                XCTAssertEqual(event.assembledQuestion, "First fragment\nsecond fragment")
            case let .suggestionFinal(event):
                XCTAssertEqual(event.assemblyID, "assembly-1")
                XCTAssertEqual(event.assemblyRevision, 2)
                XCTAssertEqual(event.assembledQuestion, "First fragment\nsecond fragment")
            default:
                XCTFail("unexpected event type")
            }

            for field in ["assembly_id", "assembly_revision", "assembled_question"] {
                var incomplete = object
                incomplete.removeValue(forKey: field)
                XCTAssertThrowsError(try JSONDecoder().decode(
                    ServerEvent.self,
                    from: JSONSerialization.data(withJSONObject: incomplete)
                ))
            }
        }
    }

    private func fixture(named name: String) throws -> Data {
        let url = try XCTUnwrap(Bundle.module.url(forResource: name, withExtension: "json"))
        return try Data(contentsOf: url)
    }

    private func jsonObject(_ data: Data) throws -> NSDictionary {
        try XCTUnwrap(try JSONSerialization.jsonObject(with: data) as? NSDictionary)
    }
}
