import CopilotAudio
import CopilotCore
import CopilotFeature
import CopilotIPC
import CopilotPlatform
import CopilotSupervisor
import CryptoKit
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
        scannerFindingCount: Int
    ) {
        precondition(!correlationID.isEmpty && correlationID.count <= 128)
        precondition(firstCompleteSpeakableSentenceNanos >= lastValidRemoteSampleNanos)
        precondition(["complete", "failed", "cancelled"].contains(status))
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
    }
}

public struct ScenarioExecutionResult: Sendable, Equatable {
    public let measurement: ScenarioMeasurement
    public let requests: [NativeRequestRecord]
    public let runtimeIdentity: IntegrationRuntimeIdentity

    public init(
        measurement: ScenarioMeasurement,
        requests: [NativeRequestRecord],
        runtimeIdentity: IntegrationRuntimeIdentity
    ) {
        self.measurement = measurement
        self.requests = requests
        self.runtimeIdentity = runtimeIdentity
    }
}

public protocol IntegrationRequestScenarioExecuting: IntegrationScenarioExecuting {
    var measuredRequestsPerExecution: Int { get }
    var reportProviderID: String? { get }
    var reportFixtureManifestSHA256: String? { get }
    func execute(
        _ scenario: IntegrationScenario,
        requestCount: Int
    ) async throws -> ScenarioExecutionResult
}

public extension IntegrationRequestScenarioExecuting {
    var reportFixtureManifestSHA256: String? { nil }
}

public struct IntegrationReport: Codable, Equatable, Sendable {
    public let providerID: String
    public let fixtureManifestSHA256: String?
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

    enum CodingKeys: String, CodingKey {
        case providerID = "provider_id"
        case fixtureManifestSHA256 = "fixture_manifest_sha256"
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
    }

    public func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(providerID, forKey: .providerID)
        try container.encodeIfPresent(
            fixtureManifestSHA256,
            forKey: .fixtureManifestSHA256
        )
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
        for selected in scenarios {
            for _ in 0..<5 {
                _ = try await requestExecutor.execute(selected, requestCount: 1)
            }
        }
        var measurements: [ScenarioMeasurement] = []
        var requests: [NativeRequestRecord] = []
        var runtimeIdentity: IntegrationRuntimeIdentity?
        for _ in 0..<repetitions {
            for selected in scenarios {
                let result = try await requestExecutor.execute(
                    selected,
                    requestCount: requestExecutor.measuredRequestsPerExecution
                )
                measurements.append(result.measurement)
                requests.append(contentsOf: result.requests)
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
            requests: requests
        )
    }

    private func percentile95(_ values: [Double]) -> Double? {
        guard !values.isEmpty else { return nil }
        let sorted = values.sorted()
        let index = min(sorted.count - 1, Int(ceil(Double(sorted.count) * 0.95)) - 1)
        return sorted[index]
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
    public let turns: Int
    public let report: URL?
    public let failureReport: URL?

    public var repositoryRoot: URL? {
        guard let serviceRoot else { return nil }
        return serviceRoot.lastPathComponent == "python-service"
            ? serviceRoot.deletingLastPathComponent() : serviceRoot
    }

    public static func parse(_ arguments: [String]) throws -> IntegrationDriverOptions {
        let allowed = Set([
            "--service-root", "--scenario", "--repetitions", "--fixture-manifest",
            "--provider-id", "--keychain-service", "--runtime-mode", "--turns",
            "--report", "--failure-report",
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
        let repetitions = try positiveInteger(values["--repetitions"] ?? "1")
        let turns = try positiveInteger(values["--turns"] ?? "1")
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
               || values["--fixture-manifest"] == nil
               || values["--failure-report"] == nil) {
            throw IntegrationDriverError.credentialReferenceRequired
        }
        if scenario == .realEndpoint {
            guard let runtimeMode else { throw IntegrationDriverError.invalidArguments }
            switch runtimeMode {
            case .sourceDebug:
#if DEBUG
                guard values["--service-root"] != nil else {
                    throw IntegrationDriverError.invalidArguments
                }
#else
                throw IntegrationDriverError.invalidArguments
#endif
            case .bundledRelease:
                guard values["--service-root"] == nil else {
                    throw IntegrationDriverError.invalidArguments
                }
            }
        } else if runtimeMode != nil || values["--failure-report"] != nil {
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
            turns: turns,
            report: values["--report"].map {
                URL(fileURLWithPath: $0, isDirectory: false).standardizedFileURL
            },
            failureReport: values["--failure-report"].map {
                URL(fileURLWithPath: $0, isDirectory: false).standardizedFileURL
            }
        )
    }

    private static func positiveInteger(_ value: String) throws -> Int {
        guard let parsed = Int(value), parsed > 0 else {
            throw IntegrationDriverError.invalidArguments
        }
        return parsed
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
            case .invalidResult:
                errorCode = "credential_store_invalid_result"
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
        default:
            errorCode = "native_driver_failed"
        }
    }
}

public final class SupervisorScenarioExecutor: IntegrationRequestScenarioExecuting, @unchecked Sendable {
    private let options: IntegrationDriverOptions
    private let credentialStore: CredentialStore
    private let fixtureMetadataLock = NSLock()
    private var cachedRealEndpointFixture: AuthorizedRealEndpointFixture?
    private var verifiedFixtureManifestSHA256: String?

