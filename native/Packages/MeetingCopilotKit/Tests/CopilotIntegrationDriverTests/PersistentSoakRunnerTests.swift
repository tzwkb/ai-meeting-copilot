import Foundation
@testable import CopilotIntegrationDriver
import XCTest

final class PersistentSoakRunnerTests: XCTestCase {
    func testPersistentSoakCallsOneExecutorAndCarriesStableIdentity() async throws {
        let executor = RecordingPersistentSoakExecutor()
        let runner = IntegrationScenarioRunner(executor: executor)

        let report = try await runner.runPersistentSoak(
            durationSeconds: 1,
            sampleIntervalSeconds: 0.25,
            sampleToleranceSeconds: 0.05
        )

        XCTAssertEqual(executor.callCount, 1)
        XCTAssertEqual(report.resourceSamples?.count, 6)
        XCTAssertEqual(report.soakProcessIdentity?.nativeProcessID, 100)
        XCTAssertEqual(report.soakProcessIdentity?.serviceProcessID, 101)
        XCTAssertEqual(report.soakProcessIdentity?.serviceProcessGeneration, 1)
        XCTAssertEqual(report.soakProcessIdentity?.serviceStartCount, 1)
        XCTAssertEqual(report.soakProcessIdentity?.serviceExitAttested, true)
        XCTAssertEqual(report.soakSamplingPlan, SoakSamplingPlan(
            durationSeconds: 1,
            sampleIntervalSeconds: 0.25,
            sampleToleranceSeconds: 0.05
        ))
        XCTAssertEqual(report.soakWorkload, SoakWorkload(
            warmupTurnCount: 5,
            successfulWarmupTurnCount: 5,
            executedTurnCount: 4,
            successfulTurnCount: 4,
            retainedRequestCount: 1
        ))
        let reportObject = try XCTUnwrap(
            JSONSerialization.jsonObject(with: JSONEncoder().encode(report))
                as? [String: Any]
        )
        let workload = try XCTUnwrap(reportObject["soak_workload"] as? [String: Any])
        XCTAssertEqual(
            Set(workload.keys),
            Set([
                "warmup_turn_count", "successful_warmup_turn_count",
                "executed_turn_count", "successful_turn_count",
                "retained_request_count",
            ])
        )
    }

    func testSoakCLIRequiresBothPositiveDurationsAndFullStackScenario() throws {
#if DEBUG
        let base = [
            "--service-root", "/tmp/repository/python-service",
            "--scenario", "full-stack-fixture",
            "--fixture-manifest", "/tmp/fixture.json",
            "--soak-duration-seconds", "1.5",
            "--soak-sample-interval-seconds", "0.25",
            "--soak-sample-tolerance-seconds", "0.05",
        ]
        let options = try IntegrationDriverOptions.parse(base)
        XCTAssertEqual(options.soakDurationSeconds, 1.5)
        XCTAssertEqual(options.soakSampleIntervalSeconds, 0.25)
        XCTAssertEqual(options.soakSampleToleranceSeconds, 0.05)

        XCTAssertThrowsError(try IntegrationDriverOptions.parse(
            Array(base.dropLast(2))
        ))
        XCTAssertThrowsError(try IntegrationDriverOptions.parse(
            base + ["--repetitions", "2"]
        ))
        var wrongScenario = base
        wrongScenario[3] = "handshake-config"
        XCTAssertThrowsError(try IntegrationDriverOptions.parse(wrongScenario))
#endif
    }

    func testSupervisorExecutorImplementsPersistentSoakWithoutShortLivedFallback() throws {
#if DEBUG
        let options = try IntegrationDriverOptions.parse([
            "--service-root", "/tmp/repository/python-service",
            "--scenario", "full-stack-fixture",
            "--fixture-manifest", "/tmp/fixture.json",
            "--soak-duration-seconds", "1",
            "--soak-sample-interval-seconds", "0.25",
            "--soak-sample-tolerance-seconds", "0.05",
        ])

        let executor: any PersistentSoakScenarioExecuting =
            SupervisorScenarioExecutor(options: options)
        XCTAssertEqual(executor.reportProviderID, "scripted-streaming-fake")
#endif
    }

