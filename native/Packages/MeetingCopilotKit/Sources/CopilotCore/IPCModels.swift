import Foundation

public enum AudioChannel: String, Codable, Equatable, Sendable {
    case remote
    case me
}

public enum AudioFrameFlag: UInt16, Codable, Equatable, Sendable {
    case replay = 0x0001
    case noTrigger = 0x0002
    case discontinuity = 0x0004
}

public struct AudioFrameHeader: Codable, Equatable, Sendable {
    public let channel: AudioChannel
    public let flags: UInt16
    public let sequence: UInt64
    public let captureMonotonicNanos: UInt64
    public let sampleCount: UInt32
    public let payloadBytes: UInt32
    enum CodingKeys: String, CodingKey {
        case channel, flags, sequence
        case captureMonotonicNanos = "capture_monotonic_ns"
        case sampleCount = "sample_count", payloadBytes = "payload_bytes"
    }

    public init(
        channel: AudioChannel,
        flags: UInt16,
        sequence: UInt64,
        captureMonotonicNanos: UInt64,
        sampleCount: UInt32,
        payloadBytes: UInt32
    ) {
        self.channel = channel
        self.flags = flags
        self.sequence = sequence
        self.captureMonotonicNanos = captureMonotonicNanos
        self.sampleCount = sampleCount
        self.payloadBytes = payloadBytes
    }
}

public enum KnowledgeSourceID: String, Codable, Equatable, Sendable {
    case s1 = "S1", s2 = "S2", s3 = "S3", s4 = "S4", s5 = "S5"
}

public enum MeetingReferenceID: String, Codable, Equatable, Sendable {
    case m1 = "M1", m2 = "M2", m3 = "M3", m4 = "M4"
}

public enum EvidenceStatus: String, Codable, Equatable, Sendable {
    case grounded
    case noKnowledgeEvidence = "no_knowledge_evidence"
}

public enum GenerationPass: String, Codable, Equatable, Sendable {
    case initial
    case quality
}

public enum GenerationOrigin: String, Codable, Equatable, Sendable {
    case localProvisional = "local_provisional"
    case cloudStreaming = "cloud_streaming"
    case cloudGrounded = "cloud_grounded"
    case localGroundingFallback = "local_grounding_fallback"
    case localRetrievalFallback = "local_retrieval_fallback"
    case localInputFallback = "local_input_fallback"
}

public enum AudioResetReason: String, Codable, Equatable, Sendable {
    case replayOverflow = "replay_overflow"
    case captureOverrun = "capture_overrun"
    case deviceChange = "device_change"
    case clockDiscontinuity = "clock_discontinuity"
}

public enum KnowledgeRootIdentityKind: String, Codable, Equatable, Sendable {
    case documentIdentifier = "document_identifier"
    case launchFallback = "launch_fallback"
}

public enum HealthStatus: String, Codable, Equatable, Sendable {
    case operational
    case degraded
}

public enum RetrievalStatus: String, Codable, Equatable, Sendable {
    case started
    case complete
    case unavailable
}

public struct SequenceCursor: Codable, Equatable, Sendable {
    public let sessionID: UUID
    public let sequence: UInt64
    enum CodingKeys: String, CodingKey { case sessionID = "session_id", sequence }
}

public struct FinalRevisionCursor: Codable, Equatable, Sendable {
    public let sessionID: UUID
    public let utteranceID: String
    public let revision: UInt64
    public let endSequence: UInt64
    enum CodingKeys: String, CodingKey {
        case sessionID = "session_id", utteranceID = "utterance_id", revision
        case endSequence = "end_sequence"
    }
}

public struct SuggestionCursor: Codable, Equatable, Sendable {
    public let sessionID: UUID
    public let triggerUtteranceID: String
    public let triggerRevision: UInt64
    public let endSequence: UInt64
    enum CodingKeys: String, CodingKey {
        case sessionID = "session_id", triggerUtteranceID = "trigger_utterance_id"
        case triggerRevision = "trigger_revision", endSequence = "end_sequence"
    }
}

public struct MeetingRef: Codable, Equatable, Sendable {
    public let refID: MeetingReferenceID
    public let sessionID: UUID
    public let utteranceID: String
    public let captureEndMonotonicNanos: UInt64
    public let channel: AudioChannel
    enum CodingKeys: String, CodingKey {
        case refID = "ref_id", sessionID = "session_id", utteranceID = "utterance_id"
        case captureEndMonotonicNanos = "capture_end_monotonic_ns", channel
    }
}

public struct TranscriptEvent: Codable, Equatable, Sendable {
    public let protocolVersion: Int
    public let type: String
    public let sessionID: UUID
    public let utteranceID: String
    public let revision: UInt64
    public let requestID: String?
    public let serviceEmittedMonotonicNanos: UInt64
    public let channel: AudioChannel
    public let startSequence: UInt64
    public let endSequence: UInt64
    public let captureStartMonotonicNanos: UInt64
    public let captureEndMonotonicNanos: UInt64
    public let text: String
    public let language: String
    public let confidence: Double
    public let interruptsCurrentRequest: Bool?
    public var shouldInterruptCurrentRequest: Bool { interruptsCurrentRequest ?? true }
    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, sessionID = "session_id"
        case utteranceID = "utterance_id", revision, requestID = "request_id"
        case serviceEmittedMonotonicNanos = "service_emitted_monotonic_ns", channel
        case startSequence = "start_sequence", endSequence = "end_sequence"
        case captureStartMonotonicNanos = "capture_start_monotonic_ns"
        case captureEndMonotonicNanos = "capture_end_monotonic_ns", text, language, confidence
        case interruptsCurrentRequest = "interrupts_current_request"
    }

    public func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(protocolVersion, forKey: .protocolVersion)
        try container.encode(type, forKey: .type)
        try container.encode(sessionID, forKey: .sessionID)
        try container.encode(utteranceID, forKey: .utteranceID)
        try container.encode(revision, forKey: .revision)
        if let requestID { try container.encode(requestID, forKey: .requestID) }
        else { try container.encodeNil(forKey: .requestID) }
        try container.encode(serviceEmittedMonotonicNanos, forKey: .serviceEmittedMonotonicNanos)
        try container.encode(channel, forKey: .channel)
        try container.encode(startSequence, forKey: .startSequence)
        try container.encode(endSequence, forKey: .endSequence)
        try container.encode(captureStartMonotonicNanos, forKey: .captureStartMonotonicNanos)
        try container.encode(captureEndMonotonicNanos, forKey: .captureEndMonotonicNanos)
        try container.encode(text, forKey: .text)
        try container.encode(language, forKey: .language)
        try container.encode(confidence, forKey: .confidence)
        try container.encodeIfPresent(
            interruptsCurrentRequest,
            forKey: .interruptsCurrentRequest
        )
    }
}

