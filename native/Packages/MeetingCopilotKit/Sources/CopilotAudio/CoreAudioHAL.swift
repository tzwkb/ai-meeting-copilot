import CoreAudio
import Foundation
import CopilotCore
import CopilotRealtimeRing

public enum CoreAudioHALError: Error, Sendable, Equatable, CustomStringConvertible {
    case operationFailed(operation: String, status: OSStatus)
    case missingTapUID(AudioObjectID)
    case missingIOProcID
    case ingressAllocationFailed

    public init(operation: String, status: OSStatus) {
        self = .operationFailed(operation: operation, status: status)
    }

    public var description: String {
        switch self {
        case let .operationFailed(operation, status):
            "\(operation) failed with OSStatus \(status)"
        case let .missingTapUID(tapID):
            "tap \(tapID) did not publish a UID"
        case .missingIOProcID:
            "AudioDeviceCreateIOProcID returned no IOProc"
        case .ingressAllocationFailed:
            "failed to allocate realtime ingress ring"
        }
    }
}

public final class RealtimeIngressHandle: @unchecked Sendable {
    let ring: OpaquePointer
    public let slotCount: Int
    public let maxPlanes: Int
    public let bytesPerSlot: Int
    public let channel: AudioChannel

    public init?(
        slotCount: Int,
        maxPlanes: Int = 8,
        bytesPerSlot: Int,
        channel: AudioChannel = .remote,
        clock: ContinuousTime = .system
    ) {
        guard slotCount >= 2,
              maxPlanes > 0,
              bytesPerSlot > 0,
              slotCount <= Int(UInt32.max),
              maxPlanes <= Int(UInt32.max),
              bytesPerSlot <= Int(UInt32.max),
              let ring = amc_ring_create(
                  UInt32(slotCount),
                  UInt32(maxPlanes),
                  UInt32(bytesPerSlot),
                  clock.timebase.numerator,
                  clock.timebase.denominator
              ) else {
            return nil
        }
        self.ring = ring
        self.slotCount = slotCount
        self.maxPlanes = maxPlanes
        self.bytesPerSlot = bytesPerSlot
        self.channel = channel
    }

    deinit {
        amc_ring_destroy(ring)
    }

    public static func testing(
        slotCount: Int,
        bytesPerSlot: Int,
        maxPlanes: Int = 8,
        channel: AudioChannel = .remote
    ) -> RealtimeIngressHandle {
        guard let handle = RealtimeIngressHandle(
            slotCount: slotCount,
            maxPlanes: maxPlanes,
            bytesPerSlot: bytesPerSlot,
            channel: channel,
            clock: ContinuousTime(timebase: .init(numerator: 1, denominator: 1))
        ) else {
            preconditionFailure("invalid testing ingress dimensions")
        }
        return handle
    }

    public var dropCount: UInt64 {
        amc_ring_drop_count(ring)
    }

    public func clear() {
        amc_ring_clear(ring)
    }

    public func makeConsumer() -> RealtimeIngressConsumer {
        RealtimeIngressConsumer(handle: self)
    }

    func configure(format: AudioStreamBasicDescription) {
        var format = format
        amc_ring_set_format(ring, &format)
    }

    func discardPendingAndMarkDiscontinuity() {
        amc_ring_discard_pending(ring)
        amc_ring_mark_discontinuity(ring)
    }
}

public final class RealtimeIngressConsumer: @unchecked Sendable {
    private let handle: RealtimeIngressHandle
    private var planes: [AMCRingPlaneMetadata]
    private var payload: [UInt8]

    fileprivate init(handle: RealtimeIngressHandle) {
        self.handle = handle
        planes = Array(repeating: AMCRingPlaneMetadata(), count: handle.maxPlanes)
        payload = Array(repeating: 0, count: handle.bytesPerSlot)
    }

    public func pop() -> RealtimeIngressFrame? {
        var metadata = AMCRingFrameMetadata()
        let didPop = planes.withUnsafeMutableBufferPointer { planeBuffer in
            payload.withUnsafeMutableBytes { payloadBuffer in
                amc_ring_pop(
                    handle.ring,
                    &metadata,
                    planeBuffer.baseAddress,
                    UInt32(planeBuffer.count),
                    payloadBuffer.baseAddress,
                    UInt32(payloadBuffer.count)
                )
            }
        }
        guard didPop else { return nil }
        let copiedPlanes = planes.prefix(Int(metadata.plane_count)).map { plane in
            let start = Int(plane.payload_offset)
            let end = start + Int(plane.byte_count)
            return RealtimeAudioPlane(
                channelCount: plane.channel_count,
                bytes: Data(payload[start..<end])
            )
        }
        return RealtimeIngressFrame(
            channel: handle.channel,
            captureTimestampNanoseconds: metadata.capture_timestamp_ns,
            format: metadata.format,
            planes: copiedPlanes,
            discontinuity: metadata.flags & UInt32(AMC_RING_FRAME_DISCONTINUITY) != 0
        )
    }
}

