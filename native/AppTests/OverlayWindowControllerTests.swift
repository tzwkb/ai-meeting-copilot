import AppKit
@testable import CopilotUI
import XCTest

@MainActor
final class OverlayWindowControllerTests: XCTestCase {
    func testClosedOverlayIgnoresExpansionChanges() {
        var frameApplierCallCount = 0
        let model = SuggestionOverlayModel()
        let controller = OverlayWindowController(
            model: model,
            frameApplier: { window, frame, _ in
                frameApplierCallCount += 1
                window.setFrame(frame, display: false)
            }
        )
        let callsBeforeClose = frameApplierCallCount

        controller.close()
        model.isExpanded = true

        XCTAssertEqual(frameApplierCallCount, callsBeforeClose)
    }

    func testClosingOlderControllerKeepsNewerExpansionRegistrationActive() {
        let model = SuggestionOverlayModel()
        var oldControllerApplyCount = 0
        let oldController = OverlayWindowController(
            model: model,
            frameApplier: { window, frame, _ in
                oldControllerApplyCount += 1
                window.setFrame(frame, display: false)
            }
        )
        var newControllerApplyCount = 0
        let newController = OverlayWindowController(
            model: model,
            frameApplier: { window, frame, _ in
                newControllerApplyCount += 1
                window.setFrame(frame, display: false)
            }
        )
        defer { newController.close() }
        let oldCountBeforeClose = oldControllerApplyCount
        let newCountBeforeToggle = newControllerApplyCount

        oldController.close()
        model.toggleExpanded()

        XCTAssertEqual(oldControllerApplyCount, oldCountBeforeClose)
        XCTAssertEqual(newControllerApplyCount, newCountBeforeToggle + 1)
    }

    func testExpansionUsesLatestVisibleFrameAfterScreenChange() throws {
        let screenA = NSRect(x: 100, y: 100, width: 800, height: 700)
        let screenB = NSRect(x: 1_400, y: 200, width: 760, height: 400)
        var activeVisible = screenA
        let model = SuggestionOverlayModel()
        let controller = OverlayWindowController(
            model: model,
            visibleFrameProvider: { _ in activeVisible }
        )
        defer { controller.close() }

        let window = try XCTUnwrap(controller.window)
        window.setFrame(
            NSRect(x: screenA.midX - 270, y: screenA.maxY - 260, width: 540, height: 260),
            display: false
        )
        activeVisible = screenB

        model.toggleExpanded()

        XCTAssertEqual(window.frame.height, min(560, screenB.height), accuracy: 1)
        XCTAssertGreaterThanOrEqual(window.frame.minX, screenB.minX)
        XCTAssertLessThanOrEqual(window.frame.maxX, screenB.maxX)
        XCTAssertGreaterThanOrEqual(window.frame.minY, screenB.minY)
        XCTAssertLessThanOrEqual(window.frame.maxY, screenB.maxY)
    }

    func testExpansionCapsWidthToLatestVisibleFrame() throws {
        let screenA = NSRect(x: 100, y: 100, width: 1_000, height: 700)
        let screenB = NSRect(x: 1_400, y: 200, width: 480, height: 400)
        var activeVisible = screenA
        let model = SuggestionOverlayModel()
        let controller = OverlayWindowController(
            model: model,
            visibleFrameProvider: { _ in activeVisible }
        )
        defer { controller.close() }

        let window = try XCTUnwrap(controller.window)
        window.setFrame(
            NSRect(x: screenA.minX, y: screenA.maxY - 260, width: 700, height: 260),
            display: false
        )
        activeVisible = screenB

        model.toggleExpanded()

        XCTAssertEqual(window.frame.width, screenB.width, accuracy: 1)
        XCTAssertGreaterThanOrEqual(window.frame.minX, screenB.minX)
        XCTAssertLessThanOrEqual(window.frame.maxX, screenB.maxX)
    }

    func testExpansionClampsEntireFrameWhenTopAnchorCannotFit() throws {
        let visible = NSRect(x: 100, y: 120, width: 600, height: 700)
        let model = SuggestionOverlayModel()
        let controller = OverlayWindowController(
            model: model,
            visibleFrameProvider: { _ in visible }
        )
        defer { controller.close() }

        let window = try XCTUnwrap(controller.window)
        window.setFrame(
            NSRect(x: visible.maxX + 40, y: visible.minY - 80, width: 540, height: 260),
            display: false
        )

        model.toggleExpanded()

        XCTAssertGreaterThanOrEqual(window.frame.minX, visible.minX)
        XCTAssertLessThanOrEqual(window.frame.maxX, visible.maxX)
        XCTAssertGreaterThanOrEqual(window.frame.minY, visible.minY)
        XCTAssertLessThanOrEqual(window.frame.maxY, visible.maxY)
    }

    func testHiddenOverlayResizesWithoutAnimationOrReveal() throws {
        var appliedAnimations: [Bool] = []
        let model = SuggestionOverlayModel()
        let controller = OverlayWindowController(
            model: model,
            frameApplier: { window, frame, animate in
                appliedAnimations.append(animate)
                window.setFrame(frame, display: false)
            }
        )
        defer { controller.close() }

        let window = try XCTUnwrap(controller.window)
        appliedAnimations.removeAll()

        model.toggleExpanded()

        XCTAssertEqual(appliedAnimations.last, false)
        XCTAssertFalse(window.isVisible)
    }

    func testCompactHeightCapsToSmallVisibleFrame() throws {
        let visible = NSRect(x: 100, y: 100, width: 600, height: 240)
        let controller = OverlayWindowController(
            model: SuggestionOverlayModel(),
            visibleFrameProvider: { _ in visible }
        )
        defer { controller.close() }

        XCTAssertEqual(try XCTUnwrap(controller.window).frame.height, 240, accuracy: 1)
    }

    func testExpansionKeepsSettingsAboveOverlay() throws {
        let model = SuggestionOverlayModel()
        let controller = OverlayWindowController(model: model)
        let settingsWindow = NSWindow()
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

        model.toggleExpanded()

        let overlayWindow = try XCTUnwrap(controller.window)
        XCTAssertEqual(overlayWindow.level, .normal)
        XCTAssertLessThan(settingsWindow.orderedIndex, overlayWindow.orderedIndex)
    }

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

    func testOrderingOutTrackedSettingsRestoresVisibleFloatingOverlay() throws {
        let controller = OverlayWindowController(model: SuggestionOverlayModel())
        let settingsWindow = NSWindow()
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
        let overlayWindow = try XCTUnwrap(controller.window)
        XCTAssertTrue(overlayWindow.isVisible)
        XCTAssertEqual(overlayWindow.level, .normal)

        settingsWindow.orderOut(nil)
        NotificationCenter.default.post(
            name: NSWindow.didChangeOcclusionStateNotification,
            object: settingsWindow
        )

        XCTAssertTrue(overlayWindow.isVisible)
        XCTAssertEqual(overlayWindow.level, .floating)
    }

    func testOrderingOutTrackedSettingsDoesNotRevealHiddenOverlay() throws {
        let controller = OverlayWindowController(model: SuggestionOverlayModel())
        let settingsWindow = NSWindow()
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
        let overlayWindow = try XCTUnwrap(controller.window)
        XCTAssertFalse(overlayWindow.isVisible)

        settingsWindow.orderOut(nil)
        NotificationCenter.default.post(
            name: NSWindow.didChangeOcclusionStateNotification,
            object: settingsWindow
        )

        XCTAssertFalse(overlayWindow.isVisible)
        XCTAssertEqual(overlayWindow.level, .floating)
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