public struct SuggestionEvent: Codable, Equatable, Sendable {
    public let protocolVersion: Int
    public let type: String
    public let sessionID: UUID
    public let utteranceID: String
    public let revision: UInt64
    public let requestID: String
    public let serviceEmittedMonotonicNanos: UInt64
    public let text: String
    public let evidenceStatus: EvidenceStatus
    public let knowledgeSourceIDs: [KnowledgeSourceID]
    public let meetingRefs: [MeetingRef]
    public let degraded: Bool
    public let generationPass: GenerationPass
    public let generationOrigin: GenerationOrigin
    public let llmAttempted: Bool
    public let llmSucceeded: Bool
    public let endSequence: UInt64
    public let assemblyID: String?
    public let assemblyRevision: UInt64?
    public let assembledQuestion: String?
    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, sessionID = "session_id"
        case utteranceID = "utterance_id", revision, requestID = "request_id"
        case serviceEmittedMonotonicNanos = "service_emitted_monotonic_ns", text
        case evidenceStatus = "evidence_status", knowledgeSourceIDs = "knowledge_source_ids"
        case meetingRefs = "meeting_refs", degraded
        case generationPass = "generation_pass", generationOrigin = "generation_origin"
        case llmAttempted = "llm_attempted", llmSucceeded = "llm_succeeded"
        case endSequence = "end_sequence"
        case assemblyID = "assembly_id", assemblyRevision = "assembly_revision"
        case assembledQuestion = "assembled_question"
    }

    public func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(protocolVersion, forKey: .protocolVersion)
        try container.encode(type, forKey: .type)
        try container.encode(sessionID, forKey: .sessionID)
        try container.encode(utteranceID, forKey: .utteranceID)
        try container.encode(revision, forKey: .revision)
        try container.encode(requestID, forKey: .requestID)
        try container.encode(serviceEmittedMonotonicNanos, forKey: .serviceEmittedMonotonicNanos)
        try container.encode(text, forKey: .text)
        try container.encode(evidenceStatus, forKey: .evidenceStatus)
        try container.encode(knowledgeSourceIDs, forKey: .knowledgeSourceIDs)
        try container.encode(meetingRefs, forKey: .meetingRefs)
        try container.encode(degraded, forKey: .degraded)
        try container.encode(generationPass, forKey: .generationPass)
        try container.encode(generationOrigin, forKey: .generationOrigin)
        try container.encode(llmAttempted, forKey: .llmAttempted)
        try container.encode(llmSucceeded, forKey: .llmSucceeded)
        try container.encode(endSequence, forKey: .endSequence)
        try container.encodeIfPresent(assemblyID, forKey: .assemblyID)
        try container.encodeIfPresent(assemblyRevision, forKey: .assemblyRevision)
        try container.encodeIfPresent(assembledQuestion, forKey: .assembledQuestion)
    }
}

public extension SuggestionEvent {
    static func v1(
        type: String,
        sessionID: UUID,
        utteranceID: String,
        revision: UInt64,
        requestID: String,
        serviceEmittedMonotonicNanos: UInt64,
        text: String,
        evidenceStatus: EvidenceStatus,
        knowledgeSourceIDs: [KnowledgeSourceID] = [],
        meetingRefs: [MeetingRef] = [],
        degraded: Bool = false,
        generationPass: GenerationPass = .initial,
        generationOrigin: GenerationOrigin = .cloudGrounded,
        llmAttempted: Bool = true,
        llmSucceeded: Bool = true,
        endSequence: UInt64,
        assemblyID: String? = nil,
        assemblyRevision: UInt64? = nil,
        assembledQuestion: String? = nil
    ) -> SuggestionEvent {
        SuggestionEvent(
            protocolVersion: 1,
            type: type,
            sessionID: sessionID,
            utteranceID: utteranceID,
            revision: revision,
            requestID: requestID,
            serviceEmittedMonotonicNanos: serviceEmittedMonotonicNanos,
            text: text,
            evidenceStatus: evidenceStatus,
            knowledgeSourceIDs: knowledgeSourceIDs,
            meetingRefs: meetingRefs,
            degraded: degraded,
            generationPass: generationPass,
            generationOrigin: generationOrigin,
            llmAttempted: llmAttempted,
            llmSucceeded: llmSucceeded,
            endSequence: endSequence,
            assemblyID: assemblyID,
            assemblyRevision: assemblyRevision,
            assembledQuestion: assembledQuestion
        )
    }
}

public struct KnowledgeRootIdentity: Codable, Equatable, Sendable {
    public let schemaVersion: Int
    public let rootUUID: UUID
    public let volumeUUID: UUID?
    public let identityKind: KnowledgeRootIdentityKind
    public let identityProofSHA256: String
    public let canonicalPathSHA256: String
    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version", rootUUID = "root_uuid", volumeUUID = "volume_uuid"
        case identityKind = "identity_kind", identityProofSHA256 = "identity_proof_sha256"
        case canonicalPathSHA256 = "canonical_path_sha256"
    }

    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        guard container.contains(.volumeUUID) else {
            throw DecodingError.keyNotFound(
                CodingKeys.volumeUUID,
                .init(
                    codingPath: decoder.codingPath,
                    debugDescription: "volume_uuid must be explicit, including null"
                )
            )
        }
        schemaVersion = try container.decode(Int.self, forKey: .schemaVersion)
        rootUUID = try container.decode(UUID.self, forKey: .rootUUID)
        volumeUUID = try container.decodeIfPresent(UUID.self, forKey: .volumeUUID)
        identityKind = try container.decode(
            KnowledgeRootIdentityKind.self,
            forKey: .identityKind
        )
        identityProofSHA256 = try container.decode(
            String.self,
            forKey: .identityProofSHA256
        )
        canonicalPathSHA256 = try container.decode(
            String.self,
            forKey: .canonicalPathSHA256
        )
    }

    public func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(schemaVersion, forKey: .schemaVersion)
        try container.encode(rootUUID, forKey: .rootUUID)
        if let volumeUUID {
            try container.encode(volumeUUID, forKey: .volumeUUID)
        } else {
            try container.encodeNil(forKey: .volumeUUID)
        }
        try container.encode(identityKind, forKey: .identityKind)
        try container.encode(identityProofSHA256, forKey: .identityProofSHA256)
        try container.encode(canonicalPathSHA256, forKey: .canonicalPathSHA256)
    }
}

public struct LLMConfiguration: Codable, Equatable, Sendable {
    public let providerID: String
    public let baseURL: String
    public let modelID: String
    public let contextWindowTokens: Int
    public let connectTimeoutMilliseconds: Int
    public let totalTimeoutMilliseconds: Int
    public let credentialReferenceID: String
    enum CodingKeys: String, CodingKey {
        case providerID = "provider_id", baseURL = "base_url", modelID = "model_id"
        case contextWindowTokens = "context_window_tokens"
        case connectTimeoutMilliseconds = "connect_timeout_ms"
        case totalTimeoutMilliseconds = "total_timeout_ms"
        case credentialReferenceID = "credential_reference_id"
    }
}

public struct HelloCommand: Codable, Equatable, Sendable {
    public let protocolVersion: Int; public let type: String
    public let clientName: String; public let clientVersion: String
    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, clientName = "client_name"
        case clientVersion = "client_version"
    }
}

public struct ConfigureRuntimeCommand: Codable, Equatable, Sendable {
    public let protocolVersion: Int; public let type: String
    public let knowledgeRoot: String; public let knowledgeRootIdentity: KnowledgeRootIdentity
    public let meetingOutputRoot: String; public let modelRoot: String
    public let llm: LLMConfiguration; public let adaptiveQualityEnabled: Bool
    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, knowledgeRoot = "knowledge_root"
        case knowledgeRootIdentity = "knowledge_root_identity"
        case meetingOutputRoot = "meeting_output_root", modelRoot = "model_root", llm
        case adaptiveQualityEnabled = "adaptive_quality_enabled"
    }
}

public struct StartSessionCommand: Codable, Equatable, Sendable {
    public let protocolVersion: Int; public let type: String; public let sessionID: UUID
    public let meetingTitle: String; public let language: String
    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, sessionID = "session_id"
        case meetingTitle = "meeting_title", language
    }
}

