// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "MeetingCopilotKit",
    platforms: [.macOS("14.2")],
    products: [.library(name: "CopilotCore", targets: ["CopilotCore"])],
    targets: [
        .target(name: "CopilotCore"),
        .testTarget(name: "CopilotCoreTests", dependencies: ["CopilotCore"]),
    ]
)
