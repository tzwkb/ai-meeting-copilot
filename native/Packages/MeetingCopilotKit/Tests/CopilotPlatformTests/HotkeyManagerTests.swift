@testable import CopilotPlatform
import XCTest

@MainActor
final class HotkeyManagerTests: XCTestCase {
    func testDefaultBindingsDispatchExpectedActions() async {
        let registrar = FakeHotkeyRegistrar()
        let preferences = MemoryHotkeyPreferences()
        let manager = HotkeyManager(registrar: registrar, preferences: preferences)
        var fired: [HotkeyAction] = []
        let handlers: [HotkeyAction: HotkeyHandler] = Dictionary(
            uniqueKeysWithValues: HotkeyAction.allCases.map { action -> (HotkeyAction, HotkeyHandler) in
                (action, { fired.append(action) })
            }
        )
        manager.start(handlers: handlers)

        for (action, shortcut) in HotkeyManager.defaultShortcuts {
            registrar.fire(shortcut)
            await Task.yield()
            XCTAssertEqual(fired.last, action)
        }
        XCTAssertTrue(manager.conflicts.isEmpty)
    }

    func testConflictIsVisibleAndNeverRegistered() {
        let registrar = FakeHotkeyRegistrar()
        registrar.unavailable.insert(HotkeyManager.defaultShortcuts[.cycleLanguage]!)
        let manager = HotkeyManager(
            registrar: registrar,
            preferences: MemoryHotkeyPreferences()
        )
        let handlers: [HotkeyAction: HotkeyHandler] = Dictionary(
            uniqueKeysWithValues: HotkeyAction.allCases.map { action -> (HotkeyAction, HotkeyHandler) in
                (action, {})
            }
        )
        manager.start(handlers: handlers)

        XCTAssertNotNil(manager.conflicts[.cycleLanguage])
        XCTAssertFalse(registrar.registered.contains(
            HotkeyManager.defaultShortcuts[.cycleLanguage]!
        ))
    }

    func testDuplicateConfiguredBindingDoesNotShadowFirstOwner() {
        let registrar = FakeHotkeyRegistrar()
        let preferences = MemoryHotkeyPreferences()
        let force = HotkeyManager.defaultShortcuts[.forceGenerate]!
        preferences.save(force, for: .cycleLanguage)
        let manager = HotkeyManager(registrar: registrar, preferences: preferences)
        let handlers: [HotkeyAction: HotkeyHandler] = Dictionary(
            uniqueKeysWithValues: HotkeyAction.allCases.map { action -> (HotkeyAction, HotkeyHandler) in
                (action, {})
            }
        )
        manager.start(handlers: handlers)

        XCTAssertEqual(registrar.registered.filter { $0 == force }.count, 1)
        XCTAssertNotNil(manager.conflicts[.cycleLanguage])
    }
}

private final class FakeHotkeyRegistrar: HotkeyRegistering, @unchecked Sendable {
    var unavailable: Set<HotkeyShortcut> = []
    private(set) var registered: [HotkeyShortcut] = []
    private var handlers: [HotkeyShortcut: @Sendable () -> Void] = [:]
    private var shortcutsByID: [UInt32: HotkeyShortcut] = [:]

    func isAvailable(_ shortcut: HotkeyShortcut) -> Bool {
        !unavailable.contains(shortcut)
    }

    func register(
        id: UInt32,
        shortcut: HotkeyShortcut,
        handler: @escaping @Sendable () -> Void
    ) throws -> HotkeyToken {
        registered.append(shortcut)
        handlers[shortcut] = handler
        shortcutsByID[id] = shortcut
        return HotkeyToken(id: id)
    }

    func unregister(_ token: HotkeyToken) {
        guard let shortcut = shortcutsByID.removeValue(forKey: token.id) else { return }
        handlers.removeValue(forKey: shortcut)
    }

    func fire(_ shortcut: HotkeyShortcut) {
        handlers[shortcut]?()
    }
}

private final class MemoryHotkeyPreferences: HotkeyPreferenceStoring, @unchecked Sendable {
    private var values: [HotkeyAction: HotkeyShortcut] = [:]

    func load(_ action: HotkeyAction) -> HotkeyShortcut? { values[action] }
    func save(_ shortcut: HotkeyShortcut, for action: HotkeyAction) { values[action] = shortcut }
}