    func testRealPersistentSoakKeepsDriverDiagnosticsBounded() async throws {
#if DEBUG
        var repositoryRoot = URL(fileURLWithPath: #filePath)
        for _ in 0..<6 { repositoryRoot.deleteLastPathComponent() }
        let options = try IntegrationDriverOptions.parse([
            "--service-root",
            repositoryRoot.appendingPathComponent("python-service").path,
            "--scenario", "full-stack-fixture",
            "--fixture-manifest",
            repositoryRoot.appendingPathComponent(
                "benchmarks/fixtures/deterministic/full-stack-manifest.json"
            ).path,
            "--soak-duration-seconds", "1",
            "--soak-sample-interval-seconds", "0.25",
            "--soak-sample-tolerance-seconds", "0.05",
        ])

        let result = try await SupervisorScenarioExecutor(options: options)
            .executePersistentSoak(
                durationSeconds: 1,
                sampleIntervalSeconds: 0.25,
                sampleToleranceSeconds: 0.05
            )

        XCTAssertLessThanOrEqual(result.requests.count, 1)
        XCTAssertGreaterThanOrEqual(result.resourceSamples.count, 5)
        XCTAssertEqual(result.executedTurnCount, result.resourceSamples.count - 2)
        XCTAssertEqual(result.successfulWarmupTurnCount, 5)
        XCTAssertEqual(result.successfulTurnCount, result.executedTurnCount)
        XCTAssertEqual(result.requests.count, 1)
        XCTAssertTrue(SoakTurnAttestation.isSuccessful(result.requests[0]))
        XCTAssertEqual(result.processIdentity.serviceStartCount, 1)
        XCTAssertTrue(result.processIdentity.serviceExitAttested)
        XCTAssertNotEqual(
            result.processIdentity.nativeProcessID,
            result.processIdentity.serviceProcessID
        )
#endif
    }

    func testPersistentSoakRejectsSamplePastTheExplicitTolerance() async throws {
        let executor = RecordingPersistentSoakExecutor(resourceSamples: [
            ResourceSample(
                monotonicNanos: 1,
                nativeRSSMiB: 10,
                serviceRSSMiB: 10,
                queueDepth: 0,
                orphanConnections: 0
            ),
            ResourceSample(
                monotonicNanos: 250_000_001,
                nativeRSSMiB: 10,
                serviceRSSMiB: 10,
                queueDepth: 0,
                orphanConnections: 0
            ),
            ResourceSample(
                monotonicNanos: 550_000_002,
                nativeRSSMiB: 10,
                serviceRSSMiB: 10,
                queueDepth: 0,
                orphanConnections: 0
            ),
            ResourceSample(
                monotonicNanos: 750_000_001,
                nativeRSSMiB: 10,
                serviceRSSMiB: 10,
                queueDepth: 0,
                orphanConnections: 0
            ),
            ResourceSample(
                monotonicNanos: 1_000_000_001,
                nativeRSSMiB: 10,
                serviceRSSMiB: 10,
                queueDepth: 0,
                orphanConnections: 0
            ),
            ResourceSample(
                monotonicNanos: 1_100_000_001,
                nativeRSSMiB: 10,
                serviceRSSMiB: 10,
                queueDepth: 0,
                orphanConnections: 0
            ),
        ])

        do {
            _ = try await IntegrationScenarioRunner(executor: executor).runPersistentSoak(
                durationSeconds: 1,
                sampleIntervalSeconds: 0.25,
                sampleToleranceSeconds: 0.05
            )
            XCTFail("late sampling must fail closed")
        } catch {
            XCTAssertEqual(
                error as? IntegrationDriverError,
                .diagnosticMetadataUnavailable
            )
        }
    }

    func testPersistentSoakRejectsScheduledSampleBeforeAbsoluteTargetWindow() async {
        let executor = RecordingPersistentSoakExecutor(resourceSamples: resourceSamples(
            offsets: [0, 190_000_000, 440_000_000, 690_000_000, 940_000_000, 1_000_000_000]
        ))

        do {
            _ = try await IntegrationScenarioRunner(executor: executor).runPersistentSoak(
                durationSeconds: 1,
                sampleIntervalSeconds: 0.25,
                sampleToleranceSeconds: 0.05
            )
            XCTFail("an early scheduled sample must fail closed")
        } catch {
            XCTAssertEqual(error as? IntegrationDriverError, .diagnosticMetadataUnavailable)
        }
    }

    func testPersistentSoakRejectsClusteredSamplesThatOnlyUseTeardownForCoverage() async {
        let executor = RecordingPersistentSoakExecutor(resourceSamples: resourceSamples(
            offsets: [0, 200_000_000, 400_000_000, 600_000_000, 800_000_000, 1_000_000_000]
        ))

        do {
            _ = try await IntegrationScenarioRunner(executor: executor).runPersistentSoak(
                durationSeconds: 1,
                sampleIntervalSeconds: 0.25,
                sampleToleranceSeconds: 0.05
            )
            XCTFail("clustered samples must not borrow teardown coverage")
        } catch {
            XCTAssertEqual(error as? IntegrationDriverError, .diagnosticMetadataUnavailable)
        }
    }

    func testPersistentSoakRejectsSamplesThatDoNotCoverTheRequestedDuration() async {
        let executor = RecordingPersistentSoakExecutor(resourceSamples: [
            ResourceSample(
                monotonicNanos: 1,
                nativeRSSMiB: 10,
                serviceRSSMiB: 10,
                queueDepth: 0,
                orphanConnections: 0
            ),
            ResourceSample(
                monotonicNanos: 180_000_001,
                nativeRSSMiB: 10,
                serviceRSSMiB: 10,
                queueDepth: 0,
                orphanConnections: 0
            ),
            ResourceSample(
                monotonicNanos: 360_000_001,
                nativeRSSMiB: 10,
                serviceRSSMiB: 10,
                queueDepth: 0,
                orphanConnections: 0
            ),
            ResourceSample(
                monotonicNanos: 540_000_001,
                nativeRSSMiB: 10,
                serviceRSSMiB: 10,
                queueDepth: 0,
                orphanConnections: 0
            ),
            ResourceSample(
                monotonicNanos: 720_000_001,
                nativeRSSMiB: 10,
                serviceRSSMiB: 10,
                queueDepth: 0,
                orphanConnections: 0
            ),
            ResourceSample(
                monotonicNanos: 900_000_001,
                nativeRSSMiB: 10,
                serviceRSSMiB: 10,
                queueDepth: 0,
                orphanConnections: 0
            ),
        ])

        do {
            _ = try await IntegrationScenarioRunner(executor: executor).runPersistentSoak(
                durationSeconds: 1,
                sampleIntervalSeconds: 0.25,
                sampleToleranceSeconds: 0.05
            )
            XCTFail("incomplete duration must fail closed")
        } catch {
            XCTAssertEqual(error as? IntegrationDriverError, .diagnosticMetadataUnavailable)
        }
    }

    func testPersistentSoakRejectsOneMissingScheduledOrProbeSample() async {
        let incomplete = (0...4).map { index in
            ResourceSample(
                monotonicNanos: UInt64(index) * 250_000_000 + 1,
                nativeRSSMiB: 10,
                serviceRSSMiB: 10,
                queueDepth: 0,
                orphanConnections: 0
            )
        }
        let executor = RecordingPersistentSoakExecutor(resourceSamples: incomplete)

        do {
            _ = try await IntegrationScenarioRunner(executor: executor).runPersistentSoak(
                durationSeconds: 1,
                sampleIntervalSeconds: 0.25,
                sampleToleranceSeconds: 0.05
            )
            XCTFail("missing sample must fail closed")
        } catch {
            XCTAssertEqual(error as? IntegrationDriverError, .diagnosticMetadataUnavailable)
        }
    }

    func testPersistentSoakRejectsWorkloadTurnCountThatDoesNotMatchSamples() async {
        let executor = RecordingPersistentSoakExecutor(executedTurnCount: 5)

        do {
            _ = try await IntegrationScenarioRunner(executor: executor).runPersistentSoak(
                durationSeconds: 1,
                sampleIntervalSeconds: 0.25,
                sampleToleranceSeconds: 0.05
            )
            XCTFail("workload/sample mismatch must fail closed")
        } catch {
            XCTAssertEqual(error as? IntegrationDriverError, .diagnosticMetadataUnavailable)
        }
    }

    func testPersistentSoakRejectsUnsuccessfulWorkloadOrRetainedRequest() async {
        let failedRecord = requestRecord(status: "failed", degraded: true)
        for executor in [
            RecordingPersistentSoakExecutor(successfulTurnCount: 3),
            RecordingPersistentSoakExecutor(requests: [failedRecord]),
        ] {
            do {
                _ = try await IntegrationScenarioRunner(executor: executor).runPersistentSoak(
                    durationSeconds: 1,
                    sampleIntervalSeconds: 0.25,
                    sampleToleranceSeconds: 0.05
                )
                XCTFail("unsuccessful workload must fail closed")
            } catch {
                XCTAssertEqual(error as? IntegrationDriverError, .scenarioInvariantViolation)
            }
        }
    }

    func testPersistentSoakRejectsUnattestedOrAliasedServiceProcess() async {
        for identity in [
            SoakProcessIdentity(
                nativeProcessID: 100,
                serviceProcessID: 101,
                serviceProcessGeneration: 1,
                serviceStartCount: 1,
                serviceExitAttested: false
            ),
            SoakProcessIdentity(
                nativeProcessID: 100,
                serviceProcessID: 100,
                serviceProcessGeneration: 1,
                serviceStartCount: 1,
                serviceExitAttested: true
            ),
        ] {
            do {
                _ = try await IntegrationScenarioRunner(
                    executor: RecordingPersistentSoakExecutor(processIdentity: identity)
                ).runPersistentSoak(
                    durationSeconds: 1,
                    sampleIntervalSeconds: 0.25,
                    sampleToleranceSeconds: 0.05
                )
                XCTFail("unattested or aliased service process must fail closed")
            } catch {
                XCTAssertEqual(error as? IntegrationDriverError, .scenarioInvariantViolation)
            }
        }
    }

    func testSoakTurnAttestationRejectsEveryFailureClass() {
        XCTAssertTrue(SoakTurnAttestation.isSuccessful(requestRecord()))
        let failures = [
            requestRecord(status: "failed"),
            requestRecord(degraded: true),
            requestRecord(fabricatedCitationCount: 1),
            requestRecord(scannerFindingCount: 1),
            requestRecord(counts: ["stale_ui_updates": 1]),
            requestRecord(counts: ["error_events": 1]),
            requestRecord(counts: ["degraded_events": 1]),
            requestRecord(counts: ["empty_final_events": 1]),
            requestRecord(counts: ["timeout_events": 1]),
            requestRecord(counts: ["citation_evidence_mismatches": 1]),
            requestRecord(counts: ["final_evidence_status_mismatches": 1]),
            requestRecord(counts: ["final_no_evidence_expectation_mismatches": 1]),
        ]
        XCTAssertTrue(failures.allSatisfy { !SoakTurnAttestation.isSuccessful($0) })
    }

    func testResourceProbeClosesAfterSnapshotFailure() async {
        let probe = ProbeCloseSpy()

        do {
            _ = try await ResourceProbeLifecycle.run(probe: probe) {
                throw IntegrationDriverError.diagnosticMetadataUnavailable
            } as Int
            XCTFail("snapshot failure must propagate")
        } catch {
            XCTAssertEqual(error as? IntegrationDriverError, .diagnosticMetadataUnavailable)
        }
        let closeCount = await probe.closeCount
        XCTAssertEqual(closeCount, 1)
    }

    func testResourceProbeClosesWhenCancelled() async {
        let probe = ProbeCloseSpy()

        do {
            _ = try await ResourceProbeLifecycle.run(probe: probe) {
                throw CancellationError()
            } as Int
            XCTFail("cancellation must propagate")
        } catch {
            XCTAssertTrue(error is CancellationError)
        }
        let closeCount = await probe.closeCount
        XCTAssertEqual(closeCount, 1)
    }

    func testResourceProbeBarrierIDsAreUniqueAndProtocolBounded() {
        let first = ResourceProbeLifecycle.makeBarrierID()
        let second = ResourceProbeLifecycle.makeBarrierID()

        XCTAssertNotEqual(first, second)
        XCTAssertFalse(first.isEmpty)
        XCTAssertLessThanOrEqual(first.count, 64)
        XCTAssertTrue(first.hasPrefix("close-"))
    }
}

private actor ProbeCloseSpy: ResourceProbeClosing {
    private(set) var closeCount = 0

    func close() async {
        closeCount += 1
    }
}

private final class RecordingPersistentSoakExecutor:
    PersistentSoakScenarioExecuting,
    @unchecked Sendable
{
    private(set) var callCount = 0
    private let resourceSamples: [ResourceSample]
    private let executedTurnCount: Int
    private let successfulWarmupTurnCount: Int
    private let successfulTurnCount: Int
    private let requests: [NativeRequestRecord]
    private let processIdentity: SoakProcessIdentity
    let measuredRequestsPerExecution = 1
    let reportProviderID: String? = "fixture"

    init(
        resourceSamples: [ResourceSample]? = nil,
        executedTurnCount: Int = 4,
        successfulWarmupTurnCount: Int = 5,
        successfulTurnCount: Int = 4,
        requests: [NativeRequestRecord] = [requestRecord()],
        processIdentity: SoakProcessIdentity = SoakProcessIdentity(
            nativeProcessID: 100,
            serviceProcessID: 101,
            serviceProcessGeneration: 1,
            serviceStartCount: 1,
            serviceExitAttested: true
        )
    ) {
        self.executedTurnCount = executedTurnCount
        self.successfulWarmupTurnCount = successfulWarmupTurnCount
        self.successfulTurnCount = successfulTurnCount
        self.requests = requests
        self.processIdentity = processIdentity
        self.resourceSamples = resourceSamples ?? [
            ResourceSample(
                monotonicNanos: 1,
                nativeRSSMiB: 10,
                serviceRSSMiB: 10,
                queueDepth: 1,
                orphanConnections: 0
            ),
            ResourceSample(
                monotonicNanos: 250_000_001,
                nativeRSSMiB: 10,
                serviceRSSMiB: 10,
                queueDepth: 0,
                orphanConnections: 0
            ),
            ResourceSample(
                monotonicNanos: 500_000_001,
                nativeRSSMiB: 10,
                serviceRSSMiB: 10,
                queueDepth: 0,
                orphanConnections: 0
            ),
            ResourceSample(
                monotonicNanos: 750_000_001,
                nativeRSSMiB: 10,
                serviceRSSMiB: 10,
                queueDepth: 0,
                orphanConnections: 0
            ),
            ResourceSample(
                monotonicNanos: 1_000_000_001,
                nativeRSSMiB: 10,
                serviceRSSMiB: 10,
                queueDepth: 0,
                orphanConnections: 0
            ),
            ResourceSample(
                monotonicNanos: 1_100_000_001,
                nativeRSSMiB: 10,
                serviceRSSMiB: 10,
                queueDepth: 0,
                orphanConnections: 0
            ),
        ]
    }

    func execute(_ scenario: IntegrationScenario) async throws -> ScenarioMeasurement {
        try await execute(scenario, requestCount: 1).measurement
    }

    func execute(
        _ scenario: IntegrationScenario,
        requestCount: Int
    ) async throws -> ScenarioExecutionResult {
        fatalError("Persistent soak must not use short-lived execution")
    }

    func executePersistentSoak(
        durationSeconds: Double,
        sampleIntervalSeconds: Double,
        sampleToleranceSeconds: Double
    ) async throws -> PersistentSoakExecutionResult {
        callCount += 1
        return PersistentSoakExecutionResult(
            measurement: ScenarioMeasurement(
                readyMilliseconds: 1,
                recoveryMilliseconds: 1
            ),
            requests: requests,
            runtimeIdentity: IntegrationRuntimeIdentity(
                launchMode: .deterministicFixture,
                runtimeValidationStatus: .provisionalUnvalidated,
                releaseEligible: false
            ),
            successfulWarmupTurnCount: successfulWarmupTurnCount,
            executedTurnCount: executedTurnCount,
            successfulTurnCount: successfulTurnCount,
            resourceSamples: resourceSamples,
            processIdentity: processIdentity
        )
    }
}

private func requestRecord(
    status: String = "complete",
    degraded: Bool = false,
    fabricatedCitationCount: Int = 0,
    scannerFindingCount: Int = 0,
    counts overrides: [String: Int] = [:]
) -> NativeRequestRecord {
    var counts = [
        "citation_integrity_checks": 1,
        "query_embedding_calls": 1,
        "retrieval_generations": 1,
        "remote_final_correlation_checks": 1,
        "generation_final_events": 1,
        "initial_final_events": 1,
        "quality_refinement_events": 0,
        "complete_sentence_audits": 1,
        "initial_llm_attempts": 1,
        "initial_llm_successes": 1,
        "quality_llm_attempts": 0,
        "quality_llm_successes": 0,
        "stale_ui_updates": 0,
        "error_events": 0,
        "degraded_events": 0,
        "empty_final_events": 0,
        "timeout_events": 0,
        "citation_evidence_mismatches": 0,
        "fabricated_citation_findings": 0,
        "no_evidence_expectation_mismatches": 0,
        "provisional_evidence_status_mismatches": 0,
        "final_evidence_status_mismatches": 0,
        "provisional_no_evidence_expectation_mismatches": 0,
        "final_no_evidence_expectation_mismatches": 0,
        "provisional_degraded": 0,
        "final_degraded": 0,
        "service_degraded_at_start": 0,
        "scanner_verification_missing": 0,
    ]
    counts.merge(overrides) { _, new in new }
    return NativeRequestRecord(
        correlationID: "soak-request",
        lastValidRemoteSampleNanos: 1,
        firstCompleteSpeakableSentenceNanos: 2,
        stageDurationsMilliseconds: ["full_path": 0.001],
        providerIDs: ["llm": "fixture"],
        modelIDs: ["llm": "fixture"],
        counts: counts,
        fake: true,
        status: status,
        degraded: degraded,
        fabricatedCitationCount: fabricatedCitationCount,
        scannerFindingCount: scannerFindingCount
    )
}

private func resourceSamples(offsets: [UInt64]) -> [ResourceSample] {
    offsets.map { offset in
        ResourceSample(
            monotonicNanos: offset + 1,
            nativeRSSMiB: 10,
            serviceRSSMiB: 10,
            queueDepth: 0,
            orphanConnections: 0
        )
    }
}
