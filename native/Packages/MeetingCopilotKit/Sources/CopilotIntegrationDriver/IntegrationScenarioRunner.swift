import CopilotAudio
import CopilotCore
import CopilotFeature
import CopilotIPC
import CopilotPlatform
import CopilotSupervisor
import CryptoKit
import Darwin
import Dispatch
import Foundation

public enum IntegrationScenario: String, CaseIterable, Codable, Sendable {
    case handshakeConfig = "handshake-config"
    case restartResume = "restart-resume"
    case backpressureOverflowReset = "backpressure-overflow-reset"
    case fullStackFixture = "full-stack-fixture"
    case realEndpoint = "real-endpoint"
    case allDeterministic = "all-deterministic"

    public var expanded: [IntegrationScenario] {
        guard self == .allDeterministic else { return [self] }
        return [.handshakeConfig, .restartResume, .backpressureOverflowReset, .fullStackFixture]
    }
}

public enum RealEndpointRuntimeMode: String, Codable, Sendable, Equatable {
    case sourceDebug = "source-debug"
    case bundledRelease = "bundled-release"
}

public enum CredentialSource: String, Sendable, Equatable {
    case keychain
    case localFile = "local_file"
}

public enum IntegrationLaunchMode: String, Codable, Sendable, Equatable {
    case deterministicFixture = "deterministic_fixture"
    case sourceDebug = "source_debug"
    case bundledRelease = "bundled_release"
}

public struct IntegrationRuntimeIdentity: Codable, Sendable, Equatable {
    public let launchMode: IntegrationLaunchMode
    public let runtimeValidationStatus: RuntimeValidationStatus
    public let releaseEligible: Bool

    public init(
        launchMode: IntegrationLaunchMode,
        runtimeValidationStatus: RuntimeValidationStatus,
        releaseEligible: Bool
    ) {
        self.launchMode = launchMode
        self.runtimeValidationStatus = runtimeValidationStatus
        self.releaseEligible = releaseEligible
    }

    init(endpoint: ServiceEndpoint) throws {
        switch (endpoint.launchMode, endpoint.runtimeValidationStatus) {
        case (.source, .provisionalUnvalidated):
            self.init(
                launchMode: .sourceDebug,
                runtimeValidationStatus: endpoint.runtimeValidationStatus,
                releaseEligible: false
            )
        case (.bundled, .finalValidated):
            self.init(
                launchMode: .bundledRelease,
                runtimeValidationStatus: endpoint.runtimeValidationStatus,
                releaseEligible: true
            )
        case (.sourceFixture, .provisionalUnvalidated):
            self.init(
                launchMode: .deterministicFixture,
                runtimeValidationStatus: endpoint.runtimeValidationStatus,
                releaseEligible: false
            )
        default:
            throw IntegrationDriverError.scenarioInvariantViolation
        }
    }
}

public struct ScenarioMeasurement: Codable, Equatable, Sendable {
    public let readyMilliseconds: Double
    public let recoveryMilliseconds: Double

    public init(readyMilliseconds: Double, recoveryMilliseconds: Double) {
        self.readyMilliseconds = readyMilliseconds
        self.recoveryMilliseconds = recoveryMilliseconds
    }
}

public protocol IntegrationScenarioExecuting: Sendable {
    func execute(_ scenario: IntegrationScenario) async throws -> ScenarioMeasurement
}

public struct NativeRequestRecord: Codable, Equatable, Sendable {
    public let correlationID: String
    public let lastValidRemoteSampleNanos: UInt64
    public let firstCompleteSpeakableSentenceNanos: UInt64
    public let timingOrigin: String
    public let stageDurationsMilliseconds: [String: Double]
    public let providerIDs: [String: String]
    public let modelIDs: [String: String]
    public let counts: [String: Int]
    public let fake: Bool
    public let status: String
    public let degraded: Bool
    public let fabricatedCitationCount: Int
    public let scannerFindingCount: Int
    public let retrievalQuerySHA256: String?
    public let retrievalSnapshotSHA256: String?
    public let retrievalDenseTopScore: Double?
    public let retrievalSparseTopScore: Double?
    public let retrievalGatePassed: Bool?

    public init(
        correlationID: String,
        lastValidRemoteSampleNanos: UInt64,
        firstCompleteSpeakableSentenceNanos: UInt64,
        stageDurationsMilliseconds: [String: Double],
        providerIDs: [String: String],
        modelIDs: [String: String],
        counts: [String: Int],
        fake: Bool,
        status: String,
        degraded: Bool,
        fabricatedCitationCount: Int,
        scannerFindingCount: Int,
        retrievalQuerySHA256: String? = nil,
        retrievalSnapshotSHA256: String? = nil,
        retrievalDenseTopScore: Double? = nil,
        retrievalSparseTopScore: Double? = nil,
        retrievalGatePassed: Bool? = nil
    ) {
        precondition(!correlationID.isEmpty && correlationID.count <= 128)
        precondition(firstCompleteSpeakableSentenceNanos >= lastValidRemoteSampleNanos)
        precondition(["complete", "failed", "cancelled"].contains(status))
        precondition(
            retrievalQuerySHA256 == nil
                || retrievalQuerySHA256?.range(
                    of: "^[0-9a-f]{64}$", options: .regularExpression
                ) != nil
        )
        precondition(
            retrievalSnapshotSHA256 == nil
                || retrievalSnapshotSHA256?.range(
                    of: "^[0-9a-f]{64}$", options: .regularExpression
                ) != nil
        )
        precondition(retrievalDenseTopScore?.isFinite ?? true)
        precondition(retrievalSparseTopScore?.isFinite ?? true)
        self.correlationID = correlationID
        self.lastValidRemoteSampleNanos = lastValidRemoteSampleNanos
        self.firstCompleteSpeakableSentenceNanos = firstCompleteSpeakableSentenceNanos
        timingOrigin = "swift_native"
        self.stageDurationsMilliseconds = stageDurationsMilliseconds
        self.providerIDs = providerIDs
        self.modelIDs = modelIDs
        self.counts = counts
        self.fake = fake
        self.status = status
        self.degraded = degraded
        self.fabricatedCitationCount = fabricatedCitationCount
        self.scannerFindingCount = scannerFindingCount
        self.retrievalQuerySHA256 = retrievalQuerySHA256
        self.retrievalSnapshotSHA256 = retrievalSnapshotSHA256
        self.retrievalDenseTopScore = retrievalDenseTopScore
        self.retrievalSparseTopScore = retrievalSparseTopScore
        self.retrievalGatePassed = retrievalGatePassed
    }

    enum CodingKeys: String, CodingKey {
        case correlationID = "correlation_id"
        case lastValidRemoteSampleNanos = "last_valid_remote_sample_nanos"
        case firstCompleteSpeakableSentenceNanos = "first_complete_speakable_sentence_nanos"
        case timingOrigin = "timing_origin"
        case stageDurationsMilliseconds = "stage_durations_ms"
        case providerIDs = "provider_ids"
        case modelIDs = "model_ids"
        case counts, fake, status, degraded
        case fabricatedCitationCount = "fabricated_citation_count"
        case scannerFindingCount = "scanner_finding_count"
        case retrievalQuerySHA256 = "retrieval_query_sha256"
        case retrievalSnapshotSHA256 = "retrieval_snapshot_sha256"
        case retrievalDenseTopScore = "retrieval_dense_top_score"
        case retrievalSparseTopScore = "retrieval_sparse_top_score"
        case retrievalGatePassed = "retrieval_gate_passed"
    }
}

public struct ScenarioExecutionResult: Sendable, Equatable {
    public let measurement: ScenarioMeasurement
    public let requests: [NativeRequestRecord]
    public let runtimeIdentity: IntegrationRuntimeIdentity
    public let protocolAnomalyCounts: [String: Int]

    public init(
        measurement: ScenarioMeasurement,
        requests: [NativeRequestRecord],
        runtimeIdentity: IntegrationRuntimeIdentity
    ) {
        self.init(
            measurement: measurement,
            requests: requests,
            runtimeIdentity: runtimeIdentity,
            protocolAnomalyCounts: ProtocolAnomalyDiagnostics.zero
        )
    }

    init(
        measurement: ScenarioMeasurement,
        requests: [NativeRequestRecord],
        runtimeIdentity: IntegrationRuntimeIdentity,
        protocolAnomalyCounts: [String: Int]
    ) {
        precondition(ProtocolAnomalyDiagnostics.isValid(protocolAnomalyCounts))
        self.measurement = measurement
        self.requests = requests
        self.runtimeIdentity = runtimeIdentity
        self.protocolAnomalyCounts = protocolAnomalyCounts
    }
}

enum ProtocolAnomalyDiagnostics {
    static let keys: Set<String> = [
        "duplicate_suggestion_final",
        "late_suggestion_final",
        "orphan_suggestion_final",
        "incomplete_suggestion_final",
    ]
    static let zero = Dictionary(uniqueKeysWithValues: keys.map { ($0, 0) })

    static func isValid(_ value: [String: Int]) -> Bool {
        Set(value.keys) == keys && value.values.allSatisfy { $0 >= 0 }
    }

    static func add(
        _ left: [String: Int],
        _ right: [String: Int]
    ) -> [String: Int]? {
        guard isValid(left), isValid(right) else { return nil }
        var result = left
        for key in keys {
            let (value, overflow) = left[key, default: 0].addingReportingOverflow(
                right[key, default: 0]
            )
            guard !overflow else { return nil }
            result[key] = value
        }
        return result
    }
}

public protocol IntegrationRequestScenarioExecuting: IntegrationScenarioExecuting {
    var measuredRequestsPerExecution: Int { get }
    var reportProviderID: String? { get }
    var reportFixtureManifestSHA256: String? { get }
    var reportRunNonce: String? { get }
    func execute(
        _ scenario: IntegrationScenario,
        requestCount: Int
    ) async throws -> ScenarioExecutionResult
}

public extension IntegrationRequestScenarioExecuting {
    var reportFixtureManifestSHA256: String? { nil }
    var reportRunNonce: String? { nil }
}

public struct SoakProcessIdentity: Codable, Equatable, Sendable {
    public let nativeProcessID: Int32
    public let serviceProcessID: Int32
    public let serviceProcessGeneration: UInt64
    public let serviceStartCount: Int
    public let serviceExitAttested: Bool

    public init(
        nativeProcessID: Int32,
        serviceProcessID: Int32,
        serviceProcessGeneration: UInt64,
        serviceStartCount: Int,
        serviceExitAttested: Bool
    ) {
        self.nativeProcessID = nativeProcessID
        self.serviceProcessID = serviceProcessID
        self.serviceProcessGeneration = serviceProcessGeneration
        self.serviceStartCount = serviceStartCount
        self.serviceExitAttested = serviceExitAttested
    }

    enum CodingKeys: String, CodingKey {
        case nativeProcessID = "native_process_id"
        case serviceProcessID = "service_process_id"
        case serviceProcessGeneration = "service_process_generation"
        case serviceStartCount = "service_start_count"
        case serviceExitAttested = "service_exit_attested"
    }
}

public struct SoakSamplingPlan: Codable, Equatable, Sendable {
    public let durationSeconds: Double
    public let sampleIntervalSeconds: Double
    public let sampleToleranceSeconds: Double

    public init(
        durationSeconds: Double,
        sampleIntervalSeconds: Double,
        sampleToleranceSeconds: Double
    ) {
        self.durationSeconds = durationSeconds
        self.sampleIntervalSeconds = sampleIntervalSeconds
        self.sampleToleranceSeconds = sampleToleranceSeconds
    }

    enum CodingKeys: String, CodingKey {
        case durationSeconds = "duration_seconds"
        case sampleIntervalSeconds = "sample_interval_seconds"
        case sampleToleranceSeconds = "sample_tolerance_seconds"
    }
}

public struct SoakWorkload: Codable, Equatable, Sendable {
    public let warmupTurnCount: Int
    public let successfulWarmupTurnCount: Int
    public let executedTurnCount: Int
    public let successfulTurnCount: Int
    public let retainedRequestCount: Int

    public init(
        warmupTurnCount: Int,
        successfulWarmupTurnCount: Int,
        executedTurnCount: Int,
        successfulTurnCount: Int,
        retainedRequestCount: Int
    ) {
        precondition(warmupTurnCount >= 0)
        precondition(successfulWarmupTurnCount >= 0)
        precondition(executedTurnCount >= 0)
        precondition(successfulTurnCount >= 0)
        precondition(retainedRequestCount >= 0)
        self.warmupTurnCount = warmupTurnCount
        self.successfulWarmupTurnCount = successfulWarmupTurnCount
        self.executedTurnCount = executedTurnCount
        self.successfulTurnCount = successfulTurnCount
        self.retainedRequestCount = retainedRequestCount
    }

    enum CodingKeys: String, CodingKey {
        case warmupTurnCount = "warmup_turn_count"
        case successfulWarmupTurnCount = "successful_warmup_turn_count"
        case executedTurnCount = "executed_turn_count"
        case successfulTurnCount = "successful_turn_count"
        case retainedRequestCount = "retained_request_count"
    }

    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let warmupTurnCount = try container.decode(Int.self, forKey: .warmupTurnCount)
        let successfulWarmupTurnCount = try container.decode(
            Int.self,
            forKey: .successfulWarmupTurnCount
        )
        let executedTurnCount = try container.decode(Int.self, forKey: .executedTurnCount)
        let successfulTurnCount = try container.decode(
            Int.self,
            forKey: .successfulTurnCount
        )
        let retainedRequestCount = try container.decode(Int.self, forKey: .retainedRequestCount)
        guard warmupTurnCount >= 0,
              successfulWarmupTurnCount >= 0,
              executedTurnCount >= 0,
              successfulTurnCount >= 0,
              retainedRequestCount >= 0 else {
            throw DecodingError.dataCorrupted(
                .init(
                    codingPath: decoder.codingPath,
                    debugDescription: "soak workload counts must be non-negative"
                )
            )
        }
        self.init(
            warmupTurnCount: warmupTurnCount,
            successfulWarmupTurnCount: successfulWarmupTurnCount,
            executedTurnCount: executedTurnCount,
            successfulTurnCount: successfulTurnCount,
            retainedRequestCount: retainedRequestCount
        )
    }
}

public struct PersistentSoakExecutionResult: Sendable, Equatable {
    public let measurement: ScenarioMeasurement
    public let requests: [NativeRequestRecord]
    public let runtimeIdentity: IntegrationRuntimeIdentity
    public let successfulWarmupTurnCount: Int
    public let executedTurnCount: Int
    public let successfulTurnCount: Int
    public let resourceSamples: [ResourceSample]
    public let processIdentity: SoakProcessIdentity

    public init(
        measurement: ScenarioMeasurement,
        requests: [NativeRequestRecord],
        runtimeIdentity: IntegrationRuntimeIdentity,
        successfulWarmupTurnCount: Int,
        executedTurnCount: Int,
        successfulTurnCount: Int,
        resourceSamples: [ResourceSample],
        processIdentity: SoakProcessIdentity
    ) {
        self.measurement = measurement
        self.requests = requests
        self.runtimeIdentity = runtimeIdentity
        self.successfulWarmupTurnCount = successfulWarmupTurnCount
        self.executedTurnCount = executedTurnCount
        self.successfulTurnCount = successfulTurnCount
        self.resourceSamples = resourceSamples
        self.processIdentity = processIdentity
    }
}

