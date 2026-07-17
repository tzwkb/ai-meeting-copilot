import CoreAudio
import Darwin

public struct AudioProcessResolution: Sendable, Equatable {
    public let objectIDs: [AudioObjectID]
    public let unresolvedPIDs: Set<pid_t>

    public init(objectIDs: [AudioObjectID], unresolvedPIDs: Set<pid_t>) {
        self.objectIDs = objectIDs
        self.unresolvedPIDs = unresolvedPIDs
    }
}

public protocol AudioProcessResolving: Sendable {
    func resolve(_ pids: Set<pid_t>) throws -> AudioProcessResolution
}

public protocol AudioProcessObjectQuerying: Sendable {
    func processObjectID(for pid: pid_t) throws -> AudioObjectID
}

public protocol ProcessLivenessChecking: Sendable {
    func isAlive(_ pid: pid_t) -> Bool
}

public struct CoreAudioProcessObjectQuery: AudioProcessObjectQuerying {
    public init() {}

    public func processObjectID(for pid: pid_t) throws -> AudioObjectID {
        var address = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyTranslatePIDToProcessObject,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var qualifier = pid
        var objectID = AudioObjectID(kAudioObjectUnknown)
        var dataSize = UInt32(MemoryLayout<AudioObjectID>.size)
        let status = withUnsafePointer(to: &qualifier) { qualifierPointer in
            AudioObjectGetPropertyData(
                AudioObjectID(kAudioObjectSystemObject),
                &address,
                UInt32(MemoryLayout<pid_t>.size),
                qualifierPointer,
                &dataSize,
                &objectID
            )
        }
        guard status == noErr else {
            throw CoreAudioHALError(operation: "translatePIDToProcessObject", status: status)
        }
        return objectID
    }
}

public struct HALAudioProcessResolver: AudioProcessResolving {
    private let query: any AudioProcessObjectQuerying

    public init(query: any AudioProcessObjectQuerying = CoreAudioProcessObjectQuery()) {
        self.query = query
    }

    public func resolve(_ pids: Set<pid_t>) throws -> AudioProcessResolution {
        var objectIDs = Set<AudioObjectID>()
        var unresolvedPIDs = Set<pid_t>()
        for pid in pids.sorted() {
            let objectID = try query.processObjectID(for: pid)
            if objectID == kAudioObjectUnknown {
                unresolvedPIDs.insert(pid)
            } else {
                objectIDs.insert(objectID)
            }
        }
        return AudioProcessResolution(
            objectIDs: objectIDs.sorted(),
            unresolvedPIDs: unresolvedPIDs
        )
    }
}

public struct SystemProcessLiveness: ProcessLivenessChecking {
    public init() {}

    public func isAlive(_ pid: pid_t) -> Bool {
        guard pid > 0 else { return false }
        if kill(pid, 0) == 0 {
            return true
        }
        return errno == EPERM
    }
}

public enum ResolvedCaptureScope: Sendable, Equatable {
    case processes([AudioObjectID])
    case allSystem(excluding: [AudioObjectID])
}

public enum AudioProcessResolutionError: Error, Sendable, Equatable {
    case emptySelectedScope
    case unresolvedPIDs(Set<pid_t>)
}

public struct AudioTapDescriptionPlanner: Sendable {
    private let resolver: any AudioProcessResolving
    private let liveness: any ProcessLivenessChecking
    private let currentPID: pid_t

    public init(
        resolver: any AudioProcessResolving = HALAudioProcessResolver(),
        liveness: any ProcessLivenessChecking = SystemProcessLiveness(),
        currentPID: pid_t = getpid()
    ) {
        self.resolver = resolver
        self.liveness = liveness
        self.currentPID = currentPID
    }

    public func plan(for scope: CaptureScope) throws -> ResolvedCaptureScope {
        switch scope {
        case let .processes(pids):
            guard !pids.isEmpty else {
                throw AudioProcessResolutionError.emptySelectedScope
            }
            let resolution = try resolver.resolve(pids)
            guard resolution.unresolvedPIDs.isEmpty else {
                throw AudioProcessResolutionError.unresolvedPIDs(resolution.unresolvedPIDs)
            }
            return .processes(resolution.objectIDs)

        case let .allSystem(excluding: pids):
            let resolution = try resolver.resolve(pids.union([currentPID]))
            let stillAlive = Set(resolution.unresolvedPIDs.filter { liveness.isAlive($0) })
            guard stillAlive.isEmpty else {
                throw AudioProcessResolutionError.unresolvedPIDs(stillAlive)
            }
            return .allSystem(excluding: resolution.objectIDs)
        }
    }
}