public struct CheckpointMessage: Codable, Equatable, Sendable {
    public let protocolVersion: Int; public let type: String; public let meetingID: String
    public let ledgerGeneration: UInt64; public let lastAudioAck: SequenceCursor?
    public let latestSilence: SequenceCursor?; public let lastContextFinal: FinalRevisionCursor?
    public let lastSuggestion: SuggestionCursor?; public let operationID: String?
    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, meetingID = "meeting_id"
        case ledgerGeneration = "ledger_generation", lastAudioAck = "last_audio_ack"
        case latestSilence = "latest_silence", lastContextFinal = "last_context_final"
        case lastSuggestion = "last_suggestion", operationID = "operation_id"
    }

    public init(
        protocolVersion: Int,
        type: String,
        meetingID: String,
        ledgerGeneration: UInt64,
        lastAudioAck: SequenceCursor?,
        latestSilence: SequenceCursor?,
        lastContextFinal: FinalRevisionCursor?,
        lastSuggestion: SuggestionCursor?,
        operationID: String? = nil
    ) {
        self.protocolVersion = protocolVersion
        self.type = type
        self.meetingID = meetingID
        self.ledgerGeneration = ledgerGeneration
        self.lastAudioAck = lastAudioAck
        self.latestSilence = latestSilence
        self.lastContextFinal = lastContextFinal
        self.lastSuggestion = lastSuggestion
        self.operationID = operationID
    }
}

public struct EmptyCommand: Codable, Equatable, Sendable {
    public let protocolVersion: Int; public let type: String
    enum CodingKeys: String, CodingKey { case protocolVersion = "protocol_version", type }
}

public struct RecoveryCommand: Codable, Equatable, Sendable {
    public let protocolVersion: Int; public let type: String; public let meetingID: String
    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, meetingID = "meeting_id"
    }
}

public struct SessionCommand: Codable, Equatable, Sendable {
    public let protocolVersion: Int; public let type: String; public let sessionID: UUID
    public let operationID: String
    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, sessionID = "session_id"
        case operationID = "operation_id"
    }
}

public struct SetLanguageCommand: Codable, Equatable, Sendable {
    public let protocolVersion: Int; public let type: String; public let sessionID: UUID
    public let language: String
    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, sessionID = "session_id", language
    }
}

public struct ForceGenerateCommand: Codable, Equatable, Sendable {
    public let protocolVersion: Int; public let type: String; public let sessionID: UUID
    public let requestID: String
    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, sessionID = "session_id"
        case requestID = "request_id"
    }
}

public struct ResetAudioStreamCommand: Codable, Equatable, Sendable {
    public let protocolVersion: Int; public let type: String; public let resetID: String
    public let sessionID: UUID; public let droppedAfterSequence: UInt64?
    public let resumeFromSequence: UInt64; public let reason: AudioResetReason
    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, resetID = "reset_id"
        case sessionID = "session_id", droppedAfterSequence = "dropped_after_sequence"
        case resumeFromSequence = "resume_from_sequence", reason
    }
}

public struct HeartbeatCommand: Codable, Equatable, Sendable {
    public let protocolVersion: Int; public let type: String; public let heartbeatID: String
    public let clientMonotonicNanos: UInt64
    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, heartbeatID = "heartbeat_id"
        case clientMonotonicNanos = "client_monotonic_ns"
    }
}

public struct ResourceSnapshotCommand: Codable, Equatable, Sendable {
    public let protocolVersion: Int
    public let type: String
    public let snapshotID: String
    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, snapshotID = "snapshot_id"
    }
}

public struct ResourceCloseBarrierCommand: Codable, Equatable, Sendable {
    public let protocolVersion: Int
    public let type: String
    public let barrierID: String
    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, barrierID = "barrier_id"
    }
}

public struct ReadyEvent: Codable, Equatable, Sendable {
    public let protocolVersion: Int; public let type: String; public let serviceVersion: String
    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, serviceVersion = "service_version"
    }
}

public struct ConfigAppliedEvent: Codable, Equatable, Sendable {
    public let protocolVersion: Int; public let type: String; public let configRevision: UInt64
    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, configRevision = "config_revision"
    }
}

public struct RecoverableMeeting: Codable, Equatable, Sendable {
    public let meetingID: String; public let title: String; public let ledgerGeneration: UInt64
    enum CodingKeys: String, CodingKey {
        case meetingID = "meeting_id", title, ledgerGeneration = "ledger_generation"
    }
}

public struct RecoverableMeetingsEvent: Codable, Equatable, Sendable {
    public let protocolVersion: Int; public let type: String
    public let meetings: [RecoverableMeeting]
    enum CodingKeys: String, CodingKey { case protocolVersion = "protocol_version", type, meetings }
}

public struct HealthEvent: Codable, Equatable, Sendable {
    public let protocolVersion: Int; public let type: String; public let status: HealthStatus
    public let serviceMonotonicNanos: UInt64
    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, status
        case serviceMonotonicNanos = "service_monotonic_ns"
    }
}

public struct HeartbeatAckEvent: Codable, Equatable, Sendable {
    public let protocolVersion: Int; public let type: String; public let heartbeatID: String
    public let serviceMonotonicNanos: UInt64
    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, heartbeatID = "heartbeat_id"
        case serviceMonotonicNanos = "service_monotonic_ns"
    }
}

public struct ResourceSnapshotEvent: Codable, Equatable, Sendable {
    public let protocolVersion: Int
    public let type: String
    public let snapshotID: String
    public let queueDepth: Int
    public let orphanConnections: Int
    public let serviceProcessID: Int32
    public let serviceRSSMiB: Double

    public init(
        protocolVersion: Int,
        type: String,
        snapshotID: String,
        queueDepth: Int,
        orphanConnections: Int,
        serviceProcessID: Int32,
        serviceRSSMiB: Double
    ) {
        precondition(serviceRSSMiB.isFinite && serviceRSSMiB >= 0)
        self.protocolVersion = protocolVersion
        self.type = type
        self.snapshotID = snapshotID
        self.queueDepth = queueDepth
        self.orphanConnections = orphanConnections
        self.serviceProcessID = serviceProcessID
        self.serviceRSSMiB = serviceRSSMiB
    }

    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, snapshotID = "snapshot_id"
        case queueDepth = "queue_depth", orphanConnections = "orphan_connections"
        case serviceProcessID = "service_process_id"
        case serviceRSSMiB = "service_rss_mib"
    }

    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        protocolVersion = try container.decode(Int.self, forKey: .protocolVersion)
        type = try container.decode(String.self, forKey: .type)
        snapshotID = try container.decode(String.self, forKey: .snapshotID)
        queueDepth = try container.decode(Int.self, forKey: .queueDepth)
        orphanConnections = try container.decode(Int.self, forKey: .orphanConnections)
        serviceProcessID = try container.decode(Int32.self, forKey: .serviceProcessID)
        let serviceRSSMiB = try container.decode(Double.self, forKey: .serviceRSSMiB)
        guard serviceRSSMiB.isFinite, serviceRSSMiB >= 0 else {
            throw DecodingError.dataCorruptedError(
                forKey: .serviceRSSMiB,
                in: container,
                debugDescription: "service_rss_mib must be finite and non-negative"
            )
        }
        self.serviceRSSMiB = serviceRSSMiB
    }
}

public struct ResourceCloseBarrierEvent: Codable, Equatable, Sendable {
    public let protocolVersion: Int
    public let type: String
    public let barrierID: String
    public let lifecycleDrained: Bool

