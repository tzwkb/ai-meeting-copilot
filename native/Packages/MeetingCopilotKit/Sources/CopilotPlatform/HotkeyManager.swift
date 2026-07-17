import Carbon
import Foundation
import Observation

public enum HotkeyAction: String, CaseIterable, Codable, Equatable, Sendable {
    case forceGenerate
    case cycleLanguage
    case toggleOverlay
    case pauseResume
}

public struct HotkeyShortcut: Codable, Equatable, Hashable, Sendable {
    public let keyCode: UInt32
    public let modifiers: UInt32
    public let displayName: String

    public init(keyCode: UInt32, modifiers: UInt32, displayName: String) {
        self.keyCode = keyCode
        self.modifiers = modifiers
        self.displayName = displayName
    }
}

public struct HotkeyToken: Equatable, Hashable, Sendable {
    public let id: UInt32

    public init(id: UInt32) {
        self.id = id
    }
}

public enum HotkeyRegistrationError: Error, Equatable, Sendable {
    case conflict
    case registrationFailed(status: Int32)
}

public protocol HotkeyRegistering: AnyObject, Sendable {
    func isAvailable(_ shortcut: HotkeyShortcut) -> Bool
    func register(
        id: UInt32,
        shortcut: HotkeyShortcut,
        handler: @escaping @Sendable () -> Void
    ) throws -> HotkeyToken
    func unregister(_ token: HotkeyToken)
}

public protocol HotkeyPreferenceStoring: Sendable {
    func load(_ action: HotkeyAction) -> HotkeyShortcut?
    func save(_ shortcut: HotkeyShortcut, for action: HotkeyAction)
}

public typealias HotkeyHandler = @MainActor @Sendable () -> Void

public final class UserDefaultsHotkeyPreferences: HotkeyPreferenceStoring, @unchecked Sendable {
    private let defaults: UserDefaults
    private let keyPrefix: String

    public init(defaults: UserDefaults = .standard, keyPrefix: String = "hotkey.v1") {
        self.defaults = defaults
        self.keyPrefix = keyPrefix
    }

    public func load(_ action: HotkeyAction) -> HotkeyShortcut? {
        guard let data = defaults.data(forKey: key(action)) else { return nil }
        return try? JSONDecoder().decode(HotkeyShortcut.self, from: data)
    }

    public func save(_ shortcut: HotkeyShortcut, for action: HotkeyAction) {
        guard let data = try? JSONEncoder().encode(shortcut) else { return }
        defaults.set(data, forKey: key(action))
    }

    private func key(_ action: HotkeyAction) -> String {
        "\(keyPrefix).\(action.rawValue)"
    }
}

@MainActor
@Observable
public final class HotkeyManager {
    public private(set) var shortcuts: [HotkeyAction: HotkeyShortcut]
    public private(set) var conflicts: [HotkeyAction: String] = [:]

    private let registrar: any HotkeyRegistering
    private let preferences: any HotkeyPreferenceStoring
    private var tokens: [HotkeyAction: HotkeyToken] = [:]

    public init(
        registrar: any HotkeyRegistering,
        preferences: any HotkeyPreferenceStoring = UserDefaultsHotkeyPreferences()
    ) {
        self.registrar = registrar
        self.preferences = preferences
        var configured = Self.defaultShortcuts
        for action in HotkeyAction.allCases {
            if let stored = preferences.load(action) {
                configured[action] = stored
            }
        }
        shortcuts = configured
    }

    public func start(handlers: [HotkeyAction: HotkeyHandler]) {
        stop()
        conflicts = [:]
        var claimed: [HotkeyShortcut: HotkeyAction] = [:]
        for action in HotkeyAction.allCases {
            guard let shortcut = shortcuts[action], let handler = handlers[action] else { continue }
            if let owner = claimed[shortcut] {
                conflicts[action] = "Conflicts with \(owner.rawValue)"
                continue
            }
            guard registrar.isAvailable(shortcut) else {
                conflicts[action] = "Already used by another application"
                continue
            }
            do {
                let id = UInt32(actionIndex(action) + 1)
                let token = try registrar.register(id: id, shortcut: shortcut) {
                    Task { @MainActor in handler() }
                }
                tokens[action] = token
                claimed[shortcut] = action
            } catch {
                conflicts[action] = "Registration failed"
            }
        }
    }

    public func update(_ action: HotkeyAction, shortcut: HotkeyShortcut) {
        shortcuts[action] = shortcut
        preferences.save(shortcut, for: action)
    }

    public func stop() {
        for token in tokens.values {
            registrar.unregister(token)
        }
        tokens.removeAll()
    }

