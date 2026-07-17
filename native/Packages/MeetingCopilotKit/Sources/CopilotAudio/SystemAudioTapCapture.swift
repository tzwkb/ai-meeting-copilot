import CoreAudio
import Darwin
import CopilotCore

public enum CaptureScope: Sendable, Equatable {
    case processes(Set<pid_t>)
    case allSystem(excluding: Set<pid_t>)
}

public protocol SystemAudioCapturing: Sendable {
    func start(scope: CaptureScope, ingress: RealtimeIngressHandle) async throws
    func stop() async
}

public typealias CaptureResetReason = AudioResetReason

public protocol CaptureResetRequesting: Sendable {
    func requestReset(reason: CaptureResetReason) async
}

public struct NoopCaptureResetRequester: CaptureResetRequesting {
    public init() {}
    public func requestReset(reason: CaptureResetReason) async {}
}

public enum SystemAudioTapCaptureError: Error, Sendable, Equatable {
    case alreadyRunning
    case invalidIngressChannel
    case restartWithoutActiveCapture
}

public struct SystemAudioTapState: Sendable, Equatable {
    public let running: Bool
    public let scope: CaptureScope?
    public let tapID: AudioObjectID?
    public let aggregateDeviceID: AudioObjectID?
    public let generation: UInt64
    public let lastError: String?
}

public actor SystemAudioTapCapture: SystemAudioCapturing {
    private struct Resources {
        var tapID: AudioObjectID?
        var aggregateDeviceID: AudioObjectID?
        var ioProcID: AudioDeviceIOProcToken?
        var started = false
    }

    private struct Configuration {
        let scope: CaptureScope
        let ingress: RealtimeIngressHandle
    }

    private let hal: any AudioTapHAL
    private let resetRequester: any CaptureResetRequesting
    private var resources: Resources?
    private var configuration: Configuration?
    private var restarting = false
    public private(set) var generation: UInt64 = 0
    public private(set) var lastError: String?

    public init(
        hal: any AudioTapHAL = CoreAudioHAL(),
        resetRequester: any CaptureResetRequesting = NoopCaptureResetRequester()
    ) {
        self.hal = hal
        self.resetRequester = resetRequester
    }

    public func start(scope: CaptureScope, ingress: RealtimeIngressHandle) async throws {
        guard ingress.channel == .remote else {
            throw SystemAudioTapCaptureError.invalidIngressChannel
        }
        guard resources == nil, !restarting else {
            throw SystemAudioTapCaptureError.alreadyRunning
        }
        let configuration = Configuration(scope: scope, ingress: ingress)
        do {
            resources = try startResources(configuration)
            self.configuration = configuration
            generation &+= 1
            lastError = nil
        } catch {
            lastError = String(describing: error)
            throw error
        }
    }

    public func stop() async {
        guard var resources else { return }
        self.resources = nil
        configuration = nil
        cleanup(&resources)
    }

    public func restartAfterDiscontinuity(_ reason: CaptureResetReason) async throws {
        guard let configuration, var oldResources = resources else {
            throw SystemAudioTapCaptureError.restartWithoutActiveCapture
        }
        restarting = true
        resources = nil
        cleanup(&oldResources)
        await resetRequester.requestReset(reason: reason)
        configuration.ingress.discardPendingAndMarkDiscontinuity()
        do {
            resources = try startResources(configuration)
            generation &+= 1
            lastError = nil
            restarting = false
        } catch {
            lastError = String(describing: error)
            self.configuration = nil
            restarting = false
            throw error
        }
    }

    public func state() -> SystemAudioTapState {
        SystemAudioTapState(
            running: resources?.started == true,
            scope: configuration?.scope,
            tapID: resources?.tapID,
            aggregateDeviceID: resources?.aggregateDeviceID,
            generation: generation,
            lastError: lastError
        )
    }

    private func startResources(_ configuration: Configuration) throws -> Resources {
        var created = Resources()
        do {
            created.tapID = try hal.createTap(scope: configuration.scope)
            created.aggregateDeviceID = try hal.createAggregateDevice(tapID: created.tapID!)
            created.ioProcID = try hal.createIOProc(
                deviceID: created.aggregateDeviceID!,
                tapID: created.tapID!,
                ingress: configuration.ingress
            )
            try hal.startDevice(created.aggregateDeviceID!, ioProcID: created.ioProcID!)
            created.started = true
            return created
        } catch {
            cleanup(&created)
            throw error
        }
    }

    private func cleanup(_ resources: inout Resources) {
        var cleanupErrors: [String] = []
        if resources.started,
           let deviceID = resources.aggregateDeviceID,
           let ioProcID = resources.ioProcID {
            do { try hal.stopDevice(deviceID, ioProcID: ioProcID) }
            catch { cleanupErrors.append(String(describing: error)) }
            resources.started = false
        }
        if let ioProcID = resources.ioProcID,
           let deviceID = resources.aggregateDeviceID {
            do { try hal.destroyIOProc(ioProcID, deviceID: deviceID) }
            catch { cleanupErrors.append(String(describing: error)) }
            resources.ioProcID = nil
        }
        if let deviceID = resources.aggregateDeviceID {
            do { try hal.destroyAggregateDevice(deviceID) }
            catch { cleanupErrors.append(String(describing: error)) }
            resources.aggregateDeviceID = nil
        }
        if let tapID = resources.tapID {
            do { try hal.destroyTap(tapID) }
            catch { cleanupErrors.append(String(describing: error)) }
            resources.tapID = nil
        }
        if !cleanupErrors.isEmpty {
            lastError = cleanupErrors.joined(separator: "; ")
        }
    }
}