enum SoakTurnAttestation {
    private static let forbiddenCounts: Set<String> = [
        "citation_evidence_mismatches",
        "degraded_events",
        "empty_final_events",
        "error_events",
        "fabricated_citation_findings",
        "final_degraded",
        "final_evidence_status_mismatches",
        "final_fabricated_citation_findings",
        "final_no_evidence_expectation_mismatches",
        "no_evidence_expectation_mismatches",
        "provisional_degraded",
        "provisional_evidence_status_mismatches",
        "provisional_fabricated_citation_findings",
        "provisional_no_evidence_expectation_mismatches",
        "scanner_verification_missing",
        "service_degraded_at_start",
        "stale_ui_updates",
        "timeout_events",
    ]

    static func isSuccessful(_ record: NativeRequestRecord) -> Bool {
        record.fake
            && record.status == "complete"
            && !record.degraded
            && record.fabricatedCitationCount == 0
            && record.scannerFindingCount == 0
            && record.counts["citation_integrity_checks"] == 1
            && record.counts["query_embedding_calls"] == 1
            && record.counts["retrieval_generations"] == 1
            && record.counts["remote_final_correlation_checks"] == 1
            && record.counts["generation_final_events"] == 1
            && record.counts["initial_final_events"] == 1
            && record.counts["quality_refinement_events"] == 0
            && record.counts["complete_sentence_audits"] == 1
            && record.counts["initial_llm_attempts"] == 1
            && record.counts["initial_llm_successes"] == 1
            && record.counts["quality_llm_attempts"] == 0
            && record.counts["quality_llm_successes"] == 0
            && forbiddenCounts.allSatisfy { record.counts[$0, default: 0] == 0 }
    }
}

public protocol PersistentSoakScenarioExecuting: IntegrationRequestScenarioExecuting {
    func executePersistentSoak(
        durationSeconds: Double,
        sampleIntervalSeconds: Double,
        sampleToleranceSeconds: Double
    ) async throws -> PersistentSoakExecutionResult
}

public protocol ResourceProbeClosing: Sendable {
    func close() async
}

extension WebSocketIPCClient: ResourceProbeClosing {}

public enum ResourceProbeLifecycle {
    public static func makeBarrierID() -> String {
        "close-\(UUID().uuidString.lowercased())"
    }

    public static func run<Output>(
        probe: any ResourceProbeClosing,
        operation: () async throws -> Output
    ) async throws -> Output {
        do {
            let output = try await operation()
            await probe.close()
            return output
        } catch {
            await probe.close()
            throw error
        }
    }
}

public struct IntegrationReport: Codable, Equatable, Sendable {
    public let providerID: String
    public let fixtureManifestSHA256: String?
    public let runNonce: String?
    public let fake: Bool
    public let timingOrigin: String
    public let launchMode: IntegrationLaunchMode
    public let runtimeValidationStatus: RuntimeValidationStatus
    public let releaseEligible: Bool
    public let turnCount: Int
    public let scenarios: [IntegrationScenario]
    public let warmupRepetitions: Int
    public let measuredRepetitions: Int
    public let measurements: [ScenarioMeasurement]
    public let readyP95Milliseconds: Double?
    public let recoveryP95Milliseconds: Double?
    public let requests: [NativeRequestRecord]
    public let protocolAnomalyCounts: [String: Int]
    public let resourceSamples: [ResourceSample]?
    public let soakSamplingPlan: SoakSamplingPlan?
    public let soakProcessIdentity: SoakProcessIdentity?
    public let soakWorkload: SoakWorkload?

    enum CodingKeys: String, CodingKey {
        case providerID = "provider_id"
        case fixtureManifestSHA256 = "fixture_manifest_sha256"
        case runNonce = "run_nonce"
        case fake
        case timingOrigin = "timing_origin"
        case launchMode = "launch_mode"
        case runtimeValidationStatus = "runtime_validation_status"
        case releaseEligible = "release_eligible"
        case turnCount = "turn_count"
        case scenarios
        case warmupRepetitions = "warmup_repetitions"
        case measuredRepetitions = "measured_repetitions"
        case measurements
        case readyP95Milliseconds = "ready_p95_milliseconds"
        case recoveryP95Milliseconds = "recovery_p95_milliseconds"
        case requests
        case protocolAnomalyCounts = "protocol_anomaly_counts"
        case resourceSamples = "resource_samples"
        case soakSamplingPlan = "soak_sampling_plan"
        case soakProcessIdentity = "soak_process_identity"
        case soakWorkload = "soak_workload"
    }

    public func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(providerID, forKey: .providerID)
        try container.encodeIfPresent(
            fixtureManifestSHA256,
            forKey: .fixtureManifestSHA256
        )
        try container.encodeIfPresent(runNonce, forKey: .runNonce)
        try container.encode(fake, forKey: .fake)
        try container.encode(timingOrigin, forKey: .timingOrigin)
        try container.encode(launchMode, forKey: .launchMode)
        try container.encode(runtimeValidationStatus, forKey: .runtimeValidationStatus)
        try container.encode(releaseEligible, forKey: .releaseEligible)
        try container.encode(turnCount, forKey: .turnCount)
        try container.encode(scenarios, forKey: .scenarios)
        try container.encode(warmupRepetitions, forKey: .warmupRepetitions)
        try container.encode(measuredRepetitions, forKey: .measuredRepetitions)
        try container.encode(measurements, forKey: .measurements)
        if let readyP95Milliseconds {
            try container.encode(readyP95Milliseconds, forKey: .readyP95Milliseconds)
        } else {
            try container.encodeNil(forKey: .readyP95Milliseconds)
        }
        if let recoveryP95Milliseconds {
            try container.encode(recoveryP95Milliseconds, forKey: .recoveryP95Milliseconds)
        } else {
            try container.encodeNil(forKey: .recoveryP95Milliseconds)
        }
        try container.encode(requests, forKey: .requests)
        try container.encode(protocolAnomalyCounts, forKey: .protocolAnomalyCounts)
        try container.encodeIfPresent(resourceSamples, forKey: .resourceSamples)
        try container.encodeIfPresent(soakSamplingPlan, forKey: .soakSamplingPlan)
        try container.encodeIfPresent(soakProcessIdentity, forKey: .soakProcessIdentity)
        try container.encodeIfPresent(soakWorkload, forKey: .soakWorkload)
    }
}

public final class IntegrationScenarioRunner: Sendable {
    private let executor: any IntegrationScenarioExecuting

    public init(executor: any IntegrationScenarioExecuting) {
        self.executor = executor
    }

    public func run(
        scenario: IntegrationScenario,
        repetitions: Int
    ) async throws -> IntegrationReport {
        guard repetitions > 0 else { throw IntegrationDriverError.invalidArguments }
        let scenarios = scenario.expanded
        guard let requestExecutor = executor as? any IntegrationRequestScenarioExecuting,
              let reportProviderID = requestExecutor.reportProviderID,
              !reportProviderID.isEmpty else {
            throw IntegrationDriverError.diagnosticMetadataUnavailable
        }
        let runNonce: String?
        if scenario == .realEndpoint {
            guard Self.isValidRunNonce(requestExecutor.reportRunNonce) else {
                throw IntegrationDriverError.diagnosticMetadataUnavailable
            }
            runNonce = requestExecutor.reportRunNonce
        } else {
            runNonce = nil
        }
        for selected in scenarios {
            for _ in 0..<5 {
                _ = try await requestExecutor.execute(selected, requestCount: 1)
            }
        }
        var measurements: [ScenarioMeasurement] = []
        var requests: [NativeRequestRecord] = []
        var protocolAnomalyCounts = ProtocolAnomalyDiagnostics.zero
        var runtimeIdentity: IntegrationRuntimeIdentity?
        for _ in 0..<repetitions {
            for selected in scenarios {
                let result = try await requestExecutor.execute(
                    selected,
                    requestCount: requestExecutor.measuredRequestsPerExecution
                )
                measurements.append(result.measurement)
                requests.append(contentsOf: result.requests)
                guard let aggregated = ProtocolAnomalyDiagnostics.add(
                    protocolAnomalyCounts,
                    result.protocolAnomalyCounts
                ) else {
                    throw IntegrationDriverError.diagnosticMetadataUnavailable
                }
                protocolAnomalyCounts = aggregated
                if let current = runtimeIdentity, current != result.runtimeIdentity {
                    throw IntegrationDriverError.scenarioInvariantViolation
                }
                runtimeIdentity = result.runtimeIdentity
            }
        }
        guard let runtimeIdentity else {
            throw IntegrationDriverError.diagnosticMetadataUnavailable
        }
        let readyP95 = repetitions >= 30
            ? percentile95(measurements.map(\.readyMilliseconds)) : nil
        let recoveryP95 = repetitions >= 30
            ? percentile95(measurements.map(\.recoveryMilliseconds)) : nil
        if let readyP95, readyP95 > 3_000 {
            throw IntegrationDriverError.performanceThresholdExceeded
        }
        if let recoveryP95, recoveryP95 > 10_000 {
            throw IntegrationDriverError.performanceThresholdExceeded
        }
        return IntegrationReport(
            providerID: reportProviderID,
            fixtureManifestSHA256: requestExecutor.reportFixtureManifestSHA256,
            runNonce: runNonce,
            fake: scenario != .realEndpoint,
            timingOrigin: "swift_native",
            launchMode: runtimeIdentity.launchMode,
            runtimeValidationStatus: runtimeIdentity.runtimeValidationStatus,
            releaseEligible: runtimeIdentity.releaseEligible,
            turnCount: requests.count,
            scenarios: scenarios,
            warmupRepetitions: 5,
            measuredRepetitions: repetitions,
            measurements: measurements,
            readyP95Milliseconds: readyP95,
            recoveryP95Milliseconds: recoveryP95,
            requests: requests,
            protocolAnomalyCounts: protocolAnomalyCounts,
            resourceSamples: nil,
            soakSamplingPlan: nil,
            soakProcessIdentity: nil,
            soakWorkload: nil
        )
    }

    public func runPersistentSoak(
        durationSeconds: Double,
        sampleIntervalSeconds: Double,
        sampleToleranceSeconds: Double
    ) async throws -> IntegrationReport {
        guard durationSeconds.isFinite, durationSeconds > 0,
              sampleIntervalSeconds.isFinite, sampleIntervalSeconds > 0,
              sampleToleranceSeconds.isFinite, sampleToleranceSeconds > 0,
              sampleIntervalSeconds <= durationSeconds,
              sampleToleranceSeconds
                  <= Double.greatestFiniteMagnitude - durationSeconds,
              durationSeconds / sampleIntervalSeconds <= Double(Int.max - 2),
              let soakExecutor = executor as? any PersistentSoakScenarioExecuting,
              let reportProviderID = soakExecutor.reportProviderID,
              !reportProviderID.isEmpty else {
            throw IntegrationDriverError.invalidArguments
        }
        let result = try await soakExecutor.executePersistentSoak(
            durationSeconds: durationSeconds,
            sampleIntervalSeconds: sampleIntervalSeconds,
            sampleToleranceSeconds: sampleToleranceSeconds
        )
        let expectedSampleCount = Int(ceil(durationSeconds / sampleIntervalSeconds)) + 2
        guard result.resourceSamples.count == expectedSampleCount,
              zip(result.resourceSamples, result.resourceSamples.dropFirst()).allSatisfy({
                  $1.monotonicNanos > $0.monotonicNanos
              }) else {
            throw IntegrationDriverError.diagnosticMetadataUnavailable
        }
        let firstSampleNanos = result.resourceSamples[0].monotonicNanos
        let scheduledSamples = result.resourceSamples.dropLast()
        let scheduledCadenceIsValid = scheduledSamples.enumerated().allSatisfy {
            index, sample in
            let offsetSeconds = Double(sample.monotonicNanos - firstSampleNanos)
                / 1_000_000_000
            let targetSeconds = min(
                Double(index) * sampleIntervalSeconds,
                durationSeconds
            )
            let earliestSeconds = max(0, targetSeconds - sampleToleranceSeconds)
            let latestSeconds = targetSeconds + sampleToleranceSeconds
            return offsetSeconds >= earliestSeconds && offsetSeconds <= latestSeconds
        }
        let teardownSample = result.resourceSamples.last!
        let lastScheduledSample = scheduledSamples.last!
        let teardownOffsetSeconds = Double(
            teardownSample.monotonicNanos - firstSampleNanos
        ) / 1_000_000_000
        let teardownGapSeconds = Double(
            teardownSample.monotonicNanos - lastScheduledSample.monotonicNanos
        ) / 1_000_000_000
        guard scheduledCadenceIsValid,
              teardownOffsetSeconds >= durationSeconds,
              teardownGapSeconds <= sampleIntervalSeconds + sampleToleranceSeconds,
              zip(result.resourceSamples, result.resourceSamples.dropFirst()).allSatisfy({
                  Double($1.monotonicNanos - $0.monotonicNanos) / 1_000_000_000
                      <= sampleIntervalSeconds + sampleToleranceSeconds
              }),
              result.processIdentity.nativeProcessID > 0,
              result.processIdentity.serviceProcessID > 0,
              result.processIdentity.serviceProcessGeneration > 0,
              result.processIdentity.serviceStartCount == 1,
              result.executedTurnCount > 0,
              result.executedTurnCount == result.resourceSamples.count - 2 else {
            throw IntegrationDriverError.diagnosticMetadataUnavailable
        }
        guard result.processIdentity.nativeProcessID
                != result.processIdentity.serviceProcessID,
              result.processIdentity.serviceExitAttested,
              result.successfulWarmupTurnCount == 5,
              result.successfulTurnCount == result.executedTurnCount,
              result.requests.count == 1,
              result.requests.allSatisfy(SoakTurnAttestation.isSuccessful) else {
            throw IntegrationDriverError.scenarioInvariantViolation
        }
        return IntegrationReport(
            providerID: reportProviderID,
            fixtureManifestSHA256: soakExecutor.reportFixtureManifestSHA256,
            runNonce: nil,
            fake: true,
            timingOrigin: "swift_native",
            launchMode: result.runtimeIdentity.launchMode,
            runtimeValidationStatus: result.runtimeIdentity.runtimeValidationStatus,
            releaseEligible: result.runtimeIdentity.releaseEligible,
            turnCount: result.requests.count,
            scenarios: [.fullStackFixture],
            warmupRepetitions: 5,
            measuredRepetitions: 1,
            measurements: [result.measurement],
            readyP95Milliseconds: nil,
            recoveryP95Milliseconds: nil,
            requests: result.requests,
            protocolAnomalyCounts: ProtocolAnomalyDiagnostics.zero,
            resourceSamples: result.resourceSamples,
            soakSamplingPlan: SoakSamplingPlan(
                durationSeconds: durationSeconds,
                sampleIntervalSeconds: sampleIntervalSeconds,
                sampleToleranceSeconds: sampleToleranceSeconds
            ),
            soakProcessIdentity: result.processIdentity,
            soakWorkload: SoakWorkload(
                warmupTurnCount: 5,
                successfulWarmupTurnCount: result.successfulWarmupTurnCount,
                executedTurnCount: result.executedTurnCount,
                successfulTurnCount: result.successfulTurnCount,
                retainedRequestCount: result.requests.count
            )
        )
    }