    public init(
        protocolVersion: Int,
        type: String,
        barrierID: String,
        lifecycleDrained: Bool
    ) {
        self.protocolVersion = protocolVersion
        self.type = type
        self.barrierID = barrierID
        self.lifecycleDrained = lifecycleDrained
    }

    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, barrierID = "barrier_id"
        case lifecycleDrained = "lifecycle_drained"
    }
}

public struct AudioAckEvent: Codable, Equatable, Sendable {
    public let protocolVersion: Int; public let type: String
    public let acknowledged: SequenceCursor; public let latestSilence: SequenceCursor?
    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, acknowledged
        case latestSilence = "latest_silence"
    }
}

public struct AudioResetAckEvent: Codable, Equatable, Sendable {
    public let protocolVersion: Int; public let type: String; public let resetID: String
    public let sessionID: UUID; public let resumeFromSequence: UInt64
    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, resetID = "reset_id"
        case sessionID = "session_id", resumeFromSequence = "resume_from_sequence"
    }
}

public struct RetrievalStatusEvent: Codable, Equatable, Sendable {
    public let protocolVersion: Int; public let type: String; public let requestID: String
    public let status: RetrievalStatus; public let knowledgeSourceIDs: [KnowledgeSourceID]
    public let querySHA256: String?
    public let snapshotSHA256: String?
    public let denseTopScore: Double?
    public let sparseTopScore: Double?
    public let gatePassed: Bool?
    public let assemblyID: String?
    public let assemblyRevision: UInt64?
    public let assembledQuestion: String?
    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, requestID = "request_id", status
        case knowledgeSourceIDs = "knowledge_source_ids"
        case querySHA256 = "query_sha256", snapshotSHA256 = "snapshot_sha256"
        case denseTopScore = "dense_top_score", sparseTopScore = "sparse_top_score"
        case gatePassed = "gate_passed"
        case assemblyID = "assembly_id", assemblyRevision = "assembly_revision"
        case assembledQuestion = "assembled_question"
    }
}

public struct KnowledgeEvidence: Codable, Equatable, Sendable {
    public let sourceID: KnowledgeSourceID
    public let documentID: String
    public let documentRevision: String
    public let relativePath: String
    public let title: String
    public let headingPath: [String]
    public let sourceStartCharacter: UInt64
    public let sourceEndCharacter: UInt64
    public let content: String
    public let contentHash: String
    public let modifiedAt: String
    public let score: Double

    enum CodingKeys: String, CodingKey {
        case sourceID = "source_id", documentID = "document_id"
        case documentRevision = "document_revision", relativePath = "relative_path"
        case title, headingPath = "heading_path"
        case sourceStartCharacter = "source_start_char"
        case sourceEndCharacter = "source_end_char"
        case content, contentHash = "content_hash", modifiedAt = "modified_at", score
    }
}

public struct EvidenceDetailEvent: Codable, Equatable, Sendable {
    public let protocolVersion: Int
    public let type: String
    public let requestID: String
    public let indexVersion: String
    public let sources: [KnowledgeEvidence]

    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, requestID = "request_id"
        case indexVersion = "index_version", sources
    }
}

public struct DegradedEvent: Codable, Equatable, Sendable {
    public let protocolVersion: Int; public let type: String; public let component: String
    public let reason: String; public let recoverable: Bool
    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, component, reason, recoverable
    }
}

public struct ErrorEvent: Codable, Equatable, Sendable {
    public let protocolVersion: Int; public let type: String; public let code: String
    public let message: String; public let retryable: Bool
    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", type, code, message, retryable
    }
}

private struct AnyCodingKey: CodingKey, Hashable {
    let stringValue: String
    let intValue: Int? = nil
    init(_ value: String) { stringValue = value }
    init?(stringValue: String) { self.init(stringValue) }
    init?(intValue: Int) { return nil }
}

private extension Decoder {
    func validateAllowedKeys(_ allowed: Set<String>) throws {
        let container = try self.container(keyedBy: AnyCodingKey.self)
        let unknown = Set(container.allKeys.map(\.stringValue)).subtracting(allowed)
        guard unknown.isEmpty else {
            throw DecodingError.dataCorrupted(
                .init(codingPath: codingPath, debugDescription: "unknown fields: \(unknown.sorted())")
            )
        }
    }

    func validateObject(_ name: String, allowed: Set<String>) throws {
        let key = AnyCodingKey(name)
        let container = try self.container(keyedBy: AnyCodingKey.self)
        guard container.contains(key), try !container.decodeNil(forKey: key) else { return }
        try container.superDecoder(forKey: key).validateAllowedKeys(allowed)
    }

    func validateObjectArray(_ name: String, allowed: Set<String>) throws {
        let key = AnyCodingKey(name)
        let container = try self.container(keyedBy: AnyCodingKey.self)
        guard container.contains(key), try !container.decodeNil(forKey: key) else { return }
        var values = try container.nestedUnkeyedContainer(forKey: key)
        while !values.isAtEnd {
            try values.superDecoder().validateAllowedKeys(allowed)
        }
    }
}

private func validateProtocol(_ decoder: Decoder) throws -> String {
    let container = try decoder.container(keyedBy: AnyCodingKey.self)
    guard try container.decode(Int.self, forKey: AnyCodingKey("protocol_version"))
        == Int(BuildIdentity.protocolVersion) else {
        throw DecodingError.dataCorrupted(
            .init(codingPath: decoder.codingPath, debugDescription: "unsupported protocol version")
        )
    }
    return try container.decode(String.self, forKey: AnyCodingKey("type"))
}

private func validateMeetingID(_ value: String, codingPath: [CodingKey]) throws {
    guard !value.isEmpty, !value.contains("/"), !value.contains("\\"), value != ".", value != ".." else {
        throw DecodingError.dataCorrupted(
            .init(codingPath: codingPath, debugDescription: "meeting_id must not be a path")
        )
    }
}

private func validateCanonicalPath(_ value: String, codingPath: [CodingKey]) throws {
    let components = value.dropFirst().split(
        separator: "/",
        omittingEmptySubsequences: false
    )
    guard value.hasPrefix("/"),
          value == "/" || (
              !value.hasSuffix("/")
                  && components.allSatisfy {
                      !$0.isEmpty && $0 != "." && $0 != ".."
                  }
          ) else {
        throw DecodingError.dataCorrupted(
            .init(codingPath: codingPath, debugDescription: "path must be absolute and canonical")
        )
    }
}

private func validateOperationID(_ value: String, codingPath: [CodingKey]) throws {
    guard value.utf8.count <= 64,
          value.range(
            of: "^[A-Za-z0-9][A-Za-z0-9._:-]*$",
            options: .regularExpression
          ) != nil else {
        throw DecodingError.dataCorrupted(
            .init(codingPath: codingPath, debugDescription: "invalid operation_id")
        )
    }
}

private let sequenceCursorKeys: Set<String> = ["session_id", "sequence"]
private let finalCursorKeys: Set<String> = ["session_id", "utterance_id", "revision", "end_sequence"]
private let suggestionCursorKeys: Set<String> = [
    "session_id", "trigger_utterance_id", "trigger_revision", "end_sequence",
]
private let checkpointKeys: Set<String> = [
    "protocol_version", "type", "meeting_id", "ledger_generation", "last_audio_ack",
    "latest_silence", "last_context_final", "last_suggestion",
]
private let lifecycleCheckpointKeys = checkpointKeys.union(["operation_id"])

private func validateCheckpointNesting(_ decoder: Decoder) throws {
    try decoder.validateObject("last_audio_ack", allowed: sequenceCursorKeys)
    try decoder.validateObject("latest_silence", allowed: sequenceCursorKeys)
    try decoder.validateObject("last_context_final", allowed: finalCursorKeys)
    try decoder.validateObject("last_suggestion", allowed: suggestionCursorKeys)
}