    private func actionIndex(_ action: HotkeyAction) -> Int {
        HotkeyAction.allCases.firstIndex(of: action) ?? 0
    }

    public static let defaultShortcuts: [HotkeyAction: HotkeyShortcut] = [
        .forceGenerate: HotkeyShortcut(
            keyCode: UInt32(kVK_Return),
            modifiers: UInt32(cmdKey),
            displayName: "⌘↵"
        ),
        .cycleLanguage: HotkeyShortcut(
            keyCode: UInt32(kVK_ANSI_L),
            modifiers: UInt32(cmdKey | shiftKey),
            displayName: "⌘⇧L"
        ),
        .toggleOverlay: HotkeyShortcut(
            keyCode: UInt32(kVK_ANSI_M),
            modifiers: UInt32(cmdKey | shiftKey),
            displayName: "⌘⇧M"
        ),
        .pauseResume: HotkeyShortcut(
            keyCode: UInt32(kVK_ANSI_P),
            modifiers: UInt32(cmdKey | shiftKey),
            displayName: "⌘⇧P"
        ),
    ]
}

public final class CarbonHotkeyRegistrar: HotkeyRegistering, @unchecked Sendable {
    private static let signature: OSType = 0x414D4350

    private let lock = NSLock()
    private var eventHandler: EventHandlerRef?
    private var references: [UInt32: EventHotKeyRef] = [:]
    private var handlers: [UInt32: @Sendable () -> Void] = [:]

    public init() {
        var eventType = EventTypeSpec(
            eventClass: OSType(kEventClassKeyboard),
            eventKind: UInt32(kEventHotKeyPressed)
        )
        InstallEventHandler(
            GetApplicationEventTarget(),
            { _, event, context in
                guard let event, let context else { return OSStatus(eventNotHandledErr) }
                let registrar = Unmanaged<CarbonHotkeyRegistrar>
                    .fromOpaque(context)
                    .takeUnretainedValue()
                return registrar.handle(event)
            },
            1,
            &eventType,
            Unmanaged.passUnretained(self).toOpaque(),
            &eventHandler
        )
    }

    deinit {
        lock.lock()
        let registered = Array(references.values)
        references.removeAll()
        handlers.removeAll()
        lock.unlock()
        for reference in registered {
            UnregisterEventHotKey(reference)
        }
        if let eventHandler {
            RemoveEventHandler(eventHandler)
        }
    }

    public func isAvailable(_ shortcut: HotkeyShortcut) -> Bool {
        var reference: EventHotKeyRef?
        let probeID = EventHotKeyID(signature: Self.signature, id: UInt32.max)
        let status = RegisterEventHotKey(
            shortcut.keyCode,
            shortcut.modifiers,
            probeID,
            GetApplicationEventTarget(),
            0,
            &reference
        )
        if let reference {
            UnregisterEventHotKey(reference)
        }
        return status == noErr
    }

    public func register(
        id: UInt32,
        shortcut: HotkeyShortcut,
        handler: @escaping @Sendable () -> Void
    ) throws -> HotkeyToken {
        var reference: EventHotKeyRef?
        let hotkeyID = EventHotKeyID(signature: Self.signature, id: id)
        let status = RegisterEventHotKey(
            shortcut.keyCode,
            shortcut.modifiers,
            hotkeyID,
            GetApplicationEventTarget(),
            0,
            &reference
        )
        guard status == noErr, let reference else {
            if status == eventHotKeyExistsErr { throw HotkeyRegistrationError.conflict }
            throw HotkeyRegistrationError.registrationFailed(status: status)
        }
        lock.lock()
        references[id] = reference
        handlers[id] = handler
        lock.unlock()
        return HotkeyToken(id: id)
    }

    public func unregister(_ token: HotkeyToken) {
        lock.lock()
        let reference = references.removeValue(forKey: token.id)
        handlers.removeValue(forKey: token.id)
        lock.unlock()
        if let reference {
            UnregisterEventHotKey(reference)
        }
    }

    private func handle(_ event: EventRef) -> OSStatus {
        var hotkeyID = EventHotKeyID()
        let status = GetEventParameter(
            event,
            EventParamName(kEventParamDirectObject),
            EventParamType(typeEventHotKeyID),
            nil,
            MemoryLayout<EventHotKeyID>.size,
            nil,
            &hotkeyID
        )
        guard status == noErr, hotkeyID.signature == Self.signature else {
            return OSStatus(eventNotHandledErr)
        }
        lock.lock()
        let handler = handlers[hotkeyID.id]
        lock.unlock()
        guard let handler else { return OSStatus(eventNotHandledErr) }
        handler()
        return noErr
    }
}