    private func percentile95(_ values: [Double]) -> Double? {
        guard !values.isEmpty else { return nil }
        let sorted = values.sorted()
        let index = min(sorted.count - 1, Int(ceil(Double(sorted.count) * 0.95)) - 1)
        return sorted[index]
    }

    private static func isValidRunNonce(_ value: String?) -> Bool {
        guard let value, value.utf8.count == 64 else { return false }
        return value.utf8.allSatisfy {
            (48...57).contains($0) || (97...102).contains($0)
        }
    }
}

public struct IntegrationDriverOptions: Sendable, Equatable {
    public let serviceRoot: URL?
    public let runtimeMode: RealEndpointRuntimeMode?
    public let scenario: IntegrationScenario
    public let repetitions: Int
    public let fixtureManifest: URL?
    public let providerID: String?
    public let keychainService: String?
    public let credentialSource: CredentialSource?
    public let runNonce: String?
    public let turns: Int
    public let report: URL?
    public let failureReport: URL?
    public let soakDurationSeconds: Double?
    public let soakSampleIntervalSeconds: Double?
    public let soakSampleToleranceSeconds: Double?

    public var repositoryRoot: URL? {
        guard let serviceRoot else { return nil }
        return serviceRoot.lastPathComponent == "python-service"
            ? serviceRoot.deletingLastPathComponent() : serviceRoot
    }

    public static func parse(_ arguments: [String]) throws -> IntegrationDriverOptions {
        let allowed = Set([
            "--service-root", "--scenario", "--repetitions", "--fixture-manifest",
            "--provider-id", "--keychain-service", "--runtime-mode", "--turns",
            "--report", "--failure-report", "--run-nonce", "--soak-duration-seconds",
            "--soak-sample-interval-seconds", "--soak-sample-tolerance-seconds",
            "--credential-source",
        ])
        guard arguments.count.isMultiple(of: 2) else {
            throw IntegrationDriverError.invalidArguments
        }
        var values: [String: String] = [:]
        for index in stride(from: 0, to: arguments.count, by: 2) {
            let key = arguments[index]
            let value = arguments[index + 1]
            guard allowed.contains(key), values[key] == nil, !value.isEmpty else {
                throw IntegrationDriverError.invalidArguments
            }
            values[key] = value
        }
#if !DEBUG
        guard values["--service-root"] == nil else {
            throw IntegrationDriverError.invalidArguments
        }
#endif
        guard let scenarioValue = values["--scenario"],
              let scenario = IntegrationScenario(rawValue: scenarioValue) else {
            throw IntegrationDriverError.invalidArguments
        }
        let runtimeMode = values["--runtime-mode"].flatMap(RealEndpointRuntimeMode.init)
        if values["--runtime-mode"] != nil, runtimeMode == nil {
            throw IntegrationDriverError.invalidArguments
        }
        let credentialSource = values["--credential-source"].flatMap(
            CredentialSource.init
        )
        if values["--credential-source"] != nil, credentialSource == nil {
            throw IntegrationDriverError.invalidArguments
        }
#if !DEBUG
        if credentialSource == .localFile {
            throw IntegrationDriverError.invalidArguments
        }
#endif
        let repetitions = try positiveInteger(values["--repetitions"] ?? "1")
        let turns = try positiveInteger(values["--turns"] ?? "1")
        let soakDuration = try optionalPositiveDouble(values["--soak-duration-seconds"])
        let soakInterval = try optionalPositiveDouble(
            values["--soak-sample-interval-seconds"]
        )
        let soakTolerance = try optionalPositiveDouble(
            values["--soak-sample-tolerance-seconds"]
        )
        guard (soakDuration == nil) == (soakInterval == nil),
              (soakDuration == nil) == (soakTolerance == nil) else {
            throw IntegrationDriverError.invalidArguments
        }
        if let soakDuration, let soakInterval {
            guard scenario == .fullStackFixture, repetitions == 1,
                  soakInterval <= soakDuration else {
                throw IntegrationDriverError.invalidArguments
            }
        }
        if scenario != .realEndpoint, values["--service-root"] == nil {
            throw IntegrationDriverError.deterministicFixtureUnavailable
        }
        if [.fullStackFixture, .allDeterministic].contains(scenario),
           values["--fixture-manifest"] == nil {
            throw IntegrationDriverError.deterministicFixtureManifestInvalid
        }
        if scenario == .realEndpoint,
           (values["--provider-id"] == nil
               || values["--keychain-service"] == nil
               || credentialSource == nil
               || values["--fixture-manifest"] == nil
               || values["--failure-report"] == nil
               || values["--run-nonce"] == nil) {
            throw IntegrationDriverError.credentialReferenceRequired
        }
        if let runNonce = values["--run-nonce"], !isValidRunNonce(runNonce) {
            throw IntegrationDriverError.invalidArguments
        }
        if scenario == .realEndpoint {
            guard let runtimeMode else { throw IntegrationDriverError.invalidArguments }
            switch runtimeMode {
            case .sourceDebug:
#if DEBUG
                guard values["--service-root"] != nil,
                      credentialSource == .localFile else {
                    throw IntegrationDriverError.invalidArguments
                }
#else
                throw IntegrationDriverError.invalidArguments
#endif
            case .bundledRelease:
                guard values["--service-root"] == nil,
                      credentialSource == .keychain else {
                    throw IntegrationDriverError.invalidArguments
                }
            }
        } else if runtimeMode != nil || values["--failure-report"] != nil
                    || values["--run-nonce"] != nil || credentialSource != nil {
            throw IntegrationDriverError.invalidArguments
        }
        return IntegrationDriverOptions(
            serviceRoot: values["--service-root"].map {
                URL(fileURLWithPath: $0, isDirectory: true).standardizedFileURL
            },
            runtimeMode: runtimeMode,
            scenario: scenario,
            repetitions: repetitions,
            fixtureManifest: values["--fixture-manifest"].map {
                URL(fileURLWithPath: $0, isDirectory: false).standardizedFileURL
            },
            providerID: values["--provider-id"],
            keychainService: values["--keychain-service"],
            credentialSource: credentialSource,
            runNonce: values["--run-nonce"],
            turns: turns,
            report: values["--report"].map {
                URL(fileURLWithPath: $0, isDirectory: false).standardizedFileURL
            },
            failureReport: values["--failure-report"].map {
                URL(fileURLWithPath: $0, isDirectory: false).standardizedFileURL
            },
            soakDurationSeconds: soakDuration,
            soakSampleIntervalSeconds: soakInterval,
            soakSampleToleranceSeconds: soakTolerance
        )
    }

    private static func positiveInteger(_ value: String) throws -> Int {
        guard let parsed = Int(value), parsed > 0 else {
            throw IntegrationDriverError.invalidArguments
        }
        return parsed
    }

    private static func optionalPositiveDouble(_ value: String?) throws -> Double? {
        guard let value else { return nil }
        guard let parsed = Double(value), parsed.isFinite, parsed > 0 else {
            throw IntegrationDriverError.invalidArguments
        }
        return parsed
    }

    private static func isValidRunNonce(_ value: String) -> Bool {
        value.utf8.count == 64 && value.utf8.allSatisfy {
            (48...57).contains($0) || (97...102).contains($0)
        }
    }
}

public enum IntegrationDriverError: Error, Sendable, Equatable {
    case invalidArguments
    case credentialReferenceRequired
    case deterministicFixtureUnavailable
    case deterministicFixtureManifestInvalid
    case realEndpointUnavailable
    case realEndpointConfigurationUnavailable
    case realEndpointFixtureInvalid
    case realEndpointRuntimeUnavailable
    case bundledReleaseHarnessUnavailable
    case checkpointUnavailable
    case recoveryTimeout
    case scenarioInvariantViolation
    case duplicateSuggestionFinal
    case performanceThresholdExceeded
    case diagnosticMetadataUnavailable
}

public struct NativeIntegrationFailureReport: Codable, Sendable, Equatable {
    public let schemaVersion: Int
    public let status: String
    public let errorCode: String

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version"
        case status
        case errorCode = "error_code"
    }

    public init(error: any Error) {
        schemaVersion = 1
        status = "failed"
        if let credentialError = error as? CredentialStoreError {
            switch credentialError {
            case .keychain:
                errorCode = "credential_store_unavailable"
            case .localFileUnavailable:
                errorCode = "credential_store_unavailable"
            case .invalidResult:
                errorCode = "credential_store_invalid_result"
            }
            return
        }
        if let ipcError = error as? WebSocketIPCClientError {
            switch ipcError {
            case .sessionNotActive:
                errorCode = "ipc_session_not_active"
            case .invalidFrame:
                errorCode = "ipc_invalid_frame"
            case .resetAlreadyPending:
                errorCode = "ipc_reset_already_pending"
            case .handshakeTimeout:
                errorCode = "ipc_handshake_timeout"
            case .configurationTimeout:
                errorCode = "ipc_configuration_timeout"
            case let .serverRejected(code):
                errorCode = switch code {
                case "credential_unavailable": "runtime_credential_unavailable"
                case "models_missing_or_invalid": "runtime_models_missing_or_invalid"
                case "runtime_profile_configuration_mismatch":
                    "runtime_profile_configuration_mismatch"
                case "quality_calibration_unavailable":
                    "runtime_quality_calibration_unavailable"
                case "quality_calibration_not_final":
                    "runtime_quality_calibration_not_final"
                case "quality_comparator_unavailable":
                    "runtime_quality_comparator_unavailable"
                case "quality_calibration_mismatch":
                    "runtime_quality_calibration_mismatch"
                case "knowledge_index_not_ready": "runtime_knowledge_index_not_ready"
                case "command_failed": "ipc_server_command_failed"
                default: "ipc_server_rejected"
                }
            }
            return
        }
        switch error as? IntegrationDriverError {
        case .realEndpointRuntimeUnavailable:
            errorCode = "real_endpoint_runtime_unavailable"
        case .bundledReleaseHarnessUnavailable:
            errorCode = "bundled_release_harness_unavailable"
        case .credentialReferenceRequired:
            errorCode = "credential_reference_required"
        case .realEndpointUnavailable:
            errorCode = "real_endpoint_unavailable"
        case .realEndpointConfigurationUnavailable:
            errorCode = "real_endpoint_configuration_unavailable"
        case .realEndpointFixtureInvalid:
            errorCode = "real_endpoint_fixture_invalid"
        case .invalidArguments:
            errorCode = "invalid_arguments"
        case .scenarioInvariantViolation:
            errorCode = "scenario_invariant_violation"
        case .duplicateSuggestionFinal:
            errorCode = "duplicate_suggestion_final"
        case .checkpointUnavailable:
            errorCode = "checkpoint_unavailable"
        case .recoveryTimeout:
            errorCode = "recovery_timeout"
        case .performanceThresholdExceeded:
            errorCode = "performance_threshold_exceeded"
        case .diagnosticMetadataUnavailable:
            errorCode = "diagnostic_metadata_unavailable"
        case .deterministicFixtureUnavailable:
            errorCode = "deterministic_fixture_unavailable"
        case .deterministicFixtureManifestInvalid:
            errorCode = "deterministic_fixture_manifest_invalid"
        default:
            errorCode = "native_driver_failed"
        }
    }
}