public extension SequenceCursor {
    static func v1(sessionID: UUID, sequence: UInt64) -> SequenceCursor {
        SequenceCursor(sessionID: sessionID, sequence: sequence)
    }
}

public extension FinalRevisionCursor {
    static func v1(
        sessionID: UUID,
        utteranceID: String,
        revision: UInt64,
        endSequence: UInt64
    ) -> FinalRevisionCursor {
        FinalRevisionCursor(
            sessionID: sessionID,
            utteranceID: utteranceID,
            revision: revision,
            endSequence: endSequence
        )
    }
}

public extension SuggestionCursor {
    static func v1(
        sessionID: UUID,
        triggerUtteranceID: String,
        triggerRevision: UInt64,
        endSequence: UInt64
    ) -> SuggestionCursor {
        SuggestionCursor(
            sessionID: sessionID,
            triggerUtteranceID: triggerUtteranceID,
            triggerRevision: triggerRevision,
            endSequence: endSequence
        )
    }
}

public extension KnowledgeRootIdentity {
    init(
        rootUUID: UUID,
        volumeUUID: UUID?,
        identityKind: KnowledgeRootIdentityKind,
        identityProofSHA256: String,
        canonicalPathSHA256: String
    ) {
        self.schemaVersion = 1
        self.rootUUID = rootUUID
        self.volumeUUID = volumeUUID
        self.identityKind = identityKind
        self.identityProofSHA256 = identityProofSHA256
        self.canonicalPathSHA256 = canonicalPathSHA256
    }
}

public extension LLMConfiguration {
    static func v1(
        providerID: String,
        baseURL: String,
        modelID: String,
        contextWindowTokens: Int,
        connectTimeoutMilliseconds: Int,
        totalTimeoutMilliseconds: Int,
        credentialReferenceID: String
    ) -> LLMConfiguration {
        LLMConfiguration(
            providerID: providerID,
            baseURL: baseURL,
            modelID: modelID,
            contextWindowTokens: contextWindowTokens,
            connectTimeoutMilliseconds: connectTimeoutMilliseconds,
            totalTimeoutMilliseconds: totalTimeoutMilliseconds,
            credentialReferenceID: credentialReferenceID
        )
    }
}

public enum ClientCommand: Codable, Equatable, Sendable {
    case hello(HelloCommand)
    case configureRuntime(ConfigureRuntimeCommand)
    case startSession(StartSessionCommand)
    case resumeCheckpoint(CheckpointMessage)
    case listRecoverableMeetings(EmptyCommand)
    case resumeRecoveredMeeting(RecoveryCommand)
    case archiveRecoveredMeeting(RecoveryCommand)
    case pauseSession(SessionCommand)
    case endSession(SessionCommand)
    case setLanguage(SetLanguageCommand)
    case forceGenerate(ForceGenerateCommand)
    case resetAudioStream(ResetAudioStreamCommand)
    case heartbeat(HeartbeatCommand)
    case resourceSnapshot(ResourceSnapshotCommand)
    case resourceCloseBarrier(ResourceCloseBarrierCommand)

    public init(from decoder: Decoder) throws {
        let type = try validateProtocol(decoder)
        let decoded: ClientCommand
        switch type {
        case "hello":
            try decoder.validateAllowedKeys(["protocol_version", "type", "client_name", "client_version"])
            decoded = .hello(try HelloCommand(from: decoder))
        case "configure_runtime":
            try decoder.validateAllowedKeys([
                "protocol_version", "type", "knowledge_root", "knowledge_root_identity",
                "meeting_output_root", "model_root", "llm", "adaptive_quality_enabled",
            ])
            try decoder.validateObject("knowledge_root_identity", allowed: [
                "schema_version", "root_uuid", "volume_uuid", "identity_kind",
                "identity_proof_sha256", "canonical_path_sha256",
            ])
            try decoder.validateObject("llm", allowed: [
                "provider_id", "base_url", "model_id", "context_window_tokens",
                "connect_timeout_ms", "total_timeout_ms", "credential_reference_id",
            ])
            let value = try ConfigureRuntimeCommand(from: decoder)
            try validateCanonicalPath(value.knowledgeRoot, codingPath: decoder.codingPath)
            try validateCanonicalPath(value.meetingOutputRoot, codingPath: decoder.codingPath)
            try validateCanonicalPath(value.modelRoot, codingPath: decoder.codingPath)
            let applicationSupport = NSHomeDirectory() + "/Library/Application Support"
            guard value.modelRoot.hasPrefix(applicationSupport + "/") else {
                throw DecodingError.dataCorrupted(
                    .init(codingPath: decoder.codingPath,
                          debugDescription: "model_root must be under Application Support")
                )
            }
            guard value.knowledgeRootIdentity.schemaVersion == 1,
                  (value.knowledgeRootIdentity.identityKind == .documentIdentifier
                      ? value.knowledgeRootIdentity.volumeUUID != nil
                      : value.knowledgeRootIdentity.volumeUUID == nil),
                  value.knowledgeRootIdentity.identityProofSHA256.range(
                    of: "^[0-9a-f]{64}$", options: .regularExpression) != nil,
                  value.knowledgeRootIdentity.canonicalPathSHA256.range(
                    of: "^[0-9a-f]{64}$", options: .regularExpression) != nil,
                  value.llm.contextWindowTokens >= 2_048,
                  value.llm.connectTimeoutMilliseconds > 0,
                  value.llm.totalTimeoutMilliseconds >= value.llm.connectTimeoutMilliseconds else {
                throw DecodingError.dataCorrupted(
                    .init(codingPath: decoder.codingPath, debugDescription: "invalid runtime configuration")
                )
            }
            decoded = .configureRuntime(value)
        case "start_session":
            try decoder.validateAllowedKeys([
                "protocol_version", "type", "session_id", "meeting_title", "language",
            ])
            decoded = .startSession(try StartSessionCommand(from: decoder))
        case "resume_checkpoint":
            try decoder.validateAllowedKeys(checkpointKeys)
            try validateCheckpointNesting(decoder)
            let value = try CheckpointMessage(from: decoder)
            try validateMeetingID(value.meetingID, codingPath: decoder.codingPath)
            decoded = .resumeCheckpoint(value)
        case "list_recoverable_meetings":
            try decoder.validateAllowedKeys(["protocol_version", "type"])
            decoded = .listRecoverableMeetings(try EmptyCommand(from: decoder))
        case "resume_recovered_meeting", "archive_recovered_meeting":
            try decoder.validateAllowedKeys(["protocol_version", "type", "meeting_id"])
            let value = try RecoveryCommand(from: decoder)
            try validateMeetingID(value.meetingID, codingPath: decoder.codingPath)
            decoded = type == "resume_recovered_meeting"
                ? .resumeRecoveredMeeting(value) : .archiveRecoveredMeeting(value)
        case "pause_session", "end_session":
            try decoder.validateAllowedKeys([
                "protocol_version", "type", "session_id", "operation_id",
            ])
            let value = try SessionCommand(from: decoder)
            try validateOperationID(value.operationID, codingPath: decoder.codingPath)
            decoded = type == "pause_session" ? .pauseSession(value) : .endSession(value)
        case "set_language":
            try decoder.validateAllowedKeys(["protocol_version", "type", "session_id", "language"])
            decoded = .setLanguage(try SetLanguageCommand(from: decoder))
        case "force_generate":
            try decoder.validateAllowedKeys(["protocol_version", "type", "session_id", "request_id"])
            decoded = .forceGenerate(try ForceGenerateCommand(from: decoder))
        case "reset_audio_stream":
            try decoder.validateAllowedKeys([
                "protocol_version", "type", "reset_id", "session_id", "dropped_after_sequence",
                "resume_from_sequence", "reason",
            ])
            decoded = .resetAudioStream(try ResetAudioStreamCommand(from: decoder))
        case "heartbeat":
            try decoder.validateAllowedKeys([
                "protocol_version", "type", "heartbeat_id", "client_monotonic_ns",
            ])
            decoded = .heartbeat(try HeartbeatCommand(from: decoder))
        case "resource_snapshot":
            try decoder.validateAllowedKeys([
                "protocol_version", "type", "snapshot_id",
            ])
            let value = try ResourceSnapshotCommand(from: decoder)
            guard !value.snapshotID.isEmpty, value.snapshotID.count <= 64 else {
                throw DecodingError.dataCorrupted(
                    .init(codingPath: decoder.codingPath,
                          debugDescription: "invalid resource snapshot identity")
                )
            }
            decoded = .resourceSnapshot(value)
        case "resource_close_barrier":
            try decoder.validateAllowedKeys([
                "protocol_version", "type", "barrier_id",
            ])
            let value = try ResourceCloseBarrierCommand(from: decoder)
            guard !value.barrierID.isEmpty, value.barrierID.count <= 64 else {
                throw DecodingError.dataCorrupted(
                    .init(codingPath: decoder.codingPath,
                          debugDescription: "invalid resource close barrier identity")
                )
            }
            decoded = .resourceCloseBarrier(value)
        default:
            throw DecodingError.dataCorrupted(
                .init(codingPath: decoder.codingPath, debugDescription: "unknown command type")
            )
        }
        self = decoded
    }

