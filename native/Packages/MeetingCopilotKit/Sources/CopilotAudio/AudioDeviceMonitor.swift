import AppKit
import CoreAudio
import Foundation

public protocol AudioDeviceMonitoring: Sendable {
    func start() throws
    func stop()
}

public struct AudioDeviceSnapshot: Sendable, Equatable {
    public let deviceID: AudioObjectID
    public let sampleRate: Double

    public init(deviceID: AudioObjectID, sampleRate: Double) {
        self.deviceID = deviceID
        self.sampleRate = sampleRate
    }
}

public struct AudioDeviceEvent: Sendable, Equatable {
    public let reason: CaptureResetReason
    public let snapshot: AudioDeviceSnapshot
}

public final class AudioDeviceMonitor: AudioDeviceMonitoring, @unchecked Sendable {
    public typealias EventHandler = @Sendable (AudioDeviceEvent) -> Void

    private let queue = DispatchQueue(label: "com.tzwkb.meetingcopilot.audio-device-monitor")
    private let handler: EventHandler
    private var currentDeviceID = AudioObjectID(kAudioObjectUnknown)
    private var systemListener: AudioObjectPropertyListenerBlock?
    private var deviceListener: AudioObjectPropertyListenerBlock?
    private var wakeObserver: NSObjectProtocol?
    private var pendingEvent: DispatchWorkItem?
    private var pendingReason: CaptureResetReason?
    private var monitoring = false

    public init(handler: @escaping EventHandler) {
        self.handler = handler
    }

    deinit {
        stop()
    }

    public func start() throws {
        try queue.sync {
            guard !monitoring else { return }
            currentDeviceID = try readDefaultOutputDevice()
            try installSystemListener()
            try installDeviceListener(for: currentDeviceID)
            installWakeObserver()
            monitoring = true
        }
    }

    public func stop() {
        queue.sync {
            guard monitoring || systemListener != nil || deviceListener != nil else { return }
            pendingEvent?.cancel()
            pendingEvent = nil
            pendingReason = nil
            removeDeviceListener()
            if let systemListener {
                var address = Self.defaultOutputAddress
                _ = AudioObjectRemovePropertyListenerBlock(
                    AudioObjectID(kAudioObjectSystemObject),
                    &address,
                    queue,
                    systemListener
                )
            }
            systemListener = nil
            if let wakeObserver {
                NSWorkspace.shared.notificationCenter.removeObserver(wakeObserver)
            }
            wakeObserver = nil
            monitoring = false
        }
    }

    public func snapshot() throws -> AudioDeviceSnapshot {
        try queue.sync {
            let deviceID = try readDefaultOutputDevice()
            return try readSnapshot(deviceID: deviceID)
        }
    }

    private func installSystemListener() throws {
        let listener: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
            self?.defaultDeviceDidChange()
        }
        var address = Self.defaultOutputAddress
        try check(
            AudioObjectAddPropertyListenerBlock(
                AudioObjectID(kAudioObjectSystemObject),
                &address,
                queue,
                listener
            ),
            "addDefaultOutputListener"
        )
        systemListener = listener
    }

    private func installDeviceListener(for deviceID: AudioObjectID) throws {
        let listener: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
            self?.scheduleDeviceEvent(.deviceChange)
        }
        var rateAddress = Self.sampleRateAddress
        try check(
            AudioObjectAddPropertyListenerBlock(deviceID, &rateAddress, queue, listener),
            "addSampleRateListener"
        )
        var streamAddress = Self.streamConfigurationAddress
        let streamStatus = AudioObjectAddPropertyListenerBlock(
            deviceID,
            &streamAddress,
            queue,
            listener
        )
        guard streamStatus == noErr else {
            _ = AudioObjectRemovePropertyListenerBlock(deviceID, &rateAddress, queue, listener)
            try check(streamStatus, "addStreamConfigurationListener")
            return
        }
        deviceListener = listener
    }

    private func removeDeviceListener() {
        guard currentDeviceID != kAudioObjectUnknown, let deviceListener else { return }
        var rateAddress = Self.sampleRateAddress
        _ = AudioObjectRemovePropertyListenerBlock(
            currentDeviceID,
            &rateAddress,
            queue,
            deviceListener
        )
        var streamAddress = Self.streamConfigurationAddress
        _ = AudioObjectRemovePropertyListenerBlock(
            currentDeviceID,
            &streamAddress,
            queue,
            deviceListener
        )
        self.deviceListener = nil
    }

    private func installWakeObserver() {
        wakeObserver = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didWakeNotification,
            object: nil,
            queue: nil
        ) { [weak self] _ in
            guard let monitor = self else { return }
            monitor.queue.async {
                monitor.scheduleDeviceEvent(.clockDiscontinuity)
            }
        }
    }

    private func defaultDeviceDidChange() {
        do {
            let newDeviceID = try readDefaultOutputDevice()
            removeDeviceListener()
            currentDeviceID = newDeviceID
            try installDeviceListener(for: newDeviceID)
            scheduleDeviceEvent(.deviceChange)
        } catch {
            scheduleDeviceEvent(.deviceChange)
        }
    }

    private func scheduleDeviceEvent(_ reason: CaptureResetReason) {
        if pendingReason == .clockDiscontinuity, reason == .deviceChange {
            return
        }
        pendingEvent?.cancel()
        pendingReason = reason
        let work = DispatchWorkItem { [weak self] in
            guard let self else { return }
            self.pendingEvent = nil
            self.pendingReason = nil
            let snapshot = (try? self.readSnapshot(deviceID: self.currentDeviceID))
                ?? AudioDeviceSnapshot(deviceID: self.currentDeviceID, sampleRate: 0)
            self.handler(AudioDeviceEvent(reason: reason, snapshot: snapshot))
        }
        pendingEvent = work
        queue.asyncAfter(deadline: .now() + .milliseconds(50), execute: work)
    }

    private func readDefaultOutputDevice() throws -> AudioObjectID {
        var address = Self.defaultOutputAddress
        var size = UInt32(MemoryLayout<AudioObjectID>.size)
        var deviceID = AudioObjectID(kAudioObjectUnknown)
        try check(
            AudioObjectGetPropertyData(
                AudioObjectID(kAudioObjectSystemObject),
                &address,
                0,
                nil,
                &size,
                &deviceID
            ),
            "getDefaultOutputDevice"
        )
        return deviceID
    }

    private func readSnapshot(deviceID: AudioObjectID) throws -> AudioDeviceSnapshot {
        var address = Self.sampleRateAddress
        var size = UInt32(MemoryLayout<Float64>.size)
        var sampleRate: Float64 = 0
        try check(
            AudioObjectGetPropertyData(deviceID, &address, 0, nil, &size, &sampleRate),
            "getNominalSampleRate"
        )
        return AudioDeviceSnapshot(deviceID: deviceID, sampleRate: sampleRate)
    }

    private func check(_ status: OSStatus, _ operation: String) throws {
        guard status == noErr else {
            throw CoreAudioHALError(operation: operation, status: status)
        }
    }

    private static var defaultOutputAddress: AudioObjectPropertyAddress {
        AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultOutputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
    }
    private static var sampleRateAddress: AudioObjectPropertyAddress {
        AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyNominalSampleRate,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
    }
    private static var streamConfigurationAddress: AudioObjectPropertyAddress {
        AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyStreamConfiguration,
            mScope: kAudioDevicePropertyScopeOutput,
            mElement: kAudioObjectPropertyElementMain
        )
    }
}