    public init(
        options: IntegrationDriverOptions,
        credentialStore: CredentialStore = CredentialStore()
    ) {
        self.options = options
        self.credentialStore = credentialStore
    }

    public var measuredRequestsPerExecution: Int { options.turns }
    public var reportProviderID: String? { options.providerID ?? "scripted-streaming-fake" }
    public var reportFixtureManifestSHA256: String? {
        fixtureMetadataLock.lock()
        defer { fixtureMetadataLock.unlock() }
        return verifiedFixtureManifestSHA256
    }

    public func execute(_ scenario: IntegrationScenario) async throws -> ScenarioMeasurement {
        try await execute(scenario, requestCount: options.turns).measurement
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
            guard let providerID = options.providerID,
                  let keychainService = options.keychainService else {
                throw IntegrationDriverError.realEndpointUnavailable
            }
            var secret = try credentialStore.load(.init(
                service: keychainService,
                account: providerID
            ))
            defer {
                if let byteCount = secret?.count {
                    secret?.resetBytes(in: 0..<byteCount)
                }
            }
            guard secret != nil else {
                throw IntegrationDriverError.realEndpointUnavailable
            }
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
        let runtimeIdentity = RuntimeIdentityMetadata.load(
            repositoryRoot: options.repositoryRoot,
            fixtureManifest: options.fixtureManifest,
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
                credentialReferenceID: keychainService,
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
                    credentialReferenceID: keychainService,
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
                    let requestID = "native-\(UUID().uuidString.lowercased())-\(turn)"
                    let lastRemoteSampleNanos = Self.monotonicNanos()
                    let remoteSequence = nextAudioSequence
                    requestIDs.append(requestID)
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
                        continue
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
                    }
                    let firstRemoteSequence = nextAudioSequence
                    let streamedRemote = try await streamPCM(
                        turn.remoteAudio.loadPCM(),
                        channel: .remote,
                        client: client,
                        startingSequence: nextAudioSequence
                    )
                    nextAudioSequence = streamedRemote.nextSequence
                    let lastRemoteSampleNanos = streamedRemote.sampleEndNanos
                    let requestID = Self.realRequestID(turnID: turn.turnID)
                    requestIDs.append(requestID)
                    await events.beginRequest(
                        requestID: requestID,
                        startNanos: lastRemoteSampleNanos,
                        providerIDs: runtimeIdentity.providerIDs,
                        modelIDs: runtimeIdentity.modelIDs,
                        fake: false,
                        languageCountKey: turn.language.countKey,
                        noEvidence: turn.noEvidence
                    )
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
                        await client.setCurrentRequestID(nil)
                        continue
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
                }
            case .allDeterministic:
                throw IntegrationDriverError.invalidArguments
            }
            let duplicateFinalCount = await events.duplicateSuggestionFinalCount
            guard duplicateFinalCount == 0 else {
                throw IntegrationDriverError.scenarioInvariantViolation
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
            await supervisor.stop()
            let readyMilliseconds = milliseconds(ready)
            let requestRecords = await events.records(requestIDs: requestIDs)
            return ScenarioExecutionResult(
                measurement: ScenarioMeasurement(
                    readyMilliseconds: readyMilliseconds,
                    recoveryMilliseconds: recoveryMilliseconds == 0
                        ? readyMilliseconds : recoveryMilliseconds
                ),
                requests: requestRecords,
                runtimeIdentity: endpointRuntimeIdentity
            )
        } catch {
            await client.close()
            await supervisor.stop()
            throw error
        }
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
        for _ in 0..<200 {
            if await events.hasCompletedRequest(requestID: requestID) { return true }
            try await Task.sleep(for: .milliseconds(10))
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

private enum StartupBarrierObservation: Equatable, Sendable {
    case pending
    case accepted
    case knowledgeIndexNotReady
    case failed
}

private actor ScenarioEventRecorder {
    private struct StartupBarrier {
        let heartbeatID: String
        var acknowledged = false
        var errorCodes: [String] = []
    }

    private struct PendingRequest {
        let correlationID: String
        let startNanos: UInt64
        let providerIDs: [String: String]
        let modelIDs: [String: String]
        let fake: Bool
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
            "retrieval_generations": 0,
            "retrieval_status_events": 0,
            "stale_ui_updates": 0,
            "generation_delta_events": 0,
            "generation_final_events": 0,
        ]
        var retrievalSourceIDs: Set<String>?
        var evidenceSourceIDs: Set<String>?
        var expectedNoEvidence: Bool?
        var firstCompleteSentenceNanos: UInt64?
        var degraded = false
        var citationIntegrityFailed = false
        var fabricatedCitationCount = 0
        var scannerFindingCount = 0
    }

    private(set) var resetAcknowledgementCount = 0
    private(set) var duplicateSuggestionFinalCount = 0
    private var remoteTranscriptFinalRanges: [(start: UInt64, end: UInt64)] = []
    private var pending: [String: PendingRequest] = [:]
    private var completed: [String: NativeRequestRecord] = [:]
    private var currentRequestID: String?
    private var serviceDegraded = false
    private var knowledgeIndexReadinessAttested = false
    private var renderedState = SuggestionState()
    private var startupBarrier: StartupBarrier?

    func beginRequest(
        requestID: String,
        startNanos: UInt64,
        providerIDs: [String: String],
        modelIDs: [String: String],
        fake: Bool,
        languageCountKey: String?,
        noEvidence: Bool?
    ) {
        precondition(pending[requestID] == nil && completed[requestID] == nil)
        var request = PendingRequest(
            correlationID: requestID,
            startNanos: startNanos,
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
            request.degraded = true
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
                remoteTranscriptFinalRanges.append((
                    start: value.startSequence,
                    end: value.endSequence
                ))
                SuggestionReducer.reduce(&renderedState, .remoteSpeechStarted)
                SuggestionReducer.reduce(&renderedState, .transcriptFinal(value.text))
            }
        case let .retrievalStatus(value):
            if value.status == .started {
                currentRequestID = value.requestID
                SuggestionReducer.reduce(
                    &renderedState,
                    .requestStarted(requestID: value.requestID)
                )
            }
            update(value.requestID) { request in
                request.counts["retrieval_status_events", default: 0] += 1
                switch value.status {
                case .started:
                    request.counts["query_embedding_calls", default: 0] += 1
                    request.counts["retrieval_generations", default: 0] += 1
                    request.stageNanos["retrieval_started"] =
                        request.stageNanos["retrieval_started"] ?? now
                case .complete:
                    request.retrievalSourceIDs = Set(value.knowledgeSourceIDs.map(\.rawValue))
                    request.stageNanos["retrieval_complete"] =
                        request.stageNanos["retrieval_complete"] ?? now
                case .unavailable:
                    request.retrievalSourceIDs = Set(value.knowledgeSourceIDs.map(\.rawValue))
                    request.stageNanos["retrieval_unavailable"] =
                        request.stageNanos["retrieval_unavailable"] ?? now
                    request.degraded = true
                }
            }
        case let .evidenceDetail(value):
            let sourceIDs = Set(value.sources.map { $0.sourceID.rawValue })
            update(value.requestID) { request in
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
            SuggestionReducer.reduce(&renderedState, .suggestionDelta(value))
            update(value.requestID) { request in
                request.counts["generation_delta_events", default: 0] += 1
                request.stageNanos["first_suggestion_delta"] =
                    request.stageNanos["first_suggestion_delta"] ?? now
                if request.firstCompleteSentenceNanos == nil,
                   Self.containsCompleteSentence(value.text) {
                    request.firstCompleteSentenceNanos = now
                    request.stageNanos["first_complete_sentence"] = now
                }
                request.degraded = request.degraded || value.degraded
            }
        case let .suggestionFinal(value):
            if completed[value.requestID] != nil {
                duplicateSuggestionFinalCount += 1
                return
            }
            guard !value.text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
                update(value.requestID) { request in
                    request.counts["empty_final_events", default: 0] += 1
                    request.degraded = true
                }
                return
            }
            let suggestionSourceIDs = Set(value.knowledgeSourceIDs.map(\.rawValue))
            update(value.requestID) { request in
                request.counts["generation_final_events", default: 0] += 1
                request.counts["external_source_count"] = suggestionSourceIDs.count
                let evidenceSourceIDs = request.evidenceSourceIDs ?? []
                request.fabricatedCitationCount = suggestionSourceIDs
                    .subtracting(evidenceSourceIDs).count
                if let retrievalSourceIDs = request.retrievalSourceIDs,
                   request.evidenceSourceIDs != nil {
                    request.counts["citation_integrity_checks"] = 1
                    if retrievalSourceIDs != evidenceSourceIDs {
                        request.counts["citation_evidence_mismatches"] = 1
                        request.degraded = true
                        request.citationIntegrityFailed = true
                    }
                }
                if request.fabricatedCitationCount > 0 {
                    request.counts["fabricated_citation_findings"] =
                        request.fabricatedCitationCount
                    request.degraded = true
                    request.citationIntegrityFailed = true
                }
                if let expectedNoEvidence = request.expectedNoEvidence {
                    request.counts["no_evidence_expectation_checks"] = 1
                    if suggestionSourceIDs.isEmpty != expectedNoEvidence {
                        request.counts["no_evidence_expectation_mismatches"] = 1
                        request.degraded = true
                        request.citationIntegrityFailed = true
                    }
                }
                request.stageNanos["suggestion_final"] = now
                if request.firstCompleteSentenceNanos == nil {
                    request.firstCompleteSentenceNanos = now
                    request.stageNanos["first_complete_sentence"] = now
                }
                request.degraded = request.degraded || value.degraded
            }
            SuggestionReducer.reduce(&renderedState, .suggestionFinal(value))
            update(value.requestID) { request in
                request.counts["rendered_evidence_detail_count"] =
                    renderedState.currentRequestID == value.requestID
                        ? renderedState.externalSourceCount : 0
            }
            completeRequest(requestID: value.requestID, fallbackEndNanos: now, status: "complete")
        case let .health(value):
            serviceDegraded = value.status == .degraded
        case let .heartbeatAck(value):
            if startupBarrier?.heartbeatID == value.heartbeatID {
                startupBarrier?.acknowledged = true
            }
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
            $0.end >= startSequence && $0.start <= endSequence
        }
    }