    public func encode(to encoder: Encoder) throws {
        switch self {
        case .hello(let value): try value.encode(to: encoder)
        case .configureRuntime(let value): try value.encode(to: encoder)
        case .startSession(let value): try value.encode(to: encoder)
        case .resumeCheckpoint(let value): try value.encode(to: encoder)
        case .listRecoverableMeetings(let value): try value.encode(to: encoder)
        case .resumeRecoveredMeeting(let value), .archiveRecoveredMeeting(let value):
            try value.encode(to: encoder)
        case .pauseSession(let value), .endSession(let value): try value.encode(to: encoder)
        case .setLanguage(let value): try value.encode(to: encoder)
        case .forceGenerate(let value): try value.encode(to: encoder)
        case .resetAudioStream(let value): try value.encode(to: encoder)
        case .heartbeat(let value): try value.encode(to: encoder)
        case .resourceSnapshot(let value): try value.encode(to: encoder)
        case .resourceCloseBarrier(let value): try value.encode(to: encoder)
        }
    }
}

public enum ServerEvent: Codable, Equatable, Sendable {
    case ready(ReadyEvent)
    case configApplied(ConfigAppliedEvent)
    case recoverableMeetings(RecoverableMeetingsEvent)
    case health(HealthEvent)
    case heartbeatAck(HeartbeatAckEvent)
    case resourceSnapshot(ResourceSnapshotEvent)
    case resourceCloseBarrier(ResourceCloseBarrierEvent)
    case audioAck(AudioAckEvent)
    case audioResetAck(AudioResetAckEvent)
    case checkpoint(CheckpointMessage)
    case checkpointRestored(CheckpointMessage)
    case transcriptPartial(TranscriptEvent)
    case transcriptFinal(TranscriptEvent)
    case retrievalStatus(RetrievalStatusEvent)
    case evidenceDetail(EvidenceDetailEvent)
    case suggestionDelta(SuggestionEvent)
    case suggestionFinal(SuggestionEvent)
    case degraded(DegradedEvent)
    case error(ErrorEvent)

