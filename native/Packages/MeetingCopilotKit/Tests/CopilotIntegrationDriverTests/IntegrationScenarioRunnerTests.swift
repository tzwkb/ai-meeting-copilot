import Foundation
import XCTest
@testable import CopilotIntegrationDriver

final class IntegrationScenarioRunnerTests: XCTestCase {
    func testAllDeterministicExcludesRealEndpointAndPercentileNeedsThirtyRuns() async throws {
        let executor = RecordingScenarioExecutor()
        let runner = IntegrationScenarioRunner(executor: executor)
        let report = try await runner.run(scenario: .allDeterministic, repetitions: 1)
        XCTAssertFalse(executor.scenarios.contains(.realEndpoint))
        XCTAssertNil(report.readyP95Milliseconds)
        XCTAssertEqual(report.measuredRepetitions, 1)
        XCTAssertEqual(report.requests.count, 1)
    }

    func testRealEndpointReplaysOneWarmupTurnFiveTimesAndExcludesWarmupRecords() async throws {
        let executor = WarmupRecordingScenarioExecutor()
        let runner = IntegrationScenarioRunner(executor: executor)

        let report = try await runner.run(scenario: .realEndpoint, repetitions: 1)

        XCTAssertEqual(executor.requestCounts, [1, 1, 1, 1, 1, 100])
        XCTAssertEqual(report.warmupRepetitions, 5)
        XCTAssertEqual(report.measuredRepetitions, 1)
        XCTAssertEqual(report.requests.count, 100)
        XCTAssertTrue(report.requests.allSatisfy {
            $0.correlationID.hasPrefix("execution-6-request-")
        })
    }

    func testCLIRejectsLiteralSecretAndUnknownFlags() {
        XCTAssertThrowsError(try IntegrationDriverOptions.parse(["--api-key", "secret"]))
        XCTAssertThrowsError(try IntegrationDriverOptions.parse(["--unknown", "x"]))
        XCTAssertThrowsError(try IntegrationDriverOptions.parse([
            "--scenario", "full-stack-fixture",
            "--service-root", "/tmp/repository",
        ]))
    }

    func testPythonServicePathNormalizesToRepositoryRoot() throws {
        let options = try IntegrationDriverOptions.parse([
            "--service-root", "/tmp/repository/python-service",
            "--scenario", "handshake-config",
        ])
        XCTAssertEqual(options.repositoryRoot?.path, "/tmp/repository")
    }

    func testNativeRequestRecordUsesReleaseTimingSchemaKeys() throws {
        let record = NativeRequestRecord(
            correlationID: "request-1",
            lastValidRemoteSampleNanos: 10,
            firstCompleteSpeakableSentenceNanos: 20,
            stageDurationsMilliseconds: ["full_path": 0.000_01],
            providerIDs: ["llm": "fixture"],
            modelIDs: ["llm": "fixture-model"],
            counts: requiredCounts,
            fake: true,
            status: "complete",
            degraded: false,
            fabricatedCitationCount: 0,
            scannerFindingCount: 0
        )
        let object = try XCTUnwrap(
            JSONSerialization.jsonObject(with: JSONEncoder().encode(record)) as? [String: Any]
        )
        XCTAssertEqual(Set(object.keys), Set([
            "correlation_id", "last_valid_remote_sample_nanos",
            "first_complete_speakable_sentence_nanos", "timing_origin",
            "stage_durations_ms", "provider_ids", "model_ids", "counts",
            "fake", "status", "degraded", "fabricated_citation_count",
            "scanner_finding_count",
        ]))
    }

    private var requiredCounts: [String: Int] {
        [
            "citation_integrity_checks": 1,
            "query_embedding_calls": 1,
            "retrieval_generations": 1,
            "stale_ui_updates": 0,
            "external_source_count": 0,
            "evidence_detail_count": 0,
            "rendered_evidence_detail_count": 0,
        ]
    }
}

private final class RecordingScenarioExecutor: IntegrationRequestScenarioExecuting, @unchecked Sendable {
    private(set) var scenarios: [IntegrationScenario] = []
    let measuredRequestsPerExecution = 1
    let reportProviderID: String? = "fixture"

    func execute(_ scenario: IntegrationScenario) async throws -> ScenarioMeasurement {
        scenarios.append(scenario)
        return ScenarioMeasurement(readyMilliseconds: 10, recoveryMilliseconds: 20)
    }

    func execute(
        _ scenario: IntegrationScenario,
        requestCount: Int
    ) async throws -> ScenarioExecutionResult {
        let measurement = try await execute(scenario)
        let requests = scenario == .fullStackFixture
            ? (0..<requestCount).map { index in
                NativeRequestRecord(
                    correlationID: "fixture-\(UUID().uuidString)-\(index)",
                    lastValidRemoteSampleNanos: 10,
                    firstCompleteSpeakableSentenceNanos: 20,
                    stageDurationsMilliseconds: ["full_path": 0.000_01],
                    providerIDs: ["llm": "fixture"],
                    modelIDs: ["llm": "fixture-model"],
                    counts: [
                        "citation_integrity_checks": 1,
                        "query_embedding_calls": 1,
                        "retrieval_generations": 1,
                        "stale_ui_updates": 0,
                        "external_source_count": 0,
                        "evidence_detail_count": 0,
                        "rendered_evidence_detail_count": 0,
                    ],
                    fake: true,
                    status: "complete",
                    degraded: false,
                    fabricatedCitationCount: 0,
                    scannerFindingCount: 0
                )
            }
            : []
        return ScenarioExecutionResult(measurement: measurement, requests: requests)
    }
}

private final class WarmupRecordingScenarioExecutor:
    IntegrationRequestScenarioExecuting,
    @unchecked Sendable
{
    private(set) var requestCounts: [Int] = []
    let measuredRequestsPerExecution = 100
    let reportProviderID: String? = "fixture"

    func execute(_ scenario: IntegrationScenario) async throws -> ScenarioMeasurement {
        try await execute(
            scenario,
            requestCount: measuredRequestsPerExecution
        ).measurement
    }

    func execute(
        _ scenario: IntegrationScenario,
        requestCount: Int
    ) async throws -> ScenarioExecutionResult {
        requestCounts.append(requestCount)
        let execution = requestCounts.count
        let requests = (0..<requestCount).map { index in
            NativeRequestRecord(
                correlationID: "execution-\(execution)-request-\(index)",
                lastValidRemoteSampleNanos: UInt64(index),
                firstCompleteSpeakableSentenceNanos: UInt64(index + 1),
                stageDurationsMilliseconds: ["full_path": 0.000_001],
                providerIDs: ["llm": "fixture"],
                modelIDs: ["llm": "fixture-model"],
                counts: [
                    "citation_integrity_checks": 1,
                    "query_embedding_calls": 1,
                    "retrieval_generations": 1,
                    "stale_ui_updates": 0,
                    "external_source_count": 0,
                    "evidence_detail_count": 0,
                    "rendered_evidence_detail_count": 0,
                ],
                fake: false,
                status: "complete",
                degraded: false,
                fabricatedCitationCount: 0,
                scannerFindingCount: 0
            )
        }
        return ScenarioExecutionResult(
            measurement: ScenarioMeasurement(
                readyMilliseconds: 10,
                recoveryMilliseconds: 20
            ),
            requests: requests
        )
    }
}