    func markRemoteTranscriptCorrelation(requestID: String) {
        update(requestID) { request in
            request.counts["remote_final_correlation_checks"] = 1
        }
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

    private func completeRequest(
        requestID: String,
        fallbackEndNanos: UInt64,
        status: String
    ) {
        guard let request = pending.removeValue(forKey: requestID) else { return }
        let end = max(
            request.startNanos,
            request.firstCompleteSentenceNanos ?? fallbackEndNanos
        )
        var stages: [String: Double] = [
            "full_path": Double(end - request.startNanos) / 1_000_000,
        ]
        for (stage, timestamp) in request.stageNanos where timestamp >= request.startNanos {
            stages[stage] = Double(timestamp - request.startNanos) / 1_000_000
        }
        completed[requestID] = NativeRequestRecord(
            correlationID: request.correlationID,
            lastValidRemoteSampleNanos: request.startNanos,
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
            scannerFindingCount: request.scannerFindingCount
        )
    }

    private static func containsCompleteSentence(_ text: String) -> Bool {
        !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && text.contains { ".?!。！？".contains($0) }
    }
}

private struct RuntimeIdentityMetadata {
    var providerIDs: [String: String]
    var modelIDs: [String: String]

    static func load(
        repositoryRoot: URL?,
        fixtureManifest: URL?,
        llmProviderID: String,
        llmModelID: String
    ) -> RuntimeIdentityMetadata {
        var value = RuntimeIdentityMetadata(
            providerIDs: ["llm": llmProviderID],
            modelIDs: ["llm": llmModelID]
        )
        if let repositoryRoot {
            value.mergeRuntimeProfile(
                repositoryRoot.appendingPathComponent("config/runtime-profile.json")
            )
        }
        if let fixtureManifest { value.mergeIdentityMaps(fixtureManifest) }
        return value
    }

    private mutating func mergeRuntimeProfile(_ url: URL) {
        guard let object = Self.object(url) else { return }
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
        credentialReferenceID: String?,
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
                totalTimeoutMilliseconds: 1_500,
                credentialReferenceID: credentialReferenceID ?? "no-cloud-credential"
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
              object["profile"] is [String: Any],
              object["artifacts"] is [String: Any] else {
            return false
        }
        return true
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