public final class SupervisorScenarioExecutor:
    PersistentSoakScenarioExecuting,
    @unchecked Sendable
{
    private let options: IntegrationDriverOptions
    private let credentialStore: CredentialStore
    private let fixtureMetadataLock = NSLock()
    private var cachedRealEndpointFixture: AuthorizedRealEndpointFixture?
    private var verifiedFixtureManifestSHA256: String?

    public init(
        options: IntegrationDriverOptions,
        credentialStore: CredentialStore? = nil
    ) {
        self.options = options
        self.credentialStore = credentialStore ?? Self.defaultCredentialStore(for: options)
    }

    public var measuredRequestsPerExecution: Int { options.turns }
    public var reportProviderID: String? { options.providerID ?? "scripted-streaming-fake" }
    public var reportRunNonce: String? { options.runNonce }
    public var reportFixtureManifestSHA256: String? {
        fixtureMetadataLock.lock()
        defer { fixtureMetadataLock.unlock() }
        return verifiedFixtureManifestSHA256
    }

    public func execute(_ scenario: IntegrationScenario) async throws -> ScenarioMeasurement {
        try await execute(scenario, requestCount: options.turns).measurement
    }

    public func executePersistentSoak(
        durationSeconds: Double,
        sampleIntervalSeconds: Double,
        sampleToleranceSeconds: Double
    ) async throws -> PersistentSoakExecutionResult {
#if DEBUG
        guard durationSeconds.isFinite, durationSeconds > 0,
              sampleIntervalSeconds.isFinite, sampleIntervalSeconds > 0,
              sampleToleranceSeconds.isFinite, sampleToleranceSeconds > 0,
              sampleIntervalSeconds <= durationSeconds,
              durationSeconds < Double(UInt64.max) / 1_000_000_000,
              sampleIntervalSeconds < Double(UInt64.max) / 1_000_000_000,
              sampleToleranceSeconds < Double(UInt64.max) / 1_000_000_000,
              let repositoryRoot = options.repositoryRoot else {
            throw IntegrationDriverError.invalidArguments
        }
        _ = try DeterministicFixtureManifest.load(options.fixtureManifest)
        let spec = try ServiceLaunchSpec.sourceFixture(repositoryRoot: repositoryRoot)
        let workspace = try DriverRuntimeWorkspace(runtimeMode: nil)
        defer { workspace.remove() }
        let supervisor = CopilotServiceSupervisor(launchSpec: spec)
        let clock = ContinuousClock()
        let start = clock.now
        let endpoint = try await supervisor.start()
        guard let serviceIdentity = await supervisor.currentProcessIdentity(),
              serviceIdentity.launchInvocationCount == 1 else {
            await supervisor.stop()
            throw IntegrationDriverError.scenarioInvariantViolation
        }
        let endpointRuntimeIdentity = try IntegrationRuntimeIdentity(endpoint: endpoint)
        let runtimeIdentity = try RuntimeIdentityMetadata.load(
            repositoryRoot: repositoryRoot,
            fixtureManifest: options.fixtureManifest,
            llmProviderID: "scripted-streaming-fake",
            llmModelID: "scripted-streaming-model"
        )
        let events = ScenarioEventRecorder()
        let client = WebSocketIPCClient(eventSink: { event in
            await events.record(event)
        })
        do {
            try await client.connect(
                endpoint: endpoint.url,
                sessionToken: endpoint.sessionToken
            )
            try await client.configure(try workspace.configurationCommand(
                providerID: nil,
                baseURL: "https://fixture.invalid",
                modelID: "scripted-streaming-model",
                adaptiveQualityEnabled: false
            ))
            let sessionID = UUID()
            await client.activateSession(sessionID)
            try await startSessionWhenKnowledgeReady(
                client: client,
                events: events,
                sessionID: sessionID,
                meetingTitle: "Native persistent soak",
                language: "auto"
            )
            let ready = start.duration(to: clock.now)
            for frame in initialFrames(captureStartNanos: Self.monotonicNanos()) {
                try await client.sendAudioFrame(frame)
            }
            var nextAudioSequence: UInt64 = 2
            var successfulWarmupTurnCount = 0
            for warmup in 0..<5 {
                let requestID = try await executeFixtureTurn(
                    label: "warmup-\(warmup)",
                    sessionID: sessionID,
                    client: client,
                    events: events,
                    runtimeIdentity: runtimeIdentity,
                    nextAudioSequence: &nextAudioSequence
                )
                _ = try await requireSuccessfulSoakTurn(
                    events,
                    requestID: requestID
                )
                successfulWarmupTurnCount += 1
                await events.discardRequest(requestID: requestID)
                await events.pruneRemoteTranscriptRanges(
                    throughSequence: nextAudioSequence - 1
                )
                try await requireStableServiceIdentity(
                    supervisor,
                    expected: serviceIdentity
                )
            }

            let sampler = MachResourceSampler()
            let firstSnapshot = try await captureResourceSample(
                client: client,
                events: events,
                sampler: sampler,
                supervisor: supervisor,
                expectedServiceIdentity: serviceIdentity
            )
            var resourceSamples = [firstSnapshot.sample]
            let serviceProcessID = firstSnapshot.serviceProcessID
            let durationNanos = UInt64((durationSeconds * 1_000_000_000).rounded(.up))
            let intervalNanos = UInt64(
                (sampleIntervalSeconds * 1_000_000_000).rounded(.up)
            )
            let toleranceNanos = UInt64(
                (sampleToleranceSeconds * 1_000_000_000).rounded(.up)
            )
            let deadline = try Self.addingWithoutOverflow(
                firstSnapshot.sample.monotonicNanos,
                durationNanos
            )
            var nextSampleDeadline = try Self.addingWithoutOverflow(
                firstSnapshot.sample.monotonicNanos,
                intervalNanos
            )
            var retainedRequestID: String?
            var turn = 0
            var successfulTurnCount = 0
            while resourceSamples.last!.monotonicNanos < deadline {
                if let retainedRequestID {
                    await events.discardRequest(requestID: retainedRequestID)
                }
                let requestID = try await executeFixtureTurn(
                    label: "soak-\(turn)",
                    sessionID: sessionID,
                    client: client,
                    events: events,
                    runtimeIdentity: runtimeIdentity,
                    nextAudioSequence: &nextAudioSequence
                )
                _ = try await requireSuccessfulSoakTurn(
                    events,
                    requestID: requestID
                )
                retainedRequestID = requestID
                successfulTurnCount += 1
                await events.pruneRemoteTranscriptRanges(
                    throughSequence: nextAudioSequence - 1
                )
                turn += 1
                let target = min(nextSampleDeadline, deadline)
                let now = ContinuousTime.system.nowNanoseconds()
                if now < target {
                    let wait = target - now
                    guard wait <= UInt64(Int64.max) else {
                        throw IntegrationDriverError.invalidArguments
                    }
                    try await Task.sleep(for: .nanoseconds(Int64(wait)))
                }
                let snapshot = try await captureResourceSample(
                    client: client,
                    events: events,
                    sampler: sampler,
                    supervisor: supervisor,
                    expectedServiceIdentity: serviceIdentity
                )
                let latestAllowed = try Self.addingWithoutOverflow(target, toleranceNanos)
                guard snapshot.sample.monotonicNanos <= latestAllowed else {
                    throw IntegrationDriverError.diagnosticMetadataUnavailable
                }
                guard snapshot.serviceProcessID == serviceProcessID else {
                    throw IntegrationDriverError.scenarioInvariantViolation
                }
                resourceSamples.append(snapshot.sample)
                while nextSampleDeadline <= snapshot.sample.monotonicNanos,
                      nextSampleDeadline < deadline {
                    nextSampleDeadline = min(
                        deadline,
                        try Self.addingWithoutOverflow(nextSampleDeadline, intervalNanos)
                    )
                }
            }

            let endOperationID = UUID().uuidString.lowercased()
            try await client.send(try .endSession(
                sessionID: sessionID,
                operationID: endOperationID
            ))
            try await waitForCheckpointOperation(client, operationID: endOperationID)
            await client.close()

            try await Task.sleep(for: .milliseconds(100))
            let probeEvents = ScenarioEventRecorder()
            let probe = WebSocketIPCClient(eventSink: { event in
                await probeEvents.record(event)
            })
            let teardownSnapshot = try await ResourceProbeLifecycle.run(probe: probe) {
                try await probe.connect(
                    endpoint: endpoint.url,
                    sessionToken: endpoint.sessionToken
                )
                let snapshot = try await captureResourceSample(
                    client: probe,
                    events: probeEvents,
                    sampler: sampler,
                    supervisor: supervisor,
                    expectedServiceIdentity: serviceIdentity
                )
                let barrierID = ResourceProbeLifecycle.makeBarrierID()
                try await probe.send(.resourceCloseBarrier(barrierID: barrierID))
                try await waitForResourceCloseBarrier(
                    probeEvents,
                    barrierID: barrierID
                )
                return snapshot
            }
            guard teardownSnapshot.serviceProcessID == serviceProcessID else {
                throw IntegrationDriverError.scenarioInvariantViolation
            }
            resourceSamples.append(teardownSnapshot.sample)
            let requestRecords = await events.records(
                requestIDs: retainedRequestID.map { [$0] } ?? []
            )
            guard successfulWarmupTurnCount == 5,
                  successfulTurnCount == turn,
                  requestRecords.count == 1,
                  requestRecords.allSatisfy(SoakTurnAttestation.isSuccessful),
                  await events.protocolAnomalyCount == 0 else {
                throw IntegrationDriverError.scenarioInvariantViolation
            }
            let serviceExitAttested = await supervisor.stopAndAttestExit()
            guard serviceExitAttested else {
                throw IntegrationDriverError.scenarioInvariantViolation
            }
            let readyMilliseconds = milliseconds(ready)
            return PersistentSoakExecutionResult(
                measurement: ScenarioMeasurement(
                    readyMilliseconds: readyMilliseconds,
                    recoveryMilliseconds: readyMilliseconds
                ),
                requests: requestRecords,
                runtimeIdentity: endpointRuntimeIdentity,
                successfulWarmupTurnCount: successfulWarmupTurnCount,
                executedTurnCount: turn,
                successfulTurnCount: successfulTurnCount,
                resourceSamples: resourceSamples,
                processIdentity: SoakProcessIdentity(
                    nativeProcessID: getpid(),
                    serviceProcessID: serviceProcessID,
                    serviceProcessGeneration: serviceIdentity.processGeneration,
                    serviceStartCount: serviceIdentity.launchInvocationCount,
                    serviceExitAttested: serviceExitAttested
                )
            )
        } catch {
            await client.close()
            await supervisor.stop()
            throw error
        }
#else
        throw IntegrationDriverError.deterministicFixtureUnavailable
#endif
    }

    public func execute(
        _ scenario: IntegrationScenario,
        requestCount: Int
    ) async throws -> ScenarioExecutionResult {
        guard requestCount > 0 else { throw IntegrationDriverError.invalidArguments }
        let realEndpointSettings = scenario == .realEndpoint
            ? try RealEndpointSettings.load() : nil
        let realEndpointFixture = scenario == .realEndpoint
            ? try loadRealEndpointFixture() : nil
        let spec: ServiceLaunchSpec
        if scenario == .realEndpoint {
            guard let runtimeMode = options.runtimeMode else {
                throw IntegrationDriverError.invalidArguments
            }
            spec = try RealEndpointLaunchSelection.resolve(
                mode: runtimeMode,
                repositoryRoot: options.repositoryRoot
            )
        } else {
#if DEBUG
            guard let repositoryRoot = options.repositoryRoot else {
                throw IntegrationDriverError.deterministicFixtureUnavailable
            }
            if scenario == .fullStackFixture {
                _ = try DeterministicFixtureManifest.load(options.fixtureManifest)
            }
            spec = try ServiceLaunchSpec.sourceFixture(repositoryRoot: repositoryRoot)
#else
            throw IntegrationDriverError.deterministicFixtureUnavailable
#endif
        }
        let workspace = try DriverRuntimeWorkspace(
            runtimeMode: scenario == .realEndpoint ? options.runtimeMode : nil
        )
        defer { workspace.remove() }
        if let realEndpointFixture {
            try realEndpointFixture.materializeKnowledge(at: workspace.knowledgeRoot)
        }
        let credentialStore = self.credentialStore
        let providerID = options.providerID
        let keychainService = options.keychainService
        let supervisor = CopilotServiceSupervisor(
            launchSpec: spec,
            credentialProvider: {
                guard let providerID, let keychainService else { return nil }
                let reference = CredentialReference(service: keychainService, account: providerID)
                guard let bytes = try credentialStore.load(reference) else { return nil }
                return ProviderCredential(providerID: providerID, secret: bytes)
            }
        )
        let clock = ContinuousClock()
        let start = clock.now
        let endpoint = try await supervisor.start()
        let endpointRuntimeIdentity = try IntegrationRuntimeIdentity(endpoint: endpoint)
        let runtimeIdentity = try RuntimeIdentityMetadata.load(
            repositoryRoot: options.repositoryRoot,
            fixtureManifest: options.fixtureManifest,
            runtimeMode: scenario == .realEndpoint ? options.runtimeMode : nil,
            llmProviderID: providerID ?? "scripted-streaming-fake",
            llmModelID: realEndpointSettings?.modelID ?? "scripted-streaming-model"
        )
        let events = ScenarioEventRecorder()
        var client = WebSocketIPCClient(eventSink: { event in
            await events.record(event)
        })
        var recoveryMilliseconds = 0.0
        var requestIDs: [String] = []
        do {
            try await client.connect(endpoint: endpoint.url, sessionToken: endpoint.sessionToken)
            try await client.configure(try workspace.configurationCommand(
                providerID: providerID,
                baseURL: realEndpointSettings?.baseURL.absoluteString
                    ?? "https://fixture.invalid",
                modelID: realEndpointSettings?.modelID ?? "scripted-streaming-model",
                adaptiveQualityEnabled: scenario == .realEndpoint
            ))
            let sessionID = UUID()
            await client.activateSession(sessionID)
            try await startSessionWhenKnowledgeReady(
                client: client,
                events: events,
                sessionID: sessionID,
                meetingTitle: "Native integration",
                language: "auto"
            )
            let ready = start.duration(to: clock.now)
            let captureStartNanos = Self.monotonicNanos()
            let retained = scenario == .realEndpoint
                ? [] : initialFrames(captureStartNanos: captureStartNanos)
            for frame in retained { try await client.sendAudioFrame(frame) }
            var nextAudioSequence: UInt64 = scenario == .realEndpoint ? 0 : 2

            switch scenario {
            case .handshakeConfig:
                break
            case .restartResume:
                let persisted = try await waitForCheckpoint(client)
                await client.close()
                let recoveryStart = clock.now
                let recoveredEndpoint = try await supervisor.recover()
                guard try IntegrationRuntimeIdentity(endpoint: recoveredEndpoint)
                        == endpointRuntimeIdentity else {
                    throw IntegrationDriverError.scenarioInvariantViolation
                }
                client = WebSocketIPCClient(eventSink: { event in
                    await events.record(event)
                })
                try await client.connect(
                    endpoint: recoveredEndpoint.url,
                    sessionToken: recoveredEndpoint.sessionToken
                )
                try await client.configure(try workspace.configurationCommand(
                    providerID: providerID,
                    baseURL: realEndpointSettings?.baseURL.absoluteString
                        ?? "https://fixture.invalid",
                    modelID: realEndpointSettings?.modelID ?? "scripted-streaming-model",
                    adaptiveQualityEnabled: scenario == .realEndpoint
                ))
                try await client.resumeCheckpoint(
                    .resumeCheckpoint(
                        meetingID: persisted.meetingID,
                        ledgerGeneration: persisted.ledgerGeneration,
                        lastAudioAck: persisted.lastAudioAck,
                        latestSilence: persisted.latestSilence,
                        lastContextFinal: persisted.lastContextFinal,
                        lastSuggestion: persisted.lastSuggestion
                    ),
                    sessionID: sessionID,
                    retainedFrames: retained
                )
                try await waitForRestoredCheckpoint(client, generation: persisted.ledgerGeneration)
                recoveryMilliseconds = milliseconds(recoveryStart.duration(to: clock.now))
            case .backpressureOverflowReset:
                for sequence in 2...103 {
                    try await client.sendAudioFrame(frame(
                        channel: sequence.isMultiple(of: 2) ? .remote : .me,
                        sequence: UInt64(sequence),
                        timestamp: captureStartNanos
                            + UInt64(sequence) * AudioFrame.durationNanos
                    ))
                }
                let recoveryStart = clock.now
                let priorResetCount = await events.resetAcknowledgementCount
                try await client.handleCaptureEvent(.discontinuity(
                    reason: .clockDiscontinuity,
                    droppedAfterSequence: 103,
                    resumeFromSequence: 104
                ))
                try await client.handleCaptureEvent(.frame(frame(
                    channel: .remote,
                    sequence: 104,
                    timestamp: captureStartNanos + 3_600_000_000_000
                )))
                try await waitForResetAcknowledgement(events, after: priorResetCount)
                let resetCount = await events.resetAcknowledgementCount
                guard resetCount == priorResetCount + 1 else {
                    throw IntegrationDriverError.scenarioInvariantViolation
                }
                recoveryMilliseconds = milliseconds(recoveryStart.duration(to: clock.now))
            case .fullStackFixture:
                for turn in 0..<requestCount {
                    let requestID = try await executeFixtureTurn(
                        label: "native-\(turn)",
                        sessionID: sessionID,
                        client: client,
                        events: events,
                        runtimeIdentity: runtimeIdentity,
                        nextAudioSequence: &nextAudioSequence
                    )
                    requestIDs.append(requestID)
                }
            case .realEndpoint:
                guard let realEndpointFixture else {
                    throw IntegrationDriverError.realEndpointFixtureInvalid
                }
                let turns: [AuthorizedRealEndpointTurn]
                if requestCount == options.turns {
                    turns = realEndpointFixture.measuredTurns
                } else if requestCount == 1 {
                    turns = [realEndpointFixture.warmupTurn]
                } else {
                    throw IntegrationDriverError.realEndpointFixtureInvalid
                }
                guard turns.count == requestCount else {
                    throw IntegrationDriverError.realEndpointFixtureInvalid
                }
                for turn in turns {
                    if let microphone = turn.microphoneContext {
                        let streamed = try await streamPCM(
                            microphone.loadPCM(),
                            channel: .me,
                            client: client,
                            startingSequence: nextAudioSequence
                        )
                        nextAudioSequence = streamed.nextSequence
                        let microphonePadding = try await streamPCM(
                            Data(
                                repeating: 0,
                                count: RealEndpointTurnBoundary
                                    .microphoneTrailingSilenceFrameCount
                                    * AudioFrame.payloadBytesPerFrame
                            ),
                            channel: .me,
                            client: client,
                            startingSequence: nextAudioSequence
                        )
                        nextAudioSequence = microphonePadding.nextSequence
                    }
                    let requestID = Self.realRequestID(turnID: turn.turnID)
                    requestIDs.append(requestID)
                    await events.reserveRequest(
                        requestID: requestID,
                        providerIDs: runtimeIdentity.providerIDs,
                        modelIDs: runtimeIdentity.modelIDs,
                        fake: false,
                        languageCountKey: turn.language.countKey,
                        noEvidence: turn.noEvidence
                    )
                    let firstRemoteSequence = nextAudioSequence
                    let streamedRemote = try await streamPCM(
                        turn.remoteAudio.loadPCM(),
                        channel: .remote,
                        client: client,
                        startingSequence: nextAudioSequence
                    )
                    nextAudioSequence = streamedRemote.nextSequence
                    let lastRemoteSampleNanos = streamedRemote.sampleEndNanos
                    await events.anchorRequest(
                        requestID: requestID,
                        startNanos: lastRemoteSampleNanos
                    )
                    let padding = try await streamPCM(
                        Data(
                            repeating: 0,
                            count: RealEndpointTurnBoundary.trailingSilenceFrameCount
                                * AudioFrame.payloadBytesPerFrame
                        ),
                        channel: .remote,
                        client: client,
                        startingSequence: nextAudioSequence
                    )
                    nextAudioSequence = padding.nextSequence
                    guard try await waitForRemoteTranscriptFinal(
                        events,
                        startSequence: firstRemoteSequence,
                        endSequence: streamedRemote.nextSequence - 1
                    ) else {
                        await events.failRequest(
                            requestID: requestID,
                            endNanos: Self.monotonicNanos(),
                            status: "failed"
                        )
                        let priorResetCount = await events.resetAcknowledgementCount
                        try await client.handleCaptureEvent(.discontinuity(
                            reason: .captureOverrun,
                            droppedAfterSequence: nextAudioSequence - 1,
                            resumeFromSequence: nextAudioSequence
                        ))
                        try await waitForResetAcknowledgement(
                            events,
                            after: priorResetCount
                        )
                        await events.pruneRemoteTranscriptRanges(
                            throughSequence: nextAudioSequence - 1
                        )
                        await client.setCurrentRequestID(nil)
                        continue
                    }
                    await events.markRemoteTranscriptCorrelation(requestID: requestID)
                    await events.pruneRemoteTranscriptRanges(
                        throughSequence: streamedRemote.nextSequence - 1
                    )
                    if !(try await waitForSuggestionFinal(events, requestID: requestID)) {
                        await events.failRequest(
                            requestID: requestID,
                            endNanos: Self.monotonicNanos(),
                            status: "failed"
                        )
                    }
                }
            case .allDeterministic:
                throw IntegrationDriverError.invalidArguments
            }
            let endOperationID = UUID().uuidString.lowercased()
            try await client.send(try .endSession(
                sessionID: sessionID,
                operationID: endOperationID
            ))
            try await waitForCheckpointOperation(
                client,
                operationID: endOperationID
            )
            await client.close()
            let protocolAnomalyCounts = await events.protocolAnomalyCounts
            guard protocolAnomalyCounts["duplicate_suggestion_final"] == 0 else {
                throw IntegrationDriverError.duplicateSuggestionFinal
            }
            guard await supervisor.stop() else {
                throw IntegrationDriverError.scenarioInvariantViolation
            }
            let readyMilliseconds = milliseconds(ready)
            let requestRecords = await events.records(requestIDs: requestIDs)
            return ScenarioExecutionResult(
                measurement: ScenarioMeasurement(
                    readyMilliseconds: readyMilliseconds,
                    recoveryMilliseconds: recoveryMilliseconds == 0
                        ? readyMilliseconds : recoveryMilliseconds
                ),
                requests: requestRecords,
                runtimeIdentity: endpointRuntimeIdentity,
                protocolAnomalyCounts: protocolAnomalyCounts
            )
        } catch {
            await client.close()
            await supervisor.stop()
            throw error
        }
    }

    private func executeFixtureTurn(
        label: String,
        sessionID: UUID,
        client: WebSocketIPCClient,
        events: ScenarioEventRecorder,
        runtimeIdentity: RuntimeIdentityMetadata,
        nextAudioSequence: inout UInt64
    ) async throws -> String {
        let requestID = "\(label)-\(UUID().uuidString.lowercased())"
        let lastRemoteSampleNanos = Self.monotonicNanos()
        let remoteSequence = nextAudioSequence
        await events.beginRequest(
            requestID: requestID,
            startNanos: lastRemoteSampleNanos,
            providerIDs: runtimeIdentity.providerIDs,
            modelIDs: runtimeIdentity.modelIDs,
            fake: true,
            languageCountKey: nil,
            noEvidence: nil
        )
        try await client.sendAudioFrame(frame(
            channel: .remote,
            sequence: remoteSequence,
            timestamp: lastRemoteSampleNanos
        ))
        nextAudioSequence += 1
        guard try await waitForRemoteTranscriptFinal(
            events,
            startSequence: remoteSequence,
            endSequence: remoteSequence
        ) else {
            await events.failRequest(
                requestID: requestID,
                endNanos: Self.monotonicNanos(),
                status: "failed"
            )
            await client.setCurrentRequestID(nil)
            return requestID
        }
        await events.markRemoteTranscriptCorrelation(requestID: requestID)
        await client.setCurrentRequestID(requestID)
        try await client.send(.forceGenerate(
            sessionID: sessionID,
            requestID: requestID
        ))
        if !(try await waitForSuggestionFinal(events, requestID: requestID)) {
            await events.failRequest(
                requestID: requestID,
                endNanos: Self.monotonicNanos(),
                status: "failed"
            )
        }
        return requestID
    }

    private static func defaultCredentialStore(
        for options: IntegrationDriverOptions
    ) -> CredentialStore {
#if DEBUG
        if options.credentialSource == .localFile,
           let service = options.keychainService,
           let account = options.providerID {
            let reference = CredentialReference(service: service, account: account)
            return CredentialStore(backend: LocalCredentialFileBackend(
                fileURL: LocalCredentialFileBackend.defaultDeepSeekURL(),
                expectedReference: reference
            ))
        }
#endif
        return CredentialStore()
    }

    private func captureResourceSample(
        client: WebSocketIPCClient,
        events: ScenarioEventRecorder,
        sampler: MachResourceSampler,
        supervisor: CopilotServiceSupervisor,
        expectedServiceIdentity: ServiceProcessIdentity
    ) async throws -> (sample: ResourceSample, serviceProcessID: Int32) {
        let snapshotID = "resource-\(UUID().uuidString.lowercased())"
        try await client.send(.resourceSnapshot(snapshotID: snapshotID))
        let service = try await waitForResourceSnapshot(events, snapshotID: snapshotID)
        try await requireStableServiceIdentity(
            supervisor,
            expected: expectedServiceIdentity
        )
        guard service.serviceProcessID == expectedServiceIdentity.processIdentifier,
              service.serviceProcessID != getpid() else {
            throw IntegrationDriverError.scenarioInvariantViolation
        }
        let nativeQueueDepth = await client.currentResourceQueueDepth()
        let (queueDepth, overflow) = nativeQueueDepth.addingReportingOverflow(
            service.queueDepth
        )
        guard !overflow else { throw IntegrationDriverError.diagnosticMetadataUnavailable }
        return (
            try sampler.sample(
                serviceRSSMiB: service.serviceRSSMiB,
                queueDepth: queueDepth,
                orphanConnections: service.orphanConnections
            ),
            service.serviceProcessID
        )
    }

    private func requireSuccessfulSoakTurn(
        _ events: ScenarioEventRecorder,
        requestID: String
    ) async throws -> NativeRequestRecord {
        let records = await events.records(requestIDs: [requestID])
        guard records.count == 1,
              let record = records.first,
              SoakTurnAttestation.isSuccessful(record) else {
            throw IntegrationDriverError.scenarioInvariantViolation
        }
        return record
    }

    private func requireStableServiceIdentity(
        _ supervisor: CopilotServiceSupervisor,
        expected: ServiceProcessIdentity
    ) async throws {
        guard await supervisor.currentProcessIdentity() == expected else {
            throw IntegrationDriverError.scenarioInvariantViolation
        }
    }

    private func waitForResourceSnapshot(
        _ events: ScenarioEventRecorder,
        snapshotID: String
    ) async throws -> ResourceSnapshotEvent {
        for _ in 0..<1_000 {
            if let snapshot = await events.takeResourceSnapshot(snapshotID: snapshotID) {
                return snapshot
            }
            try await Task.sleep(for: .milliseconds(10))
        }
        throw IntegrationDriverError.diagnosticMetadataUnavailable
    }

    private func waitForResourceCloseBarrier(
        _ events: ScenarioEventRecorder,
        barrierID: String
    ) async throws {
        for _ in 0..<1_000 {
            if await events.takeResourceCloseBarrier(barrierID: barrierID) {
                return
            }
            try await Task.sleep(for: .milliseconds(10))
        }
        throw IntegrationDriverError.diagnosticMetadataUnavailable
    }

    private static func addingWithoutOverflow(
        _ left: UInt64,
        _ right: UInt64
    ) throws -> UInt64 {
        let (value, overflow) = left.addingReportingOverflow(right)
        guard !overflow else { throw IntegrationDriverError.invalidArguments }
        return value
    }

    private func waitForCheckpoint(_ client: WebSocketIPCClient) async throws -> CheckpointMessage {
        for _ in 0..<700 {
            if let checkpoint = await client.checkpoint { return checkpoint }
            try await Task.sleep(for: .milliseconds(10))
        }
        throw IntegrationDriverError.checkpointUnavailable
    }

    private func waitForCheckpointOperation(
        _ client: WebSocketIPCClient,
        operationID: String
    ) async throws {
        for _ in 0..<1_000 {
            if await client.checkpoint?.operationID == operationID { return }
            try await Task.sleep(for: .milliseconds(10))
        }
        throw IntegrationDriverError.checkpointUnavailable
    }

    private func startSessionWhenKnowledgeReady(
        client: WebSocketIPCClient,
        events: ScenarioEventRecorder,
        sessionID: UUID,
        meetingTitle: String,
        language: String
    ) async throws {
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: .seconds(10))
        while clock.now < deadline {
            let heartbeatID = UUID().uuidString.lowercased()
            await events.beginStartupBarrier(heartbeatID: heartbeatID)
            try await client.send(.startSession(
                sessionID: sessionID,
                meetingTitle: meetingTitle,
                language: language
            ))
            try await client.send(.heartbeat(
                heartbeatID: heartbeatID,
                clientMonotonicNanos: Self.monotonicNanos()
            ))
            switch try await waitForStartupBarrier(
                events,
                heartbeatID: heartbeatID
            ) {
            case .accepted:
                await events.attestKnowledgeIndexReadiness()
                return
            case .knowledgeIndexNotReady:
                await Task.yield()
            case .pending:
                throw IntegrationDriverError.realEndpointRuntimeUnavailable
            case .failed:
                throw IntegrationDriverError.realEndpointRuntimeUnavailable
            }
        }
        throw IntegrationDriverError.realEndpointRuntimeUnavailable
    }

    private func waitForStartupBarrier(
        _ events: ScenarioEventRecorder,
        heartbeatID: String
    ) async throws -> StartupBarrierObservation {
        for _ in 0..<1_000 {
            let observation = await events.startupBarrierObservation(
                heartbeatID: heartbeatID
            )
            if observation != .pending { return observation }
            try await Task.sleep(for: .milliseconds(10))
        }
        return .failed
    }

    private func loadRealEndpointFixture() throws -> AuthorizedRealEndpointFixture {
        fixtureMetadataLock.lock()
        defer { fixtureMetadataLock.unlock() }
        if let cachedRealEndpointFixture { return cachedRealEndpointFixture }
        let fixture = try AuthorizedRealEndpointFixture.load(
            options.fixtureManifest,
            expectedMeasuredTurnCount: options.turns
        )
        cachedRealEndpointFixture = fixture
        verifiedFixtureManifestSHA256 = fixture.manifestSHA256
        return fixture
    }

    private func waitForRestoredCheckpoint(
        _ client: WebSocketIPCClient,
        generation: UInt64
    ) async throws {
        for _ in 0..<1_000 {
            if let checkpoint = await client.checkpoint,
               checkpoint.ledgerGeneration >= generation { return }
            try await Task.sleep(for: .milliseconds(10))
        }
        throw IntegrationDriverError.recoveryTimeout
    }

    private func waitForResetAcknowledgement(
        _ events: ScenarioEventRecorder,
        after priorCount: Int
    ) async throws {
        for _ in 0..<1_000 {
            let resetCount = await events.resetAcknowledgementCount
            if resetCount > priorCount { return }
            try await Task.sleep(for: .milliseconds(10))
        }
        throw IntegrationDriverError.recoveryTimeout
    }

    private func waitForSuggestionFinal(
        _ events: ScenarioEventRecorder,
        requestID: String
    ) async throws -> Bool {
        for _ in 0..<RealEndpointTurnBoundary.suggestionFinalWaitIterationCount {
            if await events.hasCompletedRequest(requestID: requestID) { return true }
            try await Task.sleep(
                for: .milliseconds(RealEndpointTurnBoundary.suggestionFinalPollMilliseconds)
            )
        }
        return false
    }

    private func waitForRemoteTranscriptFinal(
        _ events: ScenarioEventRecorder,
        startSequence: UInt64,
        endSequence: UInt64
    ) async throws -> Bool {
        for _ in 0..<500 {
            if await events.hasRemoteTranscriptFinal(
                startSequence: startSequence,
                endSequence: endSequence
            ) {
                return true
            }
            try await Task.sleep(for: .milliseconds(10))
        }
        return false
    }

    private func streamPCM(
        _ pcm: Data,
        channel: AudioChannel,
        client: WebSocketIPCClient,
        startingSequence: UInt64
    ) async throws -> (sampleEndNanos: UInt64, nextSequence: UInt64) {
        guard !pcm.isEmpty,
              pcm.count.isMultiple(of: AudioFrame.payloadBytesPerFrame) else {
            throw IntegrationDriverError.realEndpointFixtureInvalid
        }
        var nextSequence = startingSequence
        var offset = 0
        var sampleEndNanos = Self.monotonicNanos()
        while offset < pcm.count {
            let end = offset + AudioFrame.payloadBytesPerFrame
            let captureNanos = Self.monotonicNanos()
            try await client.sendAudioFrame(AudioFrame(
                channel: channel,
                sequence: nextSequence,
                captureMonotonicNanos: captureNanos,
                flags: 0,
                pcmS16LE: Data(pcm[offset..<end])
            ))
            guard nextSequence < UInt64.max else {
                throw IntegrationDriverError.realEndpointFixtureInvalid
            }
            nextSequence += 1
            offset = end
            try await Task.sleep(for: .milliseconds(20))
            sampleEndNanos = Self.monotonicNanos()
        }
        return (sampleEndNanos, nextSequence)
    }

    private func initialFrames(captureStartNanos: UInt64) -> [AudioFrame] {
        [
            frame(channel: .remote, sequence: 0, timestamp: captureStartNanos),
            frame(channel: .me, sequence: 1, timestamp: Self.monotonicNanos()),
        ]
    }

    private func frame(
        channel: AudioChannel,
        sequence: UInt64,
        timestamp: UInt64
    ) -> AudioFrame {
        AudioFrame(
            channel: channel,
            sequence: sequence,
            captureMonotonicNanos: timestamp,
            flags: 0,
            pcmS16LE: Data(repeating: 0, count: AudioFrame.payloadBytesPerFrame)
        )
    }

    private func milliseconds(_ duration: Duration) -> Double {
        Double(duration.components.seconds) * 1_000
            + Double(duration.components.attoseconds) / 1_000_000_000_000_000
    }

    private static func monotonicNanos() -> UInt64 {
        DispatchTime.now().uptimeNanoseconds
    }

    private static func realRequestID(turnID: String) -> String {
        let turnDigest = SHA256.hash(data: Data(turnID.utf8))
            .prefix(12)
            .map { String(format: "%02x", $0) }
            .joined()
        return "real-\(turnDigest)-\(UUID().uuidString.lowercased())"
    }
}

