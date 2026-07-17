// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "MeetingCopilotKit",
    platforms: [.macOS("14.2")],
    products: [
        .library(name: "CopilotCore", targets: ["CopilotCore"]),
        .library(name: "CopilotIPC", targets: ["CopilotIPC"]),
    ],
    targets: [
        .target(name: "CopilotCore"),
        .target(name: "CopilotIPC", dependencies: ["CopilotCore"]),
        .testTarget(name: "CopilotCoreTests", dependencies: ["CopilotCore"]),
        .testTarget(
            name: "CopilotIPCTests",
            dependencies: ["CopilotCore", "CopilotIPC"],
            resources: [.process("Resources")]
        ),
    ]
)