public struct RealtimeAudioPlane: Sendable, Equatable {
    public let channelCount: UInt32
    public let bytes: Data
}

public struct RealtimeIngressFrame: @unchecked Sendable {
    public let channel: AudioChannel
    public let captureTimestampNanoseconds: UInt64
    public let format: AudioStreamBasicDescription
    public let planes: [RealtimeAudioPlane]
    public let discontinuity: Bool

    public var rootMeanSquare: Double {
        var sum = 0.0
        var count = 0
        let isFloat = format.mFormatFlags & kAudioFormatFlagIsFloat != 0
        for plane in planes {
            plane.bytes.withUnsafeBytes { bytes in
                if isFloat && format.mBitsPerChannel == 32 {
                    for offset in stride(from: 0, to: bytes.count - (bytes.count % 4), by: 4) {
                        let value = Double(bytes.loadUnaligned(fromByteOffset: offset, as: Float.self))
                        sum += value * value
                        count += 1
                    }
                } else if format.mBitsPerChannel == 16 {
                    for offset in stride(from: 0, to: bytes.count - (bytes.count % 2), by: 2) {
                        let sample = bytes.loadUnaligned(fromByteOffset: offset, as: Int16.self)
                        let value = Double(sample) / Double(Int16.max)
                        sum += value * value
                        count += 1
                    }
                }
            }
        }
        return count == 0 ? 0 : sqrt(sum / Double(count))
    }
}

public protocol AudioTapHAL: Sendable {
    func createTap(scope: CaptureScope) throws -> AudioObjectID
    func createAggregateDevice(tapID: AudioObjectID) throws -> AudioObjectID
    func createIOProc(
        deviceID: AudioObjectID,
        tapID: AudioObjectID,
        ingress: RealtimeIngressHandle
    ) throws -> AudioDeviceIOProcToken
    func startDevice(_ deviceID: AudioObjectID, ioProcID: AudioDeviceIOProcToken) throws
    func stopDevice(_ deviceID: AudioObjectID, ioProcID: AudioDeviceIOProcToken) throws
    func destroyIOProc(_ ioProcID: AudioDeviceIOProcToken, deviceID: AudioObjectID) throws
    func destroyAggregateDevice(_ deviceID: AudioObjectID) throws
    func destroyTap(_ tapID: AudioObjectID) throws
}

public struct AudioDeviceIOProcToken: @unchecked Sendable {
    let rawValue: OpaquePointer

    init(_ rawValue: OpaquePointer) {
        self.rawValue = rawValue
    }

    static func testing() -> AudioDeviceIOProcToken {
        AudioDeviceIOProcToken(OpaquePointer(bitPattern: 1)!)
    }
}

public final class CoreAudioHAL: AudioTapHAL, @unchecked Sendable {
    private let planner: AudioTapDescriptionPlanner
    private var tapUIDs: [AudioObjectID: CFString] = [:]

    public init(planner: AudioTapDescriptionPlanner = AudioTapDescriptionPlanner()) {
        self.planner = planner
    }

    public func createTap(scope: CaptureScope) throws -> AudioObjectID {
        let resolvedScope = try planner.plan(for: scope)
        let description = Self.makeTapDescription(for: resolvedScope)

        var tapID = AudioObjectID(kAudioObjectUnknown)
        try check(AudioHardwareCreateProcessTap(description, &tapID), "createProcessTap")
        do {
            tapUIDs[tapID] = try tapUID(for: tapID)
        } catch {
            try check(AudioHardwareDestroyProcessTap(tapID), "rollbackDestroyTap")
            throw error
        }
        return tapID
    }

