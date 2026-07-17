import AppKit
import CopilotUI
import SwiftUI

@MainActor
final class MeetingCopilotAppDelegate: NSObject, NSApplicationDelegate {
    let dependencies = DependencyContainer()
    private var overlayWindowController: OverlayWindowController?
    private var terminationInProgress = false

    func applicationDidFinishLaunching(_: Notification) {
        let controller = OverlayWindowController(model: dependencies.overlayModel)
        overlayWindowController = controller
        controller.showWindow(nil)
        controller.window?.orderFrontRegardless()
        dependencies.startHotkeys { [weak controller] in
            controller?.toggleVisibility()
        }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_: NSApplication) -> Bool {
        false
    }

    func applicationShouldTerminate(_: NSApplication) -> NSApplication.TerminateReply {
        guard !terminationInProgress else { return .terminateLater }
        terminationInProgress = true
        dependencies.hotkeyManager.stop()
        Task { @MainActor in
            await dependencies.runtimeController.shutdown()
            NSApplication.shared.reply(toApplicationShouldTerminate: true)
        }
        return .terminateLater
    }
}

@main
struct MeetingCopilotApp: App {
    @NSApplicationDelegateAdaptor(MeetingCopilotAppDelegate.self) private var appDelegate

    var body: some Scene {
        Settings {
            AppSettingsView(
                runtime: appDelegate.dependencies.runtimeController,
                overlayModel: appDelegate.dependencies.overlayModel,
                modelInstallController: appDelegate.dependencies.modelInstallController,
                modelInstallErrorCode: appDelegate.dependencies.modelInstallErrorCode
            )
        }
    }
}