enum StartupBarrierObservation: Equatable, Sendable {
    case pending
    case accepted
    case knowledgeIndexNotReady
    case failed
}

enum RemoteTranscriptRangeMatcher {
    static func matches(
        observedStart: UInt64,
        observedEnd: UInt64,
        turnStart: UInt64,
        turnEnd: UInt64
    ) -> Bool {
        observedStart >= turnStart && observedEnd <= turnEnd
    }
}

enum RealEndpointTurnBoundary {
    static let trailingSilenceFrameCount = 20
    static let microphoneTrailingSilenceFrameCount = 20
    static let initialCloudDeadlineMilliseconds = 5_000
    static let suggestionFinalWaitMilliseconds = 7_000
    static let suggestionFinalPollMilliseconds = 10
    static let suggestionFinalWaitIterationCount =
        suggestionFinalWaitMilliseconds / suggestionFinalPollMilliseconds
}

enum SpeakableSentenceDetector {
    static func containsCompleteSentence(_ text: String) -> Bool {
        !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && text.contains { ".?!。！？…".contains($0) }
    }
}

private enum SuggestionAuditStage: String {
    case provisional
    case final
}

private struct SuggestionFinalSignaturePayload: Encodable {
    let sessionID: UUID
    let utteranceID: String
    let revision: UInt64
    let requestID: String
    let text: String
    let evidenceStatus: EvidenceStatus
    let knowledgeSourceIDs: [KnowledgeSourceID]
    let meetingRefs: [MeetingRef]
    let degraded: Bool
    let generationPass: GenerationPass
    let generationOrigin: GenerationOrigin
    let llmAttempted: Bool
    let llmSucceeded: Bool
    let endSequence: UInt64

