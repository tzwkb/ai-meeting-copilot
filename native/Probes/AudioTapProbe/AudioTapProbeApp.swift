import SwiftUI

@main
struct AudioTapProbeApp: App {
    @StateObject private var model = ProbeViewModel()

    var body: some Scene {
        WindowGroup("Core Audio Tap Probe") {
            ProbeView(model: model)
        }
    }
}