    public init(from decoder: Decoder) throws {
        let type = try validateProtocol(decoder)
        let decoded: ServerEvent
        switch type {
        case "ready":
            try decoder.validateAllowedKeys(["protocol_version", "type", "service_version"])
            decoded = .ready(try ReadyEvent(from: decoder))
        case "config_applied":
            try decoder.validateAllowedKeys(["protocol_version", "type", "config_revision"])
            decoded = .configApplied(try ConfigAppliedEvent(from: decoder))
        case "recoverable_meetings":
            try decoder.validateAllowedKeys(["protocol_version", "type", "meetings"])
            try decoder.validateObjectArray("meetings", allowed: ["meeting_id", "title", "ledger_generation"])
            let value = try RecoverableMeetingsEvent(from: decoder)
            for meeting in value.meetings {
                try validateMeetingID(meeting.meetingID, codingPath: decoder.codingPath)
            }
            decoded = .recoverableMeetings(value)
        case "health":
            try decoder.validateAllowedKeys([
                "protocol_version", "type", "status", "service_monotonic_ns",
            ])
            decoded = .health(try HealthEvent(from: decoder))
        case "heartbeat_ack":
            try decoder.validateAllowedKeys([
                "protocol_version", "type", "heartbeat_id", "service_monotonic_ns",
            ])
            decoded = .heartbeatAck(try HeartbeatAckEvent(from: decoder))
        case "resource_snapshot":
            try decoder.validateAllowedKeys([
                "protocol_version", "type", "snapshot_id", "queue_depth",
                "orphan_connections", "service_process_id", "service_rss_mib",
            ])
            let value = try ResourceSnapshotEvent(from: decoder)
            guard !value.snapshotID.isEmpty, value.snapshotID.count <= 64,
                  value.queueDepth >= 0, value.orphanConnections >= 0,
                  value.serviceProcessID > 0,
                  value.serviceRSSMiB.isFinite, value.serviceRSSMiB >= 0 else {
                throw DecodingError.dataCorrupted(
                    .init(codingPath: decoder.codingPath,
                          debugDescription: "invalid resource snapshot")
                )
            }
            decoded = .resourceSnapshot(value)
        case "resource_close_barrier":
            try decoder.validateAllowedKeys([
                "protocol_version", "type", "barrier_id", "lifecycle_drained",
            ])
            let value = try ResourceCloseBarrierEvent(from: decoder)
            guard !value.barrierID.isEmpty, value.barrierID.count <= 64,
                  value.lifecycleDrained else {
                throw DecodingError.dataCorrupted(
                    .init(codingPath: decoder.codingPath,
                          debugDescription: "invalid resource close barrier")
                )
            }
            decoded = .resourceCloseBarrier(value)
        case "audio_ack":
            try decoder.validateAllowedKeys([
                "protocol_version", "type", "acknowledged", "latest_silence",
            ])
            try decoder.validateObject("acknowledged", allowed: sequenceCursorKeys)
            try decoder.validateObject("latest_silence", allowed: sequenceCursorKeys)
            decoded = .audioAck(try AudioAckEvent(from: decoder))
        case "audio_reset_ack":
            try decoder.validateAllowedKeys([
                "protocol_version", "type", "reset_id", "session_id", "resume_from_sequence",
            ])
            decoded = .audioResetAck(try AudioResetAckEvent(from: decoder))
        case "checkpoint":
            try decoder.validateAllowedKeys(lifecycleCheckpointKeys)
            try validateCheckpointNesting(decoder)
            let value = try CheckpointMessage(from: decoder)
            try validateMeetingID(value.meetingID, codingPath: decoder.codingPath)
            if let operationID = value.operationID {
                try validateOperationID(operationID, codingPath: decoder.codingPath)
            }
            decoded = .checkpoint(value)
        case "checkpoint_restored":
            try decoder.validateAllowedKeys(checkpointKeys)
            try validateCheckpointNesting(decoder)
            let value = try CheckpointMessage(from: decoder)
            try validateMeetingID(value.meetingID, codingPath: decoder.codingPath)
            decoded = .checkpointRestored(value)
        case "transcript_partial", "transcript_final":
            try decoder.validateAllowedKeys([
                "protocol_version", "type", "session_id", "utterance_id", "revision",
                "request_id", "service_emitted_monotonic_ns", "channel", "start_sequence",
                "end_sequence", "capture_start_monotonic_ns", "capture_end_monotonic_ns",
                "text", "language", "confidence", "interrupts_current_request",
            ])
            let keys = try decoder.container(keyedBy: AnyCodingKey.self)
            guard keys.contains(AnyCodingKey("request_id")) else {
                throw DecodingError.keyNotFound(
                    AnyCodingKey("request_id"),
                    .init(codingPath: decoder.codingPath,
                          debugDescription: "transcript request_id must be explicit, including null")
                )
            }
            let value = try TranscriptEvent(from: decoder)
            guard value.captureStartMonotonicNanos <= value.captureEndMonotonicNanos,
                  value.startSequence <= value.endSequence else {
                throw DecodingError.dataCorrupted(
                    .init(codingPath: decoder.codingPath, debugDescription: "invalid transcript interval")
                )
            }
            decoded = type == "transcript_partial"
                ? .transcriptPartial(value) : .transcriptFinal(value)
        case "retrieval_status":
            try decoder.validateAllowedKeys([
                "protocol_version", "type", "request_id", "status", "knowledge_source_ids",
                "query_sha256", "snapshot_sha256", "dense_top_score", "sparse_top_score",
                "gate_passed", "assembly_id", "assembly_revision", "assembled_question",
            ])
            let value = try RetrievalStatusEvent(from: decoder)
            let diagnosticPresent = value.querySHA256 != nil
                || value.snapshotSHA256 != nil
                || value.denseTopScore != nil
                || value.sparseTopScore != nil
                || value.gatePassed != nil
            let diagnosticValid = !diagnosticPresent || (
                value.status != .started
                    && value.querySHA256?.range(
                        of: "^[0-9a-f]{64}$", options: .regularExpression
                    ) != nil
                    && value.snapshotSHA256?.range(
                        of: "^[0-9a-f]{64}$", options: .regularExpression
                    ) != nil
                    && value.gatePassed != nil
                    && (value.denseTopScore?.isFinite ?? true)
                    && (value.sparseTopScore?.isFinite ?? true)
            )
            let assemblyPresent = value.assemblyID != nil
                || value.assemblyRevision != nil
                || value.assembledQuestion != nil
            let assemblyValid = !assemblyPresent || (
                value.assemblyID?.isEmpty == false
                    && (value.assemblyID?.utf8.count ?? 129) <= 128
                    && (value.assemblyRevision ?? 0) > 0
                    && value.assembledQuestion?.isEmpty == false
                    && (value.assembledQuestion?.utf8.count ?? 4097) <= 4096
            )
            guard !value.requestID.isEmpty, diagnosticValid, assemblyValid else {
                throw DecodingError.dataCorrupted(
                    .init(codingPath: decoder.codingPath,
                          debugDescription: "invalid retrieval status")
                )
            }
            decoded = .retrievalStatus(value)
        case "evidence_detail":
            try decoder.validateAllowedKeys([
                "protocol_version", "type", "request_id", "index_version", "sources",
            ])
            try decoder.validateObjectArray("sources", allowed: [
                "source_id", "document_id", "document_revision", "relative_path", "title",
                "heading_path", "source_start_char", "source_end_char", "content",
                "content_hash", "modified_at", "score",
            ])
            let value = try EvidenceDetailEvent(from: decoder)
            guard !value.requestID.isEmpty, !value.indexVersion.isEmpty,
                  value.sources.count <= 5,
                  value.sources.enumerated().allSatisfy({ index, source in
                      source.sourceID.rawValue == "S\(index + 1)"
                          && !source.relativePath.hasPrefix("/")
                          && !source.relativePath.contains("\\")
                          && !source.relativePath.split(separator: "/", omittingEmptySubsequences: false)
                              .contains(where: { $0.isEmpty || $0 == "." || $0 == ".." })
                          && source.sourceStartCharacter <= source.sourceEndCharacter
                          && source.score.isFinite
                          && source.contentHash.range(
                              of: "^[0-9a-f]{64}$", options: .regularExpression
                          ) != nil
                  }) else {
                throw DecodingError.dataCorrupted(
                    .init(codingPath: decoder.codingPath,
                          debugDescription: "invalid evidence detail")
                )
            }
            decoded = .evidenceDetail(value)
        case "suggestion_delta", "suggestion_final":
            try decoder.validateAllowedKeys([
                "protocol_version", "type", "session_id", "utterance_id", "revision",
                "request_id", "service_emitted_monotonic_ns", "text", "evidence_status",
                "knowledge_source_ids", "meeting_refs", "degraded", "generation_pass",
                "generation_origin", "llm_attempted", "llm_succeeded", "end_sequence",
                "assembly_id", "assembly_revision", "assembled_question",
            ])
            try decoder.validateObjectArray("meeting_refs", allowed: [
                "ref_id", "session_id", "utterance_id", "capture_end_monotonic_ns", "channel",
            ])
            let value = try SuggestionEvent(from: decoder)
            let expected: EvidenceStatus = value.knowledgeSourceIDs.isEmpty
                ? .noKnowledgeEvidence : .grounded
            let localWithoutLLM = [
                GenerationOrigin.localProvisional, .localInputFallback,
            ].contains(value.generationOrigin)
            let cloudStreaming = value.generationOrigin == .cloudStreaming
            let validGenerationAttestation = (!value.llmSucceeded || value.llmAttempted)
                && (!localWithoutLLM || (!value.llmAttempted && !value.llmSucceeded))
                && (value.generationOrigin != .cloudGrounded
                    || (value.llmAttempted && value.llmSucceeded))
                && (!cloudStreaming
                    || (value.type == "suggestion_delta"
                        && value.llmAttempted
                        && !value.llmSucceeded
                        && value.knowledgeSourceIDs.isEmpty
                        && value.meetingRefs.isEmpty
                        && !value.degraded))
            let assemblyPresent = value.assemblyID != nil
                || value.assemblyRevision != nil
                || value.assembledQuestion != nil
            let assemblyValid = !assemblyPresent || (
                value.assemblyID?.isEmpty == false
                    && (value.assemblyID?.utf8.count ?? 129) <= 128
                    && (value.assemblyRevision ?? 0) > 0
                    && value.assembledQuestion?.isEmpty == false
                    && (value.assembledQuestion?.utf8.count ?? 4097) <= 4096
            )
            guard !value.requestID.isEmpty, value.evidenceStatus == expected,
                  validGenerationAttestation, assemblyValid else {
                throw DecodingError.dataCorrupted(
                    .init(codingPath: decoder.codingPath,
                          debugDescription: "invalid request identity or evidence status")
                )
            }
            decoded = type == "suggestion_delta"
                ? .suggestionDelta(value) : .suggestionFinal(value)
        case "degraded":
            try decoder.validateAllowedKeys([
                "protocol_version", "type", "component", "reason", "recoverable",
            ])
            decoded = .degraded(try DegradedEvent(from: decoder))
        case "error":
            try decoder.validateAllowedKeys([
                "protocol_version", "type", "code", "message", "retryable",
            ])
            decoded = .error(try ErrorEvent(from: decoder))
        default:
            throw DecodingError.dataCorrupted(
                .init(codingPath: decoder.codingPath, debugDescription: "unknown server event type")
            )
        }
        self = decoded
    }

