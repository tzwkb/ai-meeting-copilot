import Foundation
import XCTest
import CopilotPlatform
import CopilotSupervisor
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
        XCTAssertEqual(report.launchMode, .sourceDebug)
        XCTAssertEqual(report.runtimeValidationStatus, .provisionalUnvalidated)
        XCTAssertFalse(report.releaseEligible)
    }

    func testRealEndpointRuntimeModeRequiresCompatibleServiceRoot() throws {
        let required = [
            "--scenario", "real-endpoint",
            "--fixture-manifest", "/tmp/fixture.json",
            "--provider-id", "provider-reference",
            "--keychain-service", "keychain-reference",
            "--failure-report", "/tmp/native.failure.json",
        ]
        XCTAssertThrowsError(try IntegrationDriverOptions.parse(
            required + ["--runtime-mode", "source-debug"]
        ))
        XCTAssertThrowsError(try IntegrationDriverOptions.parse(
            required + [
                "--runtime-mode", "bundled-release",
                "--service-root", "/tmp/repository/python-service",
            ]
        ))
#if DEBUG
        let source = try IntegrationDriverOptions.parse(required + [
            "--runtime-mode", "source-debug",
            "--service-root", "/tmp/repository/python-service",
        ])
        XCTAssertEqual(source.runtimeMode, .sourceDebug)
        XCTAssertEqual(source.repositoryRoot?.path, "/tmp/repository")
#else
        XCTAssertThrowsError(try IntegrationDriverOptions.parse(required + [
            "--runtime-mode", "source-debug",
            "--service-root", "/tmp/repository/python-service",
        ]))
#endif
        let bundled = try IntegrationDriverOptions.parse(
            required + ["--runtime-mode", "bundled-release"]
        )
        XCTAssertEqual(bundled.runtimeMode, .bundledRelease)
        XCTAssertNil(bundled.repositoryRoot)
    }

#if DEBUG
    func testSourcePreflightIgnoresReleaseOnlyRuntimeAndInstalledModelState() throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        let profile = root.appendingPathComponent("config/debug-runtime-profile.json")
        let sourceProfile = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .appendingPathComponent("config/debug-runtime-profile.json")
        try FileManager.default.createDirectory(
            at: profile.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        try FileManager.default.createDirectory(
            at: root.appendingPathComponent("python-service", isDirectory: true),
            withIntermediateDirectories: true
        )
        try FileManager.default.copyItem(at: sourceProfile, to: profile)
        defer { try? FileManager.default.removeItem(at: root) }
        let missingApplicationSupport = root.appendingPathComponent(
            "missing-application-support", isDirectory: true
        )

        XCTAssertNoThrow(try RealEndpointRuntimePreflight.validate(
            mode: .sourceDebug,
            repositoryRoot: root,
            applicationSupportRoot: missingApplicationSupport
        ))
        XCTAssertThrowsError(try RealEndpointRuntimePreflight.validate(
            mode: .bundledRelease,
            repositoryRoot: nil,
            applicationSupportRoot: missingApplicationSupport
        ))
    }

    func testSourceWorkspaceUsesOwnedIsolatedModelRoot() throws {
        let applicationSupport = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        let workspace = try DriverRuntimeWorkspace(
            runtimeMode: .sourceDebug,
            applicationSupportRoot: applicationSupport
        )
        let releaseRoot = applicationSupport
            .appendingPathComponent("AI Meeting Copilot/models", isDirectory: true)

        XCTAssertTrue(workspace.ownsModelRoot)
        XCTAssertFalse(workspace.modelRoot.path.hasPrefix(releaseRoot.path + "/"))
        XCTAssertTrue(FileManager.default.fileExists(atPath: workspace.modelRoot.path))
        workspace.remove()
        XCTAssertFalse(FileManager.default.fileExists(atPath: workspace.modelRoot.path))
    }
