import AppKit
import CopilotUI
import SwiftUI

@MainActor
final class OverlayWindowController: NSWindowController, NSWindowDelegate {
    private let frameName = "meeting-copilot.overlay.frame.v1"
    private var presentedWindows: [ObjectIdentifier: WeakWindowReference] = [:]
    private var presentationOrder: [ObjectIdentifier] = []
    private let model: SuggestionOverlayModel
    private let visibleFrameProvider: (NSWindow) -> NSRect?
    private let reduceMotionProvider: () -> Bool
    private let frameApplier: (NSWindow, NSRect, Bool) -> Void
    private var expansionStateRegistration: ExpansionStateActionRegistration?

    private enum OverlayLayout {
        static let compactHeight: CGFloat = 260
        static let expandedHeight: CGFloat = 560
    }

    init(
        model: SuggestionOverlayModel,
        visibleFrameProvider: @escaping (NSWindow) -> NSRect? = { window in
            let screen = window.screen
                ?? NSScreen.screens.first { $0.visibleFrame.intersects(window.frame) }
                ?? NSScreen.main
                ?? NSScreen.screens.first
            return screen?.visibleFrame
        },
        reduceMotionProvider: @escaping () -> Bool = {
            NSWorkspace.shared.accessibilityDisplayShouldReduceMotion
        },
        frameApplier: @escaping (NSWindow, NSRect, Bool) -> Void = { window, frame, animate in
            window.setFrame(frame, display: true, animate: animate)
        }
    ) {
        self.model = model
        self.visibleFrameProvider = visibleFrameProvider
        self.reduceMotionProvider = reduceMotionProvider
        self.frameApplier = frameApplier
        let panel = NSPanel(
            contentRect: NSRect(x: 0, y: 0, width: 540, height: 320),
            styleMask: [.titled, .closable, .resizable, .fullSizeContentView, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        panel.title = "AI Meeting Copilot"
        panel.titleVisibility = .hidden
        panel.titlebarAppearsTransparent = true
        panel.isFloatingPanel = true
        panel.level = .floating
        panel.hidesOnDeactivate = false
        panel.isMovableByWindowBackground = true
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        panel.minSize = NSSize(width: 420, height: 220)
        panel.backgroundColor = .clear
        panel.isOpaque = false
        panel.contentView = NSHostingView(rootView: SuggestionOverlayView(model: model))
        super.init(window: panel)
        expansionStateRegistration = model.configureExpansionStateAction { [weak self] isExpanded in
            self?.applyLayout(isExpanded: isExpanded)
        }
        panel.delegate = self
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(nonOverlayWindowDidBecomeKey(_:)),
            name: NSWindow.didBecomeKeyNotification,
            object: nil
        )
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(nonOverlayWindowWillClose(_:)),
            name: NSWindow.willCloseNotification,
            object: nil
        )
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(nonOverlayWindowDidLeaveScreen(_:)),
            name: windowDidOrderOffScreenNotification,
            object: nil
        )
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(nonOverlayWindowDidLeaveScreen(_:)),
            name: NSWindow.didChangeOcclusionStateNotification,
            object: nil
        )
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(nonOverlayWindowDidLeaveScreen(_:)),
            name: NSWindow.didMiniaturizeNotification,
            object: nil
        )
        restoreAndClampFrame()
        applyLayout(isExpanded: model.isExpanded, animated: false)
    }

    required init?(coder: NSCoder) {
        fatalError("init(coder:) is not supported")
    }

    deinit {
        NotificationCenter.default.removeObserver(self)
    }

    func toggleVisibility() {
        guard let window else { return }
        if window.isVisible {
            window.orderOut(nil)
        } else {
            showWindow(nil)
            orderOverlayForCurrentPresentation()
        }
    }

    func windowDidMove(_: Notification) { persistFrame() }
    func windowDidResize(_: Notification) { persistFrame() }
    func windowWillClose(_: Notification) {
        guard let expansionStateRegistration else { return }
        model.cancelExpansionStateAction(expansionStateRegistration)
        self.expansionStateRegistration = nil
    }

    @objc private func nonOverlayWindowDidBecomeKey(_ notification: Notification) {
        guard
            let overlayWindow = window,
            let presentedWindow = notification.object as? NSWindow,
            presentedWindow !== overlayWindow
        else { return }

        let identifier = ObjectIdentifier(presentedWindow)
        presentedWindows[identifier] = WeakWindowReference(presentedWindow)
        presentationOrder.removeAll { $0 == identifier }
        presentationOrder.append(identifier)
        overlayWindow.level = .normal

        if presentedWindow.isVisible {
            if overlayWindow.isVisible {
                overlayWindow.order(.below, relativeTo: presentedWindow.windowNumber)
            }
            presentedWindow.makeKeyAndOrderFront(nil)
        }
    }

    @objc private func nonOverlayWindowWillClose(_ notification: Notification) {
        guard let presentedWindow = notification.object as? NSWindow else { return }
        let identifier = ObjectIdentifier(presentedWindow)
        guard presentedWindows.removeValue(forKey: identifier) != nil else { return }
        presentationOrder.removeAll { $0 == identifier }

        guard frontmostPresentedWindow != nil else {
            window?.level = .floating
            return
        }
        orderOverlayForCurrentPresentation()
    }

    @objc private func nonOverlayWindowDidLeaveScreen(_ notification: Notification) {
        guard
            let overlayWindow = window,
            let presentedWindow = notification.object as? NSWindow,
            presentedWindow !== overlayWindow,
            !presentedWindow.isVisible || presentedWindow.isMiniaturized
        else { return }

        let identifier = ObjectIdentifier(presentedWindow)
        guard presentedWindows.removeValue(forKey: identifier) != nil else { return }
        presentationOrder.removeAll { $0 == identifier }
        orderOverlayForCurrentPresentation()
    }

    private func orderOverlayForCurrentPresentation() {
        guard let overlayWindow = window else { return }
        guard let presentedWindow = frontmostPresentedWindow else {
            overlayWindow.level = .floating
            if overlayWindow.isVisible {
                overlayWindow.orderFrontRegardless()
            }
            return
        }

        overlayWindow.level = .normal
        if presentedWindow.isVisible {
            if overlayWindow.isVisible {
                overlayWindow.order(.below, relativeTo: presentedWindow.windowNumber)
            }
            presentedWindow.makeKeyAndOrderFront(nil)
        }
    }

    private var frontmostPresentedWindow: NSWindow? {
        while let identifier = presentationOrder.last {
            guard
                let presentedWindow = presentedWindows[identifier]?.window,
                presentedWindow.isVisible
            else {
                presentedWindows.removeValue(forKey: identifier)
                presentationOrder.removeLast()
                continue
            }
            return presentedWindow
        }
        return nil
    }

    private func restoreAndClampFrame() {
        guard let window else { return }
        if !window.setFrameUsingName(frameName) {
            window.center()
        }
        guard let visible = visibleFrame(for: window) else { return }
        var frame = window.frame
        frame.size.width = min(max(frame.width, window.minSize.width), visible.width)
        frame.size.height = min(max(frame.height, window.minSize.height), visible.height)
        frame.origin.x = min(max(frame.minX, visible.minX), visible.maxX - frame.width)
        frame.origin.y = min(max(frame.minY, visible.minY), visible.maxY - frame.height)
        window.setFrame(frame, display: false)
    }

    private func applyLayout(isExpanded: Bool, animated: Bool? = nil) {
        guard let window, let visible = visibleFrame(for: window) else { return }
        let targetHeight = min(
            isExpanded ? OverlayLayout.expandedHeight : OverlayLayout.compactHeight,
            visible.height
        )
        let previousTop = window.frame.maxY
        var frame = window.frame
        frame.size.width = min(max(frame.width, window.minSize.width), visible.width)
        frame.size.height = targetHeight
        frame.origin.y = previousTop - targetHeight
        frame.origin.x = min(max(frame.minX, visible.minX), visible.maxX - frame.width)
        frame.origin.y = min(max(frame.minY, visible.minY), visible.maxY - frame.height)

        let shouldAnimate = animated ?? (window.isVisible && !reduceMotionProvider())
        frameApplier(window, frame, shouldAnimate)
    }

    private func visibleFrame(for window: NSWindow) -> NSRect? {
        visibleFrameProvider(window)
    }

    private func persistFrame() {
        window?.saveFrame(usingName: frameName)
    }
}

private let windowDidOrderOffScreenNotification = Notification.Name(
    "NSWindowDidOrderOffScreenNotification"
)

private final class WeakWindowReference {
    weak var window: NSWindow?

    init(_ window: NSWindow) {
        self.window = window
    }
}