    init(_ value: SuggestionEvent) {
        sessionID = value.sessionID
        utteranceID = value.utteranceID
        revision = value.revision
        requestID = value.requestID
        text = value.text
        evidenceStatus = value.evidenceStatus
        knowledgeSourceIDs = value.knowledgeSourceIDs
        meetingRefs = value.meetingRefs
        degraded = value.degraded
        generationPass = value.generationPass
        generationOrigin = value.generationOrigin
        llmAttempted = value.llmAttempted
        llmSucceeded = value.llmSucceeded
        endSequence = value.endSequence
    }
}

actor ScenarioEventRecorder {
    private struct PendingCompletion {
        let fallbackEndNanos: UInt64
        let status: String
        let removesPendingRequest: Bool
    }

    private struct StartupBarrier {
        let heartbeatID: String
        var acknowledged = false
        var errorCodes: [String] = []
    }

    private struct PendingRequest {
        let correlationID: String
        var startNanos: UInt64?
        let providerIDs: [String: String]
        let modelIDs: [String: String]
        let fake: Bool
        var completion: PendingCompletion?
        var stageNanos: [String: UInt64] = [:]
        var counts: [String: Int] = [
            "citation_integrity_checks": 0,
            "degraded_events": 0,
            "evidence_detail_count": 0,
            "evidence_detail_events": 0,
            "error_events": 0,
            "external_source_count": 0,
            "knowledge_index_readiness_attested": 0,
            "query_embedding_calls": 0,
            "rendered_evidence_detail_count": 0,
            "remote_final_correlation_checks": 0,
            "remote_transcript_final_count": 0,
            "retrieval_generations": 0,
            "retrieval_status_events": 0,
            "stale_ui_updates": 0,
            "generation_delta_events": 0,
            "generation_final_events": 0,
            "initial_final_events": 0,
            "quality_refinement_events": 0,
            "complete_sentence_audits": 0,
            "initial_llm_attempts": 0,
            "initial_llm_successes": 0,
            "quality_llm_attempts": 0,
            "quality_llm_successes": 0,
            "latency_sample_provisional": 0,
            "latency_sample_final": 0,
            "provisional_citation_integrity_checks": 0,
            "final_citation_integrity_checks": 0,
            "provisional_correctness_audits": 0,
            "final_correctness_audits": 0,
            "provisional_external_source_count": 0,
            "final_external_source_count": 0,
            "provisional_fabricated_citation_findings": 0,
            "final_fabricated_citation_findings": 0,
            "provisional_no_evidence_expectation_checks": 0,
            "final_no_evidence_expectation_checks": 0,
            "provisional_no_evidence_expectation_mismatches": 0,
            "final_no_evidence_expectation_mismatches": 0,
            "provisional_evidence_status_mismatches": 0,
            "final_evidence_status_mismatches": 0,
            "provisional_degraded": 0,
            "final_degraded": 0,
            "no_evidence_expectation_mismatches": 0,
            "other_request_retrieval_complete_count": 0,
            "other_request_retrieval_started_count": 0,
            "other_request_suggestion_delta_count": 0,
            "other_request_suggestion_final_count": 0,
        ]
        var retrievalSourceIDs: Set<String>?
        var evidenceSourceIDs: Set<String>?
        var expectedNoEvidence: Bool?
        var retrievalQuerySHA256: String?
        var retrievalSnapshotSHA256: String?
        var retrievalDenseTopScore: Double?
        var retrievalSparseTopScore: Double?
        var retrievalGatePassed: Bool?
        var firstCompleteSentenceNanos: UInt64?
        var degraded = false
        var citationIntegrityFailed = false
        var fabricatedCitationCount = 0
        var scannerFindingCount = 0
    }

    private(set) var resetAcknowledgementCount = 0
    private(set) var duplicateSuggestionFinalCount = 0
    private(set) var lateSuggestionFinalCount = 0
    private(set) var orphanSuggestionFinalCount = 0
    private(set) var incompleteSuggestionFinalCount = 0
    var protocolAnomalyCount: Int {
        duplicateSuggestionFinalCount
            + lateSuggestionFinalCount
            + orphanSuggestionFinalCount
            + incompleteSuggestionFinalCount
    }
    var protocolAnomalyCounts: [String: Int] {
        [
            "duplicate_suggestion_final": duplicateSuggestionFinalCount,
            "late_suggestion_final": lateSuggestionFinalCount,
            "orphan_suggestion_final": orphanSuggestionFinalCount,
            "incomplete_suggestion_final": incompleteSuggestionFinalCount,
        ]
    }
    private var remoteTranscriptFinalRanges: [(start: UInt64, end: UInt64)] = []
    private var pending: [String: PendingRequest] = [:]
    private var completed: [String: NativeRequestRecord] = [:]
    private var automaticRequestAliases: [String: String] = [:]
    private var measuredRequestAliases: [String: String] = [:]
    private var finalSignatures: [String: Set<String>] = [:]
    private var currentRequestID: String?
    private var serviceDegraded = false
    private var knowledgeIndexReadinessAttested = false
    private var renderedState = SuggestionState()
    private var startupBarrier: StartupBarrier?
    private var resourceSnapshots: [String: ResourceSnapshotEvent] = [:]
    private var resourceCloseBarriers: Set<String> = []

    func beginRequest(
        requestID: String,
        startNanos: UInt64,
        providerIDs: [String: String],
        modelIDs: [String: String],
        fake: Bool,
        languageCountKey: String?,
        noEvidence: Bool?
    ) {
        reserveRequest(
            requestID: requestID,
            providerIDs: providerIDs,
            modelIDs: modelIDs,
            fake: fake,
            languageCountKey: languageCountKey,
            noEvidence: noEvidence
        )
        anchorRequest(requestID: requestID, startNanos: startNanos)
    }

    func reserveRequest(
        requestID: String,
        providerIDs: [String: String],
        modelIDs: [String: String],
        fake: Bool,
        languageCountKey: String?,
        noEvidence: Bool?
    ) {
        precondition(pending[requestID] == nil && completed[requestID] == nil)
        var request = PendingRequest(
            correlationID: requestID,
            startNanos: nil,
            providerIDs: providerIDs,
            modelIDs: modelIDs,
            fake: fake
        )
        if serviceDegraded {
            request.degraded = true
            request.counts["service_degraded_at_start"] = 1
        }
        if !fake {
            request.counts["scanner_verification_missing"] = 1
            request.scannerFindingCount = 1
        }
        if let languageCountKey {
            request.counts[languageCountKey] = 1
        }
        if let noEvidence {
            request.counts["no_evidence_turn"] = noEvidence ? 1 : 0
            request.counts["no_evidence_expectation_checks"] = 0
            request.expectedNoEvidence = noEvidence
        }
        request.counts["knowledge_index_readiness_attested"] =
            knowledgeIndexReadinessAttested ? 1 : 0
        pending[requestID] = request
        currentRequestID = requestID
    }

    func anchorRequest(requestID: String, startNanos: UInt64) {
        guard var request = pending[requestID] else {
            preconditionFailure("request must be reserved before anchoring")
        }
        precondition(request.startNanos == nil)
        request.startNanos = startNanos
        let completion = request.completion
        pending[requestID] = request
        guard let completion,
              snapshotRequest(
                  requestID: requestID,
                  fallbackEndNanos: completion.fallbackEndNanos,
                  status: completion.status
              ) else {
            return
        }
        if completion.removesPendingRequest {
            pending[requestID] = nil
        }
    }

    func record(_ event: ServerEvent) {
        let now = DispatchTime.now().uptimeNanoseconds
        if case .audioResetAck = event { resetAcknowledgementCount += 1 }
        switch event {
        case let .transcriptPartial(value):
            if value.channel == .remote {
                SuggestionReducer.reduce(&renderedState, .remoteSpeechStarted)
            }
        case let .transcriptFinal(value):
            if value.channel == .remote {
                if let currentRequestID {
                    let requestID = resolveRequestID(currentRequestID)
                    update(requestID) { request in
                        request.counts["remote_transcript_final_count", default: 0] += 1
                    }
                }
                remoteTranscriptFinalRanges.append((
                    start: value.startSequence,
                    end: value.endSequence
                ))
                SuggestionReducer.reduce(&renderedState, .remoteSpeechStarted)
                SuggestionReducer.reduce(&renderedState, .transcriptFinal(value.text))
            }
        case let .retrievalStatus(value):
            guard !isRetiredAutomaticRequest(value.requestID) else { return }
            let requestID = resolveRequestID(
                value.requestID,
                bindAutomaticRequest: value.status == .started
            )
            switch value.status {
            case .started:
                countOtherRequest(
                    eventRequestID: value.requestID,
                    resolvedRequestID: requestID,
                    key: "other_request_retrieval_started_count"
                )
            case .complete:
                countOtherRequest(
                    eventRequestID: value.requestID,
                    resolvedRequestID: requestID,
                    key: "other_request_retrieval_complete_count"
                )
            case .unavailable:
                break
            }
            if value.status == .started {
                currentRequestID = requestID
                SuggestionReducer.reduce(
                    &renderedState,
                    .requestStarted(requestID: value.requestID)
                )
            }
            update(requestID) { request in
                request.counts["retrieval_status_events", default: 0] += 1
                switch value.status {
                case .started:
                    request.counts["query_embedding_calls", default: 0] += 1
                    request.counts["retrieval_generations", default: 0] += 1
                    request.stageNanos["retrieval_started"] =
                        request.stageNanos["retrieval_started"] ?? now
                case .complete:
                    request.retrievalSourceIDs = Set(value.knowledgeSourceIDs.map(\.rawValue))
                    request.retrievalQuerySHA256 = value.querySHA256
                    request.retrievalSnapshotSHA256 = value.snapshotSHA256
                    request.retrievalDenseTopScore = value.denseTopScore
                    request.retrievalSparseTopScore = value.sparseTopScore
                    request.retrievalGatePassed = value.gatePassed
                    request.stageNanos["retrieval_complete"] =
                        request.stageNanos["retrieval_complete"] ?? now
                case .unavailable:
                    request.retrievalSourceIDs = Set(value.knowledgeSourceIDs.map(\.rawValue))
                    request.retrievalQuerySHA256 = value.querySHA256
                    request.retrievalSnapshotSHA256 = value.snapshotSHA256
                    request.retrievalDenseTopScore = value.denseTopScore
                    request.retrievalSparseTopScore = value.sparseTopScore
                    request.retrievalGatePassed = value.gatePassed
                    request.stageNanos["retrieval_unavailable"] =
                        request.stageNanos["retrieval_unavailable"] ?? now
                    request.degraded = true
                }
            }
        case let .evidenceDetail(value):
            guard !isRetiredAutomaticRequest(value.requestID) else { return }
            let requestID = resolveRequestID(value.requestID)
            let sourceIDs = Set(value.sources.map { $0.sourceID.rawValue })
            update(requestID) { request in
                request.counts["evidence_detail_events", default: 0] += 1
                request.counts["evidence_detail_count"] = sourceIDs.count
                request.evidenceSourceIDs = sourceIDs
                request.stageNanos["evidence_detail"] =
                    request.stageNanos["evidence_detail"] ?? now
            }
            let snippets = value.sources.map { source in
                ExternalKnowledgeSnippet(
                    id: source.sourceID,
                    relativePath: source.relativePath,
                    heading: source.headingPath.joined(separator: " / "),
                    text: source.content
                )
            }
            SuggestionReducer.reduce(
                &renderedState,
                .evidence(
                    requestID: value.requestID,
                    external: snippets,
                    meeting: [],
                    indexVersion: value.indexVersion
                )
            )
        case let .suggestionDelta(value):
            guard !isRetiredAutomaticRequest(value.requestID) else { return }
            let requestID = resolveRequestID(value.requestID)
            countOtherRequest(
                eventRequestID: value.requestID,
                resolvedRequestID: requestID,
                key: "other_request_suggestion_delta_count"
            )
            SuggestionReducer.reduce(&renderedState, .suggestionDelta(value))
            let renderedEvidenceCount = renderedState.currentRequestID == value.requestID
                ? renderedState.externalSourceCount : 0
            update(requestID) { request in
                request.counts["generation_delta_events", default: 0] += 1
                request.stageNanos["first_suggestion_delta"] =
                    request.stageNanos["first_suggestion_delta"] ?? now
                request.degraded = request.degraded || value.degraded
                if request.firstCompleteSentenceNanos == nil,
                   SpeakableSentenceDetector.containsCompleteSentence(value.text) {
                    request.firstCompleteSentenceNanos = now
                    request.stageNanos["first_complete_sentence"] = now
                    Self.auditSuggestion(
                        value,
                        stage: .provisional,
                        bindToLatencySample: true,
                        renderedEvidenceCount: renderedEvidenceCount,
                        request: &request
                    )
                }
            }
        case let .suggestionFinal(value):
            guard !isRetiredAutomaticRequest(value.requestID) else { return }
            let requestID = resolveRequestID(value.requestID)
            countOtherRequest(
                eventRequestID: value.requestID,
                resolvedRequestID: requestID,
                key: "other_request_suggestion_final_count"
            )
            guard pending[requestID] != nil else {
                if completed[requestID] != nil {
                    lateSuggestionFinalCount += 1
                } else {
                    orphanSuggestionFinalCount += 1
                }
                return
            }
            guard SpeakableSentenceDetector.containsCompleteSentence(value.text) else {
                incompleteSuggestionFinalCount += 1
                update(requestID) { request in
                    request.counts["empty_final_events", default: 0] += 1
                    request.degraded = true
                }
                return
            }
            let passCountKey = value.generationPass == .initial
                ? "initial_final_events" : "quality_refinement_events"
            let existingPassCount = pending[requestID]?.counts[passCountKey, default: 0]
                ?? 0
            let initialCount = pending[requestID]?.counts[
                "initial_final_events", default: 0
            ] ?? 0
            guard existingPassCount == 0,
                  value.generationPass == .initial || initialCount == 1 else {
                duplicateSuggestionFinalCount += 1
                return
            }
            let signature = Self.finalSignature(value)
            if finalSignatures[requestID, default: []].contains(signature) {
                duplicateSuggestionFinalCount += 1
                return
            }
            finalSignatures[requestID, default: []].insert(signature)
            SuggestionReducer.reduce(&renderedState, .suggestionFinal(value))
            let renderedEvidenceCount = renderedState.currentRequestID == value.requestID
                ? renderedState.externalSourceCount : 0
            update(requestID) { request in
                request.counts["generation_final_events", default: 0] += 1
                request.counts[passCountKey] = 1
                request.counts["complete_sentence_audits", default: 0] += 1
                let passPrefix = value.generationPass.rawValue
                request.counts["\(passPrefix)_llm_attempts"] = value.llmAttempted ? 1 : 0
                request.counts["\(passPrefix)_llm_successes"] = value.llmSucceeded ? 1 : 0
                request.stageNanos["suggestion_final"] =
                    request.stageNanos["suggestion_final"] ?? now
                let bindsLatency = request.firstCompleteSentenceNanos == nil
                if bindsLatency {
                    request.firstCompleteSentenceNanos = now
                    request.stageNanos["first_complete_sentence"] = now
                }
                Self.auditSuggestion(
                    value,
                    stage: .final,
                    bindToLatencySample: bindsLatency,
                    renderedEvidenceCount: renderedEvidenceCount,
                    request: &request
                )
            }
            completeRequest(
                requestID: requestID,
                fallbackEndNanos: now,
                status: "complete",
                removesPendingRequest: false
            )
        case let .health(value):
            serviceDegraded = value.status == .degraded
        case let .heartbeatAck(value):
            if startupBarrier?.heartbeatID == value.heartbeatID {
                startupBarrier?.acknowledged = true
            }
        case let .resourceSnapshot(value):
            resourceSnapshots[value.snapshotID] = value
        case let .resourceCloseBarrier(value):
            if value.lifecycleDrained { resourceCloseBarriers.insert(value.barrierID) }
        case .degraded:
            serviceDegraded = true
            guard let currentRequestID else { return }
            update(currentRequestID) { request in
                request.counts["degraded_events", default: 0] += 1
                request.degraded = true
            }
        case let .error(value):
            startupBarrier?.errorCodes.append(value.code)
            guard let currentRequestID else { return }
            update(currentRequestID) { request in
                request.counts["error_events", default: 0] += 1
                request.degraded = true
            }
        default:
            break
        }
    }

    func hasCompletedRequest(requestID: String) -> Bool {
        completed[requestID] != nil
    }

    func takeResourceSnapshot(snapshotID: String) -> ResourceSnapshotEvent? {
        resourceSnapshots.removeValue(forKey: snapshotID)
    }

    func takeResourceCloseBarrier(barrierID: String) -> Bool {
        resourceCloseBarriers.remove(barrierID) != nil
    }

    func discardRequest(requestID: String) {
        pending[requestID] = nil
        completed[requestID] = nil
        finalSignatures[requestID] = nil
        if let automaticRequestID = measuredRequestAliases.removeValue(forKey: requestID) {
            automaticRequestAliases[automaticRequestID] = nil
        }
        if currentRequestID == requestID { currentRequestID = nil }
    }

    func pruneRemoteTranscriptRanges(throughSequence: UInt64) {
        remoteTranscriptFinalRanges.removeAll { $0.end <= throughSequence }
    }

    func beginStartupBarrier(heartbeatID: String) {
        startupBarrier = StartupBarrier(heartbeatID: heartbeatID)
    }

    func startupBarrierObservation(
        heartbeatID: String
    ) -> StartupBarrierObservation {
        guard let startupBarrier,
              startupBarrier.heartbeatID == heartbeatID else {
            return .failed
        }
        guard startupBarrier.acknowledged else { return .pending }
        if startupBarrier.errorCodes.isEmpty { return .accepted }
        if startupBarrier.errorCodes.allSatisfy({ $0 == "knowledge_index_not_ready" }) {
            return .knowledgeIndexNotReady
        }
        return .failed
    }

    func attestKnowledgeIndexReadiness() {
        knowledgeIndexReadinessAttested = true
        startupBarrier = nil
    }

    func hasRemoteTranscriptFinal(
        startSequence: UInt64,
        endSequence: UInt64
    ) -> Bool {
        remoteTranscriptFinalRanges.contains {
            RemoteTranscriptRangeMatcher.matches(
                observedStart: $0.start,
                observedEnd: $0.end,
                turnStart: startSequence,
                turnEnd: endSequence
            )
        }
    }

    func markRemoteTranscriptCorrelation(requestID: String) {
        update(requestID) { request in
            request.counts["remote_final_correlation_checks"] = 1
        }
        refreshCompletedRequest(requestID: requestID)
    }

    func failRequest(requestID: String, endNanos: UInt64, status: String) {
        update(requestID) { request in
            request.counts["timeout_events", default: 0] += 1
            request.degraded = true
        }
        completeRequest(requestID: requestID, fallbackEndNanos: endNanos, status: status)
    }

    func records(requestIDs: [String]) -> [NativeRequestRecord] {
        requestIDs.compactMap { completed[$0] }
    }

    private func update(_ requestID: String, _ body: (inout PendingRequest) -> Void) {
        guard var request = pending[requestID] else { return }
        body(&request)
        pending[requestID] = request
    }

    private func resolveRequestID(
        _ eventRequestID: String,
        bindAutomaticRequest: Bool = false
    ) -> String {
        if let measuredRequestID = automaticRequestAliases[eventRequestID] {
            return measuredRequestAliases[measuredRequestID] == eventRequestID
                ? measuredRequestID : eventRequestID
        }
        guard bindAutomaticRequest,
              pending[eventRequestID] == nil,
              let measuredRequestID = currentRequestID,
              let request = pending[measuredRequestID],
              !request.fake else {
            return eventRequestID
        }
        if let priorAutomaticRequestID = measuredRequestAliases[measuredRequestID] {
            guard priorAutomaticRequestID != eventRequestID else {
                return measuredRequestID
            }
            resetAutomaticLifecycle(requestID: measuredRequestID)
        }
        automaticRequestAliases[eventRequestID] = measuredRequestID
        measuredRequestAliases[measuredRequestID] = eventRequestID
        return measuredRequestID
    }

    private func isRetiredAutomaticRequest(_ eventRequestID: String) -> Bool {
        guard let measuredRequestID = automaticRequestAliases[eventRequestID] else {
            return false
        }
        return measuredRequestAliases[measuredRequestID] != eventRequestID
    }

    private func resetAutomaticLifecycle(requestID: String) {
        guard var request = pending[requestID] else { return }
        let preservedCountKeys: Set<String> = [
            "degraded_events",
            "error_events",
            "knowledge_index_readiness_attested",
            "no_evidence_turn",
            "remote_final_correlation_checks",
            "remote_transcript_final_count",
            "scanner_verification_missing",
            "service_degraded_at_start",
            "stale_ui_updates",
        ]
        for key in request.counts.keys
        where !preservedCountKeys.contains(key) && !key.hasPrefix("language_") {
            request.counts[key] = 0
        }
        request.completion = nil
        request.stageNanos.removeAll()
        request.retrievalSourceIDs = nil
        request.evidenceSourceIDs = nil
        request.retrievalQuerySHA256 = nil
        request.retrievalSnapshotSHA256 = nil
        request.retrievalDenseTopScore = nil
        request.retrievalSparseTopScore = nil
        request.retrievalGatePassed = nil
        request.firstCompleteSentenceNanos = nil
        request.degraded = request.counts["service_degraded_at_start", default: 0] > 0
            || request.counts["degraded_events", default: 0] > 0
            || request.counts["error_events", default: 0] > 0
        request.citationIntegrityFailed = false
        request.fabricatedCitationCount = 0
        pending[requestID] = request
        completed[requestID] = nil
        finalSignatures[requestID] = nil
    }

    private func countOtherRequest(
        eventRequestID: String,
        resolvedRequestID: String,
        key: String
    ) {
        guard automaticRequestAliases[eventRequestID] == nil else { return }
        for requestID in Array(pending.keys) where requestID != resolvedRequestID {
            update(requestID) { request in
                request.counts[key, default: 0] += 1
            }
        }
    }

    private func completeRequest(
        requestID: String,
        fallbackEndNanos: UInt64,
        status: String,
        removesPendingRequest: Bool = true
    ) {
        guard pending[requestID] != nil else { return }
        update(requestID) { request in
            request.completion = PendingCompletion(
                fallbackEndNanos: fallbackEndNanos,
                status: status,
                removesPendingRequest: removesPendingRequest
            )
        }
        guard snapshotRequest(
            requestID: requestID,
            fallbackEndNanos: fallbackEndNanos,
            status: status
        ) else {
            return
        }
        if removesPendingRequest {
            pending[requestID] = nil
        }
    }

    @discardableResult
    private func snapshotRequest(
        requestID: String,
        fallbackEndNanos: UInt64,
        status: String
    ) -> Bool {
        guard let request = pending[requestID],
              let startNanos = request.startNanos else {
            return false
        }
        let end = max(
            startNanos,
            request.firstCompleteSentenceNanos ?? fallbackEndNanos
        )
        var stages: [String: Double] = [
            "full_path": Double(end - startNanos) / 1_000_000,
        ]
        for (stage, timestamp) in request.stageNanos where timestamp >= startNanos {
            stages[stage] = Double(timestamp - startNanos) / 1_000_000
        }
        completed[requestID] = NativeRequestRecord(
            correlationID: request.correlationID,
            lastValidRemoteSampleNanos: startNanos,
            firstCompleteSpeakableSentenceNanos: end,
            stageDurationsMilliseconds: stages,
            providerIDs: request.providerIDs,
            modelIDs: request.modelIDs,
            counts: request.counts,
            fake: request.fake,
            status: request.citationIntegrityFailed ? "failed" : status,
            degraded: request.degraded || request.citationIntegrityFailed
                || status != "complete",
            fabricatedCitationCount: request.fabricatedCitationCount,
            scannerFindingCount: request.scannerFindingCount,
            retrievalQuerySHA256: request.retrievalQuerySHA256,
            retrievalSnapshotSHA256: request.retrievalSnapshotSHA256,
            retrievalDenseTopScore: request.retrievalDenseTopScore,
            retrievalSparseTopScore: request.retrievalSparseTopScore,
            retrievalGatePassed: request.retrievalGatePassed
        )
        return true
    }

    private func refreshCompletedRequest(requestID: String) {
        guard completed[requestID] != nil,
              let completion = pending[requestID]?.completion else {
            return
        }
        _ = snapshotRequest(
            requestID: requestID,
            fallbackEndNanos: completion.fallbackEndNanos,
            status: completion.status
        )
    }

    private static func auditSuggestion(
        _ value: SuggestionEvent,
        stage: SuggestionAuditStage,
        bindToLatencySample: Bool,
        renderedEvidenceCount: Int,
        request: inout PendingRequest
    ) {
        let prefix = stage.rawValue
        let sourceIDs = Set(value.knowledgeSourceIDs.map(\.rawValue))
        let evidence = request.evidenceSourceIDs
        let retrieval = request.retrievalSourceIDs
        let citationChecked = evidence != nil && retrieval != nil
        let citationMismatch = citationChecked && evidence != retrieval
        let fabricated = sourceIDs.subtracting(evidence ?? []).count
        let observedNoEvidence = sourceIDs.isEmpty
        let statusNoEvidence = value.evidenceStatus == .noKnowledgeEvidence
        let statusMismatch = observedNoEvidence != statusNoEvidence
        var noEvidenceMismatch = false
        if let expected = request.expectedNoEvidence {
            noEvidenceMismatch = observedNoEvidence != expected || statusNoEvidence != expected
            request.counts["\(prefix)_no_evidence_expectation_checks"] = 1
        }
        request.counts["\(prefix)_correctness_audits", default: 0] += 1
        request.counts["\(prefix)_citation_integrity_checks"] = citationChecked ? 1 : 0
        request.counts["\(prefix)_external_source_count"] = sourceIDs.count
        request.counts["\(prefix)_fabricated_citation_findings", default: 0] += fabricated
        request.counts["\(prefix)_no_evidence_expectation_mismatches", default: 0] +=
            noEvidenceMismatch ? 1 : 0
        request.counts["\(prefix)_evidence_status_mismatches", default: 0] +=
            statusMismatch ? 1 : 0
        request.counts["\(prefix)_degraded"] = max(
            request.counts["\(prefix)_degraded", default: 0],
            value.degraded ? 1 : 0
        )
        request.counts["\(prefix)_rendered_evidence_detail_count"] = renderedEvidenceCount
        request.fabricatedCitationCount += fabricated
        if bindToLatencySample {
            request.counts["latency_sample_provisional"] = stage == .provisional ? 1 : 0
            request.counts["latency_sample_final"] = stage == .final ? 1 : 0
            request.counts["citation_integrity_checks"] = citationChecked ? 1 : 0
            request.counts["external_source_count"] = sourceIDs.count
            request.counts["rendered_evidence_detail_count"] = renderedEvidenceCount
            request.counts["no_evidence_expectation_checks"] =
                request.expectedNoEvidence == nil ? 0 : 1
            request.counts["no_evidence_expectation_mismatches"] =
                noEvidenceMismatch ? 1 : 0
            request.counts["citation_evidence_mismatches"] = citationMismatch ? 1 : 0
        }
        let failed = !citationChecked || citationMismatch || fabricated > 0
            || noEvidenceMismatch || statusMismatch
        request.citationIntegrityFailed = request.citationIntegrityFailed || failed
        request.degraded = request.degraded || value.degraded || failed
        if fabricated > 0 {
            request.counts["fabricated_citation_findings", default: 0] += fabricated
        }
    }

    private static func finalSignature(_ value: SuggestionEvent) -> String {
        let data = (try? JSONEncoder().encode(SuggestionFinalSignaturePayload(value))) ?? Data()
        return SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

}

struct RuntimeIdentityMetadata {
    var providerIDs: [String: String]
    var modelIDs: [String: String]

    static func load(
        repositoryRoot: URL?,
        fixtureManifest: URL?,
        runtimeMode: RealEndpointRuntimeMode? = nil,
        llmProviderID: String,
        llmModelID: String
    ) throws -> RuntimeIdentityMetadata {
        var value = RuntimeIdentityMetadata(
            providerIDs: ["llm": llmProviderID],
            modelIDs: ["llm": llmModelID]
        )
        if runtimeMode == .sourceDebug {
            guard let repositoryRoot else {
                throw IntegrationDriverError.realEndpointRuntimeUnavailable
            }
            try value.mergeDebugRuntimeProfile(
                repositoryRoot.appendingPathComponent("config/debug-runtime-profile.json")
            )
        } else if let repositoryRoot {
            value.mergeRuntimeProfile(
                repositoryRoot.appendingPathComponent("config/runtime-profile.json")
            )
        }
        if let fixtureManifest { value.mergeIdentityMaps(fixtureManifest) }
        if runtimeMode == .sourceDebug, !value.hasCompleteRuntimeIdentity {
            throw IntegrationDriverError.realEndpointRuntimeUnavailable
        }
        return value
    }

    private var hasCompleteRuntimeIdentity: Bool {
        Set(providerIDs.keys).isSuperset(of: ["asr", "embedding", "vector_store", "llm"])
            && Set(modelIDs.keys).isSuperset(of: ["asr", "embedding", "llm"])
            && providerIDs.values.allSatisfy(Self.validIdentityValue)
            && modelIDs.values.allSatisfy(Self.validIdentityValue)
    }

    private mutating func mergeDebugRuntimeProfile(_ url: URL) throws {
        guard let object = Self.object(url),
              let profile = object["profile"] as? [String: Any] else {
            throw IntegrationDriverError.realEndpointRuntimeUnavailable
        }
        mergeProfile(profile)
    }

    private mutating func mergeRuntimeProfile(_ url: URL) {
        guard let object = Self.object(url) else { return }
        mergeProfile(object)
    }

    private mutating func mergeProfile(_ object: [String: Any]) {
        if let asr = object["asr"] as? [String: Any] {
            merge(stage: "asr", object: asr)
        }
        if let embedding = object["embedding"] as? [String: Any] {
            merge(stage: "embedding", object: embedding)
        }
        if let vector = object["vector_store"] as? [String: Any],
           let provider = vector["provider"] as? String, !provider.isEmpty {
            providerIDs["vector_store"] = provider
        }
    }

    private mutating func mergeIdentityMaps(_ url: URL) {
        guard let object = Self.object(url) else { return }
        if let providers = object["provider_ids"] as? [String: String] {
            providerIDs.merge(providers) { _, fixture in fixture }
        }
        if let models = object["model_ids"] as? [String: String] {
            modelIDs.merge(models) { _, fixture in fixture }
        }
    }

    private mutating func merge(stage: String, object: [String: Any]) {
        if let provider = object["provider"] as? String, !provider.isEmpty {
            providerIDs[stage] = provider
        }
        if let model = object["model_id"] as? String, !model.isEmpty {
            modelIDs[stage] = model
        }
    }

    private static func object(_ url: URL) -> [String: Any]? {
        guard let data = try? Data(contentsOf: url),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return nil
        }
        return object
    }

    private static func validIdentityValue(_ value: String) -> Bool {
        !value.isEmpty && value == value.trimmingCharacters(in: .whitespacesAndNewlines)
    }
}

