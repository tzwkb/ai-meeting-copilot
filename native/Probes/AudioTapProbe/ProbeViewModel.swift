import CoreAudio
import Combine
import Foundation
import CopilotAudio

enum ProbePermissionStatus: String {
    case notDetermined = "未探测（首次开始捕获时系统会请求权限）"
    case authorized = "已授权"
    case denied = "已拒绝"
    case unavailable = "不可用"
}

enum ProbeCaptureMode: String, CaseIterable, Identifiable {
    case selectedProcesses = "指定进程"
    case allSystem = "全部系统声音"

    var id: Self { self }
}

@MainActor
final class ProbeViewModel: ObservableObject {
    @Published var permissionStatus: ProbePermissionStatus = .notDetermined
    @Published var captureMode: ProbeCaptureMode = .selectedProcesses
    @Published var processIDsText = ""
    @Published private(set) var resolvedObjectIDs: [AudioObjectID] = []
    @Published private(set) var framesPerSecond = 0
    @Published private(set) var rootMeanSquare = 0.0
    @Published private(set) var sampleRate = 0.0
    @Published private(set) var deviceID = AudioObjectID(kAudioObjectUnknown)
    @Published private(set) var discontinuityCount: UInt64 = 0
    @Published private(set) var ringDrops: UInt64 = 0
    @Published private(set) var lastCoreAudioError: String?
    @Published private(set) var isRunning = false

    private let planner: AudioTapDescriptionPlanner
    private let ingress: RealtimeIngressHandle
    private let capture: SystemAudioTapCapture
    private var consumerTask: Task<Void, Never>?
    private var frameWindowStart = ContinuousTime.system.nowNanoseconds()
    private var framesInWindow = 0
    private lazy var deviceMonitor = AudioDeviceMonitor { [weak self] event in
        Task { @MainActor [weak self] in
            await self?.handleDeviceEvent(event)
        }
    }

    init() {
        let planner = AudioTapDescriptionPlanner()
        self.planner = planner
        guard let ingress = RealtimeIngressHandle(
            slotCount: 128,
            maxPlanes: 8,
            bytesPerSlot: 262_144
        ) else {
            preconditionFailure("unable to allocate probe ingress")
        }
        self.ingress = ingress
        capture = SystemAudioTapCapture(hal: CoreAudioHAL(planner: planner))
    }

    deinit {
        consumerTask?.cancel()
    }

    func start() async {
        guard !isRunning else { return }
        do {
            let scope = try captureScope()
            resolvedObjectIDs = try resolvedIDs(for: scope)
            try deviceMonitor.start()
            let snapshot = try deviceMonitor.snapshot()
            deviceID = snapshot.deviceID
            sampleRate = snapshot.sampleRate
            try await capture.start(scope: scope, ingress: ingress)
            permissionStatus = .authorized
            lastCoreAudioError = nil
            isRunning = true
            startConsumer()
        } catch {
            deviceMonitor.stop()
            classify(error)
        }
    }

    func stop() async {
        consumerTask?.cancel()
        consumerTask = nil
        deviceMonitor.stop()
        await capture.stop()
        isRunning = false
        framesPerSecond = 0
    }

    private func captureScope() throws -> CaptureScope {
        let pids = try parsedPIDs()
        switch captureMode {
        case .selectedProcesses:
            guard !pids.isEmpty else { throw ProbeInputError.missingSelectedPID }
            return .processes(pids)
        case .allSystem:
            return .allSystem(excluding: pids)
        }
    }

    private func parsedPIDs() throws -> Set<pid_t> {
        let tokens = processIDsText
            .split(whereSeparator: { $0 == "," || $0.isWhitespace })
            .map(String.init)
        var result = Set<pid_t>()
        for token in tokens {
            guard let value = Int32(token), value > 0 else {
                throw ProbeInputError.invalidPID(token)
            }
            result.insert(value)
        }
        return result
    }

    private func resolvedIDs(for scope: CaptureScope) throws -> [AudioObjectID] {
        switch try planner.plan(for: scope) {
        case let .processes(objectIDs), let .allSystem(excluding: objectIDs):
            objectIDs
        }
    }

    private func startConsumer() {
        let consumer = ingress.makeConsumer()
        let ingress = ingress
        consumerTask = Task.detached(priority: .userInitiated) { [weak self] in
            while !Task.isCancelled {
                if let frame = consumer.pop() {
                    let drops = ingress.dropCount
                    let rootMeanSquare = frame.rootMeanSquare
                    await self?.consume(
                        sampleRate: frame.format.mSampleRate,
                        rootMeanSquare: rootMeanSquare,
                        discontinuity: frame.discontinuity,
                        drops: drops
                    )
                } else {
                    try? await Task.sleep(nanoseconds: 5_000_000)
                }
            }
        }
    }

    private func consume(
        sampleRate: Double,
        rootMeanSquare: Double,
        discontinuity: Bool,
        drops: UInt64
    ) {
        self.rootMeanSquare = rootMeanSquare
        self.sampleRate = sampleRate
        ringDrops = drops
        if discontinuity {
            discontinuityCount &+= 1
        }
        framesInWindow += 1
        let now = ContinuousTime.system.nowNanoseconds()
        if now - frameWindowStart >= 1_000_000_000 {
            framesPerSecond = framesInWindow
            framesInWindow = 0
            frameWindowStart = now
        }
    }

    private func handleDeviceEvent(_ event: AudioDeviceEvent) async {
        deviceID = event.snapshot.deviceID
        sampleRate = event.snapshot.sampleRate
        guard isRunning else { return }
        do {
            try await capture.restartAfterDiscontinuity(event.reason)
            lastCoreAudioError = nil
        } catch {
            classify(error)
            isRunning = false
        }
    }

    private func classify(_ error: Error) {
        lastCoreAudioError = String(describing: error)
        if let halError = error as? CoreAudioHALError,
           case let .operationFailed(_, status) = halError,
           status == kAudioDevicePermissionsError {
            permissionStatus = .denied
        } else if error is CoreAudioHALError {
            permissionStatus = .unavailable
        }
    }
}

private enum ProbeInputError: Error, CustomStringConvertible {
    case missingSelectedPID
    case invalidPID(String)

    var description: String {
        switch self {
        case .missingSelectedPID:
            "指定进程模式至少需要一个 PID"
        case let .invalidPID(value):
            "无效 PID：\(value)"
        }
    }
}