#endif

    func testCLIRejectsLiteralSecretAndUnknownFlags() {
        XCTAssertThrowsError(try IntegrationDriverOptions.parse(["--api-key", "secret"]))
        XCTAssertThrowsError(try IntegrationDriverOptions.parse(["--unknown", "x"]))
        XCTAssertThrowsError(try IntegrationDriverOptions.parse([
            "--scenario", "full-stack-fixture",
            "--service-root", "/tmp/repository",
        ]))
    }

    func testPythonServicePathNormalizesToRepositoryRootOnlyInDebug() throws {
#if DEBUG
        let options = try IntegrationDriverOptions.parse([
            "--service-root", "/tmp/repository/python-service",
            "--scenario", "handshake-config",
        ])
        XCTAssertEqual(options.repositoryRoot?.path, "/tmp/repository")
#else
        XCTAssertThrowsError(try IntegrationDriverOptions.parse([
            "--service-root", "/tmp/repository/python-service",
            "--scenario", "handshake-config",
        ]))
#endif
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

    func testRuntimeIdentityIsDerivedFromSupervisorEndpoint() throws {
        let source = ServiceEndpoint(
            url: URL(string: "ws://127.0.0.1:43125")!,
            sessionToken: Data(repeating: 1, count: 32),
            launchMode: .source,
            runtimeValidationStatus: .provisionalUnvalidated
        )
        let bundled = ServiceEndpoint(
            url: URL(string: "ws://127.0.0.1:43126")!,
            sessionToken: Data(repeating: 2, count: 32),
            launchMode: .bundled,
            runtimeValidationStatus: .finalValidated
        )

        XCTAssertEqual(
            try IntegrationRuntimeIdentity(endpoint: source),
            IntegrationRuntimeIdentity(
                launchMode: .sourceDebug,
                runtimeValidationStatus: .provisionalUnvalidated,
                releaseEligible: false
            )
        )
        XCTAssertEqual(
            try IntegrationRuntimeIdentity(endpoint: bundled),
            IntegrationRuntimeIdentity(
                launchMode: .bundledRelease,
                runtimeValidationStatus: .finalValidated,
                releaseEligible: true
            )
        )
    }

    func testNativeFailureReportContainsOnlyFixedContentFreeCode() throws {
        let encoded = try JSONEncoder().encode(NativeIntegrationFailureReport(
            error: IntegrationDriverError.realEndpointRuntimeUnavailable
        ))
        let value = try XCTUnwrap(
            JSONSerialization.jsonObject(with: encoded) as? [String: Any]
        )

        XCTAssertEqual(Set(value.keys), Set(["schema_version", "status", "error_code"]))
        XCTAssertEqual(value["schema_version"] as? Int, 1)
        XCTAssertEqual(value["status"] as? String, "failed")
        XCTAssertEqual(value["error_code"] as? String, "real_endpoint_runtime_unavailable")
    }

    func testNativeFailureReportMapsCredentialStoreFailuresToFixedCodes() throws {
        let keychain = NativeIntegrationFailureReport(
            error: CredentialStoreError.keychain(errSecAuthFailed)
        )
        let invalid = NativeIntegrationFailureReport(
            error: CredentialStoreError.invalidResult
        )

        XCTAssertEqual(keychain.errorCode, "credential_store_unavailable")
        XCTAssertEqual(invalid.errorCode, "credential_store_invalid_result")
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
        return ScenarioExecutionResult(
            measurement: measurement,
            requests: requests,
            runtimeIdentity: IntegrationRuntimeIdentity(
                launchMode: .deterministicFixture,
                runtimeValidationStatus: .provisionalUnvalidated,
                releaseEligible: false
            )
        )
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
            requests: requests,
            runtimeIdentity: IntegrationRuntimeIdentity(
                launchMode: .sourceDebug,
                runtimeValidationStatus: .provisionalUnvalidated,
                releaseEligible: false
            )
        )
    }
}
