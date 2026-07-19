import AppKit
@testable import CopilotUI
import XCTest

@MainActor
final class OverlayWindowControllerTests: XCTestCase {
    func testNonOverlayWindowBecomingKeyDemotesOverlay() {
        let controller = OverlayWindowController(model: SuggestionOverlayModel())
        let settingsWindow = NSWindow()
        defer {
            settingsWindow.close()
            controller.close()
        }

        XCTAssertEqual(controller.window?.level, .floating)

        settingsWindow.orderFrontRegardless()
        NotificationCenter.default.post(
            name: NSWindow.didBecomeKeyNotification,
            object: settingsWindow
        )

        XCTAssertEqual(controller.window?.level, .normal)
    }

    func testClosingLastPresentedWindowRestoresFloatingOverlay() {
        let controller = OverlayWindowController(model: SuggestionOverlayModel())
        let settingsWindow = NSWindow()
        let childWindow = NSWindow()
        defer {
            childWindow.close()
            settingsWindow.close()
            controller.close()
        }

        settingsWindow.orderFrontRegardless()
        NotificationCenter.default.post(
            name: NSWindow.didBecomeKeyNotification,
            object: settingsWindow
        )
        XCTAssertEqual(controller.window?.level, .normal)

        childWindow.orderFrontRegardless()
        NotificationCenter.default.post(
            name: NSWindow.didBecomeKeyNotification,
            object: childWindow
        )
        NotificationCenter.default.post(
            name: NSWindow.willCloseNotification,
            object: childWindow
        )

        XCTAssertEqual(controller.window?.level, .normal)

        NotificationCenter.default.post(
            name: NSWindow.willCloseNotification,
            object: settingsWindow
        )

        XCTAssertEqual(controller.window?.level, .floating)
    }

    func testClosingUntrackedWindowDoesNotRestoreOverlayWhileSettingsRemainsOpen() {
        let controller = OverlayWindowController(model: SuggestionOverlayModel())
        let settingsWindow = NSWindow()
        let unrelatedWindow = NSWindow()
        defer {
            settingsWindow.close()
            controller.close()
        }

        settingsWindow.orderFrontRegardless()
        NotificationCenter.default.post(
            name: NSWindow.didBecomeKeyNotification,
            object: settingsWindow
        )
        NotificationCenter.default.post(
            name: NSWindow.willCloseNotification,
            object: unrelatedWindow
        )

        XCTAssertEqual(controller.window?.level, .normal)
    }

    func testShowingOverlayAgainKeepsPresentedWindowInFront() throws {
        let controller = OverlayWindowController(model: SuggestionOverlayModel())
        let settingsWindow = NSWindow(
            contentRect: NSRect(x: 100, y: 100, width: 320, height: 240),
            styleMask: [.titled],
            backing: .buffered,
            defer: false
        )
        defer {
            settingsWindow.close()
            controller.close()
        }

        controller.showWindow(nil)
        settingsWindow.orderFrontRegardless()
        NotificationCenter.default.post(
            name: NSWindow.didBecomeKeyNotification,
            object: settingsWindow
        )

        controller.toggleVisibility()
        controller.toggleVisibility()

        let overlayWindow = try XCTUnwrap(controller.window)
        XCTAssertEqual(overlayWindow.level, .normal)
        XCTAssertLessThan(settingsWindow.orderedIndex, overlayWindow.orderedIndex)
    }

    func testPresentedWindowChangesDoNotRevealHiddenOverlay() throws {
        let controller = OverlayWindowController(model: SuggestionOverlayModel())
        let settingsWindow = NSWindow()
        let childWindow = NSWindow()
        defer {
            childWindow.close()
            settingsWindow.close()
            controller.close()
        }

        controller.showWindow(nil)
        settingsWindow.orderFrontRegardless()
        NotificationCenter.default.post(
            name: NSWindow.didBecomeKeyNotification,
            object: settingsWindow
        )
        controller.toggleVisibility()
        let overlayWindow = try XCTUnwrap(controller.window)
        XCTAssertFalse(overlayWindow.isVisible)

        childWindow.orderFrontRegardless()
        NotificationCenter.default.post(
            name: NSWindow.didBecomeKeyNotification,
            object: childWindow
        )
        XCTAssertFalse(overlayWindow.isVisible)

        NotificationCenter.default.post(
            name: NSWindow.willCloseNotification,
            object: childWindow
        )
        XCTAssertFalse(overlayWindow.isVisible)
    }

    func testShowingOverlaySkipsHiddenChildAndStaysBelowVisibleSettings() throws {
        let controller = OverlayWindowController(model: SuggestionOverlayModel())
        let settingsWindow = NSWindow()
        let childWindow = NSWindow()
        defer {
            childWindow.close()
            settingsWindow.close()
            controller.close()
        }

        controller.showWindow(nil)
        settingsWindow.orderFrontRegardless()
        NotificationCenter.default.post(
            name: NSWindow.didBecomeKeyNotification,
            object: settingsWindow
        )
        childWindow.orderFrontRegardless()
        NotificationCenter.default.post(
            name: NSWindow.didBecomeKeyNotification,
            object: childWindow
        )
        childWindow.orderOut(nil)
        NotificationCenter.default.post(
            name: NSWindow.didBecomeKeyNotification,
            object: childWindow
        )

        controller.toggleVisibility()
        controller.toggleVisibility()

        let overlayWindow = try XCTUnwrap(controller.window)
        XCTAssertEqual(overlayWindow.level, .normal)
        XCTAssertLessThan(settingsWindow.orderedIndex, overlayWindow.orderedIndex)
    }

    func testTrackedPresentedWindowIsNotStronglyRetained() {
        let controller = OverlayWindowController(model: SuggestionOverlayModel())
        weak var releasedWindow: NSWindow?

        autoreleasepool {
            let presentedWindow = NSWindow()
            releasedWindow = presentedWindow
            NotificationCenter.default.post(
                name: NSWindow.didBecomeKeyNotification,
                object: presentedWindow
            )
        }

        XCTAssertNil(releasedWindow)
        _ = controller
    }

    func testClosingSettingsRestoresFloatingWhenOnlyHiddenChildRemainsTracked() {
        let controller = OverlayWindowController(model: SuggestionOverlayModel())
        let settingsWindow = NSWindow()
        let childWindow = NSWindow()
        defer {
            childWindow.close()
            settingsWindow.close()
            controller.close()
        }

        settingsWindow.orderFrontRegardless()
        NotificationCenter.default.post(
            name: NSWindow.didBecomeKeyNotification,
            object: settingsWindow
        )
        childWindow.orderFrontRegardless()
        NotificationCenter.default.post(
            name: NSWindow.didBecomeKeyNotification,
            object: childWindow
        )
        childWindow.orderOut(nil)
        NotificationCenter.default.post(
            name: NSWindow.didBecomeKeyNotification,
            object: childWindow
        )

        NotificationCenter.default.post(
            name: NSWindow.willCloseNotification,
            object: settingsWindow
        )

        XCTAssertEqual(controller.window?.level, .floating)
    }
}
