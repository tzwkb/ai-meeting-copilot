import AppKit
@testable import CopilotUI
import XCTest

@MainActor
final class OverlayWindowControllerTests: XCTestCase {
    func testExpansionChangesHeightWhilePreservingTopAndWidth() throws {
        let model = SuggestionOverlayModel()
        let controller = OverlayWindowController(model: model)
        defer { controller.close() }

        let window = try XCTUnwrap(controller.window)
        let visible = try XCTUnwrap(window.screen?.visibleFrame ?? NSScreen.main?.visibleFrame)
        let start = NSRect(
            x: visible.midX - 270,
            y: visible.maxY - 260,
            width: 540,
            height: 260
        )
        window.setFrame(start, display: false)

        model.toggleExpanded()

        XCTAssertEqual(window.frame.height, min(560, visible.height), accuracy: 1)
        XCTAssertEqual(window.frame.width, start.width, accuracy: 1)
        XCTAssertEqual(window.frame.maxY, start.maxY, accuracy: 1)

        model.toggleExpanded()

        XCTAssertEqual(window.frame.height, min(260, visible.height), accuracy: 1)
        XCTAssertEqual(window.frame.maxY, start.maxY, accuracy: 1)
    }

    func testHiddenOverlayResizesWithoutBecomingVisible() throws {
        let model = SuggestionOverlayModel()
        let controller = OverlayWindowController(model: model)
        defer { controller.close() }

        let window = try XCTUnwrap(controller.window)
        let visible = try XCTUnwrap(window.screen?.visibleFrame ?? NSScreen.main?.visibleFrame)
        XCTAssertFalse(window.isVisible)

        model.isExpanded = true

        XCTAssertFalse(window.isVisible)
        XCTAssertEqual(window.frame.height, min(560, visible.height), accuracy: 1)
    }

    func testRepeatedExpansionValueDoesNotReapplyLayout() throws {
        let model = SuggestionOverlayModel()
        let controller = OverlayWindowController(model: model)
        defer { controller.close() }

        let window = try XCTUnwrap(controller.window)
        var manualFrame = window.frame
        manualFrame.size.height = 300
        window.setFrame(manualFrame, display: false)

        model.isExpanded = false

        XCTAssertEqual(window.frame.height, 300, accuracy: 1)
    }

    func testExpansionCapsHeightToActiveVisibleFrame() throws {
        let activeVisible = NSRect(x: 100, y: 100, width: 600, height: 320)
        let model = SuggestionOverlayModel()
        let controller = OverlayWindowController(
            model: model,
            visibleFrameProvider: { _ in activeVisible }
        )
        defer { controller.close() }

        let window = try XCTUnwrap(controller.window)
        window.setFrame(
            NSRect(x: 130, y: activeVisible.maxY - 260, width: 540, height: 260),
            display: false
        )

        model.toggleExpanded()

        XCTAssertEqual(window.frame.height, activeVisible.height, accuracy: 1)
        XCTAssertEqual(window.frame.maxY, activeVisible.maxY, accuracy: 1)
    }

    func testVisibleOverlaySkipsAnimationWhenReduceMotionIsEnabled() throws {
        var appliedAnimations: [Bool] = []
        let model = SuggestionOverlayModel()
        let controller = OverlayWindowController(
            model: model,
            reduceMotionProvider: { true },
            frameApplier: { window, frame, animate in
                appliedAnimations.append(animate)
                window.setFrame(frame, display: true, animate: false)
            }
        )
        defer { controller.close() }

        controller.showWindow(nil)
        XCTAssertTrue(try XCTUnwrap(controller.window).isVisible)

        model.toggleExpanded()

        XCTAssertEqual(appliedAnimations.last, false)
    }

    func testVisibleOverlayAnimatesWhenReduceMotionIsDisabled() throws {
        var appliedAnimations: [Bool] = []
        let model = SuggestionOverlayModel()
        let controller = OverlayWindowController(
            model: model,
            reduceMotionProvider: { false },
            frameApplier: { window, frame, animate in
                appliedAnimations.append(animate)
                window.setFrame(frame, display: true, animate: false)
            }
        )
        defer { controller.close() }

        controller.showWindow(nil)
        XCTAssertTrue(try XCTUnwrap(controller.window).isVisible)

        model.toggleExpanded()

        XCTAssertEqual(appliedAnimations.last, true)
    }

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