struct DriverRuntimeWorkspace {
    let root: URL
    let knowledgeRoot: URL
    let meetingOutputRoot: URL
    let modelRoot: URL
    let identityRootUUID: UUID
    let identityProofSHA256: String
    let ownsModelRoot: Bool

    init(
        runtimeMode: RealEndpointRuntimeMode?,
        applicationSupportRoot: URL? = nil
    ) throws {
        let fileManager = FileManager.default
        let identityRootUUID = UUID()
        self.identityRootUUID = identityRootUUID
        identityProofSHA256 = Self.sha256(identityRootUUID.uuidString)
        root = fileManager.temporaryDirectory
            .appendingPathComponent("ai-meeting-copilot-driver-\(UUID().uuidString)", isDirectory: true)
        knowledgeRoot = root.appendingPathComponent("knowledge", isDirectory: true)
        meetingOutputRoot = root.appendingPathComponent("meetings", isDirectory: true)
        let applicationSupport = try applicationSupportRoot ?? fileManager.url(
            for: .applicationSupportDirectory,
            in: .userDomainMask,
            appropriateFor: nil,
            create: true
        )
        if runtimeMode == .bundledRelease {
            modelRoot = applicationSupport
                .appendingPathComponent("AI Meeting Copilot", isDirectory: true)
                .appendingPathComponent("models", isDirectory: true)
            ownsModelRoot = false
        } else {
            modelRoot = applicationSupport
                .appendingPathComponent("AI Meeting Copilot", isDirectory: true)
                .appendingPathComponent("IntegrationDriver", isDirectory: true)
                .appendingPathComponent(UUID().uuidString, isDirectory: true)
                .appendingPathComponent("models", isDirectory: true)
            ownsModelRoot = true
        }
        try fileManager.createDirectory(at: knowledgeRoot, withIntermediateDirectories: true)
        try fileManager.createDirectory(at: meetingOutputRoot, withIntermediateDirectories: true)
        if ownsModelRoot {
            try fileManager.createDirectory(at: modelRoot, withIntermediateDirectories: true)
        }
    }