    public func encode(to encoder: Encoder) throws {
        switch self {
        case .ready(let value): try value.encode(to: encoder)
        case .configApplied(let value): try value.encode(to: encoder)
        case .recoverableMeetings(let value): try value.encode(to: encoder)
        case .health(let value): try value.encode(to: encoder)
        case .heartbeatAck(let value): try value.encode(to: encoder)
        case .resourceSnapshot(let value): try value.encode(to: encoder)
        case .resourceCloseBarrier(let value): try value.encode(to: encoder)
        case .audioAck(let value): try value.encode(to: encoder)
        case .audioResetAck(let value): try value.encode(to: encoder)
        case .checkpoint(let value), .checkpointRestored(let value): try value.encode(to: encoder)
        case .transcriptPartial(let value), .transcriptFinal(let value): try value.encode(to: encoder)
        case .retrievalStatus(let value): try value.encode(to: encoder)
        case .evidenceDetail(let value): try value.encode(to: encoder)
        case .suggestionDelta(let value), .suggestionFinal(let value): try value.encode(to: encoder)
        case .degraded(let value): try value.encode(to: encoder)
        case .error(let value): try value.encode(to: encoder)
        }
    }
}

public extension ClientCommand {
    static func hello(clientName: String, clientVersion: String) -> ClientCommand {
        .hello(HelloCommand(
            protocolVersion: 1, type: "hello", clientName: clientName,
            clientVersion: clientVersion
        ))
    }

    static func configureRuntime(
        knowledgeRoot: String,
        knowledgeRootIdentity: KnowledgeRootIdentity,
        meetingOutputRoot: String,
        modelRoot: String,
        llm: LLMConfiguration,
        adaptiveQualityEnabled: Bool
    ) throws -> ClientCommand {
        try validateCanonicalPath(knowledgeRoot, codingPath: [])
        try validateCanonicalPath(meetingOutputRoot, codingPath: [])
        try validateCanonicalPath(modelRoot, codingPath: [])
        let applicationSupport = NSHomeDirectory() + "/Library/Application Support/"
        guard modelRoot.hasPrefix(applicationSupport), llm.contextWindowTokens >= 2_048,
              llm.connectTimeoutMilliseconds > 0,
              llm.totalTimeoutMilliseconds >= llm.connectTimeoutMilliseconds else {
            throw DecodingError.dataCorrupted(
                .init(codingPath: [], debugDescription: "invalid runtime configuration")
            )
        }
        return .configureRuntime(ConfigureRuntimeCommand(
            protocolVersion: 1,
            type: "configure_runtime",
            knowledgeRoot: knowledgeRoot,
            knowledgeRootIdentity: knowledgeRootIdentity,
            meetingOutputRoot: meetingOutputRoot,
            modelRoot: modelRoot,
            llm: llm,
            adaptiveQualityEnabled: adaptiveQualityEnabled
        ))
    }

    static func startSession(sessionID: UUID, meetingTitle: String, language: String) -> ClientCommand {
        .startSession(StartSessionCommand(
            protocolVersion: 1, type: "start_session", sessionID: sessionID,
            meetingTitle: meetingTitle, language: language
        ))
    }

    static func resumeCheckpoint(
        meetingID: String,
        ledgerGeneration: UInt64,
        lastAudioAck: SequenceCursor?,
        latestSilence: SequenceCursor?,
        lastContextFinal: FinalRevisionCursor?,
        lastSuggestion: SuggestionCursor?
    ) throws -> ClientCommand {
        try validateMeetingID(meetingID, codingPath: [])
        return .resumeCheckpoint(CheckpointMessage(
            protocolVersion: 1,
            type: "resume_checkpoint",
            meetingID: meetingID,
            ledgerGeneration: ledgerGeneration,
            lastAudioAck: lastAudioAck,
            latestSilence: latestSilence,
            lastContextFinal: lastContextFinal,
            lastSuggestion: lastSuggestion
        ))
    }

    static func listRecoverableMeetings() -> ClientCommand {
        .listRecoverableMeetings(EmptyCommand(
            protocolVersion: 1, type: "list_recoverable_meetings"
        ))
    }

    static func resumeRecoveredMeeting(meetingID: String) throws -> ClientCommand {
        try validateMeetingID(meetingID, codingPath: [])
        return .resumeRecoveredMeeting(RecoveryCommand(
            protocolVersion: 1, type: "resume_recovered_meeting", meetingID: meetingID
        ))
    }

    static func archiveRecoveredMeeting(meetingID: String) throws -> ClientCommand {
        try validateMeetingID(meetingID, codingPath: [])
        return .archiveRecoveredMeeting(RecoveryCommand(
            protocolVersion: 1, type: "archive_recovered_meeting", meetingID: meetingID
        ))
    }

    static func pauseSession(sessionID: UUID, operationID: String) throws -> ClientCommand {
        try validateOperationID(operationID, codingPath: [])
        return .pauseSession(SessionCommand(
            protocolVersion: 1,
            type: "pause_session",
            sessionID: sessionID,
            operationID: operationID
        ))
    }

    static func endSession(sessionID: UUID, operationID: String) throws -> ClientCommand {
        try validateOperationID(operationID, codingPath: [])
        return .endSession(SessionCommand(
            protocolVersion: 1,
            type: "end_session",
            sessionID: sessionID,
            operationID: operationID
        ))
    }

    static func setLanguage(sessionID: UUID, language: String) -> ClientCommand {
        .setLanguage(SetLanguageCommand(
            protocolVersion: 1, type: "set_language", sessionID: sessionID, language: language
        ))
    }

    static func forceGenerate(sessionID: UUID, requestID: String) -> ClientCommand {
        .forceGenerate(ForceGenerateCommand(
            protocolVersion: 1, type: "force_generate", sessionID: sessionID, requestID: requestID
        ))
    }

    static func resetAudioStream(
        resetID: String,
        sessionID: UUID,
        droppedAfterSequence: UInt64?,
        resumeFromSequence: UInt64,
        reason: AudioResetReason
    ) -> ClientCommand {
        .resetAudioStream(ResetAudioStreamCommand(
            protocolVersion: 1,
            type: "reset_audio_stream",
            resetID: resetID,
            sessionID: sessionID,
            droppedAfterSequence: droppedAfterSequence,
            resumeFromSequence: resumeFromSequence,
            reason: reason
        ))
    }

    static func heartbeat(heartbeatID: String, clientMonotonicNanos: UInt64) -> ClientCommand {
        .heartbeat(HeartbeatCommand(
            protocolVersion: 1,
            type: "heartbeat",
            heartbeatID: heartbeatID,
            clientMonotonicNanos: clientMonotonicNanos
        ))
    }

    static func resourceSnapshot(snapshotID: String) -> ClientCommand {
        precondition(!snapshotID.isEmpty && snapshotID.count <= 64)
        return .resourceSnapshot(ResourceSnapshotCommand(
            protocolVersion: 1,
            type: "resource_snapshot",
            snapshotID: snapshotID
        ))
    }

    static func resourceCloseBarrier(barrierID: String) -> ClientCommand {
        precondition(!barrierID.isEmpty && barrierID.count <= 64)
        return .resourceCloseBarrier(ResourceCloseBarrierCommand(
            protocolVersion: 1,
            type: "resource_close_barrier",
            barrierID: barrierID
        ))
    }
}
