import AppKit
import CopilotUI
import SwiftUI

@MainActor
final class OverlayWindowController: NSWindowController, NSWindowDelegate {
    private let frameName = "meeting-copilot.overlay.frame.v1"

    init(model: SuggestionOverlayModel) {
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
        panel.delegate = self
        restoreAndClampFrame()
    }

    required init?(coder: NSCoder) {
        fatalError("init(coder:) is not supported")
    }

    func toggleVisibility() {
        guard let window else { return }
        if window.isVisible {
            window.orderOut(nil)
        } else {
            showWindow(nil)
            window.orderFrontRegardless()
        }
    }

    func windowDidMove(_: Notification) { persistFrame() }
    func windowDidResize(_: Notification) { persistFrame() }

    private func restoreAndClampFrame() {
        guard let window else { return }
        if !window.setFrameUsingName(frameName) {
            window.center()
        }
        let targetScreen = NSScreen.screens.first { $0.visibleFrame.intersects(window.frame) }
            ?? NSScreen.main
            ?? NSScreen.screens.first
        guard let visible = targetScreen?.visibleFrame else { return }
        var frame = window.frame
        frame.size.width = min(max(frame.width, window.minSize.width), visible.width)
        frame.size.height = min(max(frame.height, window.minSize.height), visible.height)
        frame.origin.x = min(max(frame.minX, visible.minX), visible.maxX - frame.width)
        frame.origin.y = min(max(frame.minY, visible.minY), visible.maxY - frame.height)
        window.setFrame(frame, display: false)
    }

    private func persistFrame() {
        window?.saveFrame(usingName: frameName)
    }
}