    func configurationCommand(
        providerID: String?,
        baseURL: String,
        modelID: String,
        adaptiveQualityEnabled: Bool
    ) throws -> ClientCommand {
        let canonicalKnowledge = try KnowledgeRootPathCanonicalizer.canonicalDirectoryURL(
            knowledgeRoot
        )
        return try .configureRuntime(
            knowledgeRoot: canonicalKnowledge.path,
            knowledgeRootIdentity: KnowledgeRootIdentity(
                rootUUID: identityRootUUID,
                volumeUUID: nil,
                identityKind: .launchFallback,
                identityProofSHA256: identityProofSHA256,
                canonicalPathSHA256: Self.sha256(
                    canonicalKnowledge.path.precomposedStringWithCanonicalMapping
                )
            ),
            meetingOutputRoot: meetingOutputRoot.resolvingSymlinksInPath().standardizedFileURL.path,
            modelRoot: modelRoot.resolvingSymlinksInPath().standardizedFileURL.path,
            llm: .v1(
                providerID: providerID ?? "scripted-streaming-fake",
                baseURL: baseURL,
                modelID: modelID,
                contextWindowTokens: 8_192,
                connectTimeoutMilliseconds: 300,
                totalTimeoutMilliseconds: RealEndpointTurnBoundary
                    .initialCloudDeadlineMilliseconds,
                credentialReferenceID: providerID ?? "no-cloud-credential"
            ),
            adaptiveQualityEnabled: adaptiveQualityEnabled
        )
    }

    func remove() {
        try? FileManager.default.removeItem(at: root)
        if ownsModelRoot {
            try? FileManager.default.removeItem(at: modelRoot.deletingLastPathComponent())
        }
    }

    private static func sha256(_ value: String) -> String {
        SHA256.hash(data: Data(value.utf8)).map { String(format: "%02x", $0) }.joined()
    }
}

private struct RealEndpointSettings {
    static let endpointEnvironmentKey = "AI_MEETING_COPILOT_ENDPOINT_BASE_URL"
    static let modelEnvironmentKey = "AI_MEETING_COPILOT_MODEL_ID"

    let baseURL: URL
    let modelID: String

    static func load(
        environment: [String: String] = ProcessInfo.processInfo.environment
    ) throws -> RealEndpointSettings {
        guard let endpointText = environment[endpointEnvironmentKey],
              let endpoint = URL(string: endpointText),
              endpoint.scheme?.lowercased() == "https",
              let host = endpoint.host?.lowercased(),
              !host.isEmpty,
              !["localhost", "127.0.0.1", "::1"].contains(host),
              endpoint.user == nil,
              endpoint.password == nil,
              endpoint.query == nil,
              endpoint.fragment == nil,
              let model = environment[modelEnvironmentKey],
              !model.isEmpty,
              model == model.trimmingCharacters(in: .whitespacesAndNewlines),
              model.utf8.count <= 256,
              !model.unicodeScalars.contains(where: {
                  CharacterSet.controlCharacters.contains($0)
              })
        else {
            throw IntegrationDriverError.realEndpointConfigurationUnavailable
        }
        return RealEndpointSettings(baseURL: endpoint, modelID: model)
    }
}

enum RealEndpointRuntimePreflight {
    static func validate(
        mode: RealEndpointRuntimeMode,
        repositoryRoot: URL?,
        applicationSupportRoot: URL? = nil
    ) throws {
        let fileManager = FileManager.default
        switch mode {
        case .sourceDebug:
#if DEBUG
            guard let repositoryRoot,
                  repositoryRoot.path.hasPrefix("/"),
                  directoryExists(repositoryRoot.appendingPathComponent(
                    "python-service", isDirectory: true
                  )),
                  validDebugProfile(repositoryRoot.appendingPathComponent(
                    "config/debug-runtime-profile.json", isDirectory: false
                  )) else {
                throw IntegrationDriverError.realEndpointRuntimeUnavailable
            }
#else
            throw IntegrationDriverError.realEndpointRuntimeUnavailable
#endif
        case .bundledRelease:
            guard repositoryRoot == nil else {
                throw IntegrationDriverError.realEndpointRuntimeUnavailable
            }
            let applicationSupport: URL
            if let applicationSupportRoot {
                applicationSupport = applicationSupportRoot
            } else {
                guard let resolved = try? fileManager.url(
                    for: .applicationSupportDirectory,
                    in: .userDomainMask,
                    appropriateFor: nil,
                    create: false
                ) else {
                    throw IntegrationDriverError.realEndpointRuntimeUnavailable
                }
                applicationSupport = resolved
            }
            let modelRoot = applicationSupport
                .appendingPathComponent("AI Meeting Copilot", isDirectory: true)
                .appendingPathComponent("models", isDirectory: true)
            guard directoryExists(modelRoot) else {
                throw IntegrationDriverError.realEndpointRuntimeUnavailable
            }
        }
    }

    private static func validDebugProfile(_ url: URL) -> Bool {
        guard FileManager.default.isReadableFile(atPath: url.path),
              let data = try? Data(contentsOf: url),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              Set(object.keys) == Set([
                "schema_version", "validation_status", "usage_scope", "profile", "artifacts",
              ]),
              object["schema_version"] as? Int == 1,
              object["validation_status"] as? String == "provisional_unvalidated",
              object["usage_scope"] as? String == "debug_source_only",
              let profile = object["profile"] as? [String: Any],
              validIdentityComponent(profile["asr"]),
              validIdentityComponent(profile["embedding"]),
              let vectorStore = profile["vector_store"] as? [String: Any],
              let vectorProvider = vectorStore["provider"] as? String,
              !vectorProvider.isEmpty,
              object["artifacts"] is [String: Any] else {
            return false
        }
        return true
    }

    private static func validIdentityComponent(_ value: Any?) -> Bool {
        guard let component = value as? [String: Any],
              let provider = component["provider"] as? String,
              let modelID = component["model_id"] as? String else {
            return false
        }
        return !provider.isEmpty && !modelID.isEmpty
    }

    private static func directoryExists(_ url: URL) -> Bool {
        var isDirectory: ObjCBool = false
        return FileManager.default.fileExists(atPath: url.path, isDirectory: &isDirectory)
            && isDirectory.boolValue
    }
}

private enum RealEndpointLaunchSelection {
    static func resolve(
        mode: RealEndpointRuntimeMode,
        repositoryRoot: URL?
    ) throws -> ServiceLaunchSpec {
        try RealEndpointRuntimePreflight.validate(
            mode: mode,
            repositoryRoot: repositoryRoot
        )
        switch mode {
        case .sourceDebug:
            guard let repositoryRoot else {
                throw IntegrationDriverError.realEndpointRuntimeUnavailable
            }
            do {
                return try ServiceLaunchSpec.source(repositoryRoot: repositoryRoot)
            } catch {
                throw IntegrationDriverError.realEndpointRuntimeUnavailable
            }
        case .bundledRelease:
            do {
                return try ServiceLaunchSpec.bundled()
            } catch {
                throw IntegrationDriverError.bundledReleaseHarnessUnavailable
            }
        }
    }
}

private struct DeterministicFixtureManifest: Decodable {
    let schemaVersion: Int
    let fixtureKind: String
    let providerIDs: [String: String]
    let modelIDs: [String: String]

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version"
        case fixtureKind = "fixture_kind"
        case providerIDs = "provider_ids"
        case modelIDs = "model_ids"
    }

    static func load(_ url: URL?) throws -> DeterministicFixtureManifest {
        guard let url,
              let data = try? Data(contentsOf: url),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              Set(object.keys) == Set([
                  "schema_version", "fixture_kind", "provider_ids", "model_ids",
              ]),
              let value = try? JSONDecoder().decode(DeterministicFixtureManifest.self, from: data),
              value.schemaVersion == 1,
              value.fixtureKind == "native_full_stack_fake_v1",
              value.providerIDs == Self.expectedProviderIDs,
              value.modelIDs == Self.expectedModelIDs else {
            throw IntegrationDriverError.deterministicFixtureManifestInvalid
        }
        return value
    }

    private static let expectedProviderIDs = [
        "asr": "fake-selected-asr",
        "embedding": "fake-selected-embedding",
        "llm": "scripted-streaming-fake",
        "vector_store": "qdrant-client-local",
    ]

    private static let expectedModelIDs = [
        "asr": "fake-selected-asr-model",
        "embedding": "fake-selected-bilingual-model",
        "llm": "scripted-streaming-model",
    ]
}