    static func makeTapDescription(for resolvedScope: ResolvedCaptureScope) -> CATapDescription {
        let description = CATapDescription()
        description.name = "AI Meeting Copilot System Audio"
        description.isPrivate = true
        description.isMixdown = true
        description.isMono = true
        description.muteBehavior = CATapMuteBehavior(rawValue: 0) ?? description.muteBehavior
        switch resolvedScope {
        case let .processes(objectIDs):
            description.processes = objectIDs
            description.isExclusive = false
        case let .allSystem(excluding: objectIDs):
            description.processes = objectIDs
            description.isExclusive = true
        }
        return description
    }

    public func createAggregateDevice(tapID: AudioObjectID) throws -> AudioObjectID {
        guard let tapUID = tapUIDs[tapID] else {
            throw CoreAudioHALError.missingTapUID(tapID)
        }
        let aggregateUID = UUID().uuidString
        let description: [String: Any] = [
            kAudioAggregateDeviceNameKey: "AI Meeting Copilot Tap \(aggregateUID)",
            kAudioAggregateDeviceUIDKey: aggregateUID,
            kAudioAggregateDeviceIsPrivateKey: true,
            kAudioAggregateDeviceTapAutoStartKey: true,
            kAudioAggregateDeviceTapListKey: [[kAudioSubTapUIDKey: tapUID]],
        ]
        var deviceID = AudioObjectID(kAudioObjectUnknown)
        try check(
            AudioHardwareCreateAggregateDevice(description as CFDictionary, &deviceID),
            "createAggregateDevice"
        )
        return deviceID
    }

    public func createIOProc(
        deviceID: AudioObjectID,
        tapID: AudioObjectID,
        ingress: RealtimeIngressHandle
    ) throws -> AudioDeviceIOProcToken {
        ingress.configure(format: try tapFormat(for: tapID))
        var status: OSStatus = noErr
        guard let ioProcID = amc_ring_io_proc_create(
            deviceID,
            ingress.ring,
            &status
        ) else {
            if status != noErr {
                throw CoreAudioHALError(operation: "createIOProc", status: status)
            }
            throw CoreAudioHALError.missingIOProcID
        }
        return AudioDeviceIOProcToken(ioProcID)
    }

    public func startDevice(_ deviceID: AudioObjectID, ioProcID: AudioDeviceIOProcToken) throws {
        _ = deviceID
        try check(amc_ring_io_proc_start(ioProcID.rawValue), "startDevice")
    }

    public func stopDevice(_ deviceID: AudioObjectID, ioProcID: AudioDeviceIOProcToken) throws {
        _ = deviceID
        try check(amc_ring_io_proc_stop(ioProcID.rawValue), "stopDevice")
    }

    public func destroyIOProc(_ ioProcID: AudioDeviceIOProcToken, deviceID: AudioObjectID) throws {
        _ = deviceID
        try check(amc_ring_io_proc_destroy(ioProcID.rawValue), "destroyIOProc")
    }

    public func destroyAggregateDevice(_ deviceID: AudioObjectID) throws {
        try check(AudioHardwareDestroyAggregateDevice(deviceID), "destroyAggregateDevice")
    }

    public func destroyTap(_ tapID: AudioObjectID) throws {
        try check(AudioHardwareDestroyProcessTap(tapID), "destroyTap")
        tapUIDs.removeValue(forKey: tapID)
    }

    private func tapUID(for tapID: AudioObjectID) throws -> CFString {
        var address = propertyAddress(kAudioTapPropertyUID)
        var size = UInt32(MemoryLayout<CFString>.stride)
        var uid: CFString = "" as CFString
        let status = withUnsafeMutablePointer(to: &uid) { pointer in
            AudioObjectGetPropertyData(tapID, &address, 0, nil, &size, pointer)
        }
        try check(status, "getTapUID")
        guard CFStringGetLength(uid) > 0 else {
            throw CoreAudioHALError.missingTapUID(tapID)
        }
        return uid
    }

    private func tapFormat(for tapID: AudioObjectID) throws -> AudioStreamBasicDescription {
        var address = propertyAddress(kAudioTapPropertyFormat)
        var size = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        var format = AudioStreamBasicDescription()
        try check(
            AudioObjectGetPropertyData(tapID, &address, 0, nil, &size, &format),
            "getTapFormat"
        )
        return format
    }

    private func propertyAddress(_ selector: AudioObjectPropertySelector) -> AudioObjectPropertyAddress {
        AudioObjectPropertyAddress(
            mSelector: selector,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
    }

    private func check(_ status: OSStatus, _ operation: String) throws {
        guard status == noErr else {
            throw CoreAudioHALError(operation: operation, status: status)
        }
    }
}
