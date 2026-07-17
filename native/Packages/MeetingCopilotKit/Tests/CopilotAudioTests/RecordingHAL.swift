import CoreAudio
@testable import CopilotAudio

final class RecordingHAL: AudioTapHAL, @unchecked Sendable {
    private(set) var calls: [String] = []
    private(set) var scopes: [CaptureScope] = []
    let failAt: String?

    init(failAt: String? = nil) {
        self.failAt = failAt
    }

    func createTap(scope: CaptureScope) throws -> AudioObjectID {
        try record("createTap")
        scopes.append(scope)
        return 101
    }

    func createAggregateDevice(tapID: AudioObjectID) throws -> AudioObjectID {
        try record("createAggregateDevice")
        return 202
    }

    func createIOProc(
        deviceID: AudioObjectID,
        tapID: AudioObjectID,
        ingress: RealtimeIngressHandle
    ) throws -> AudioDeviceIOProcToken {
        try record("createIOProc")
        return .testing()
    }

    func startDevice(_ deviceID: AudioObjectID, ioProcID: AudioDeviceIOProcToken) throws {
        try record("startDevice")
    }

    func stopDevice(_ deviceID: AudioObjectID, ioProcID: AudioDeviceIOProcToken) throws {
        try record("stopDevice")
    }

    func destroyIOProc(_ ioProcID: AudioDeviceIOProcToken, deviceID: AudioObjectID) throws {
        try record("destroyIOProc")
    }

    func destroyAggregateDevice(_ deviceID: AudioObjectID) throws {
        try record("destroyAggregateDevice")
    }

    func destroyTap(_ tapID: AudioObjectID) throws {
        try record("destroyTap")
    }

    private func record(_ call: String) throws {
        calls.append(call)
        if failAt == call {
            throw RecordingHALError.injected(call)
        }
    }
}

enum RecordingHALError: Error, Equatable {
    case injected(String)
}

actor RecordingResetSink: CaptureResetRequesting {
    private(set) var reasons: [CaptureResetReason] = []

    func requestReset(reason: CaptureResetReason) async {
        reasons.append(reason)
    }
}
