// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "MeetingCopilotKit",
    platforms: [.macOS("14.2")],
    products: [
        .library(name: "CopilotCore", targets: ["CopilotCore"]),
        .library(name: "CopilotIPC", targets: ["CopilotIPC"]),
        .library(name: "CopilotAudio", targets: ["CopilotAudio"]),
        .library(name: "CopilotSupervisor", targets: ["CopilotSupervisor"]),
        .library(name: "CopilotPlatform", targets: ["CopilotPlatform"]),
        .library(name: "CopilotFeature", targets: ["CopilotFeature"]),
        .library(name: "CopilotUI", targets: ["CopilotUI"]),
        .library(name: "CopilotIntegrationDriver", targets: ["CopilotIntegrationDriver"]),
        .executable(name: "NativeIntegrationDriver", targets: ["NativeIntegrationDriver"]),
    ],
    targets: [
        .target(name: "CopilotCore"),
        .target(name: "CopilotIPC", dependencies: ["CopilotCore", "CopilotAudio"]),
        .target(
            name: "CopilotRealtimeRing",
            publicHeadersPath: "include",
            linkerSettings: [.linkedFramework("CoreAudio")]
        ),
        .target(
            name: "CopilotAudio",
            dependencies: ["CopilotCore", "CopilotRealtimeRing"],
            linkerSettings: [
                .linkedFramework("AppKit"),
                .linkedFramework("AVFAudio"),
                .linkedFramework("CoreAudio"),
            ]
        ),
        .target(
            name: "CopilotSupervisor",
            linkerSettings: [.linkedFramework("Security")]
        ),
        .target(
            name: "CopilotPlatform",
            dependencies: ["CopilotAudio", "CopilotCore", "CopilotFeature"],
            linkerSettings: [
                .linkedFramework("Carbon"),
                .linkedFramework("Security"),
            ]
        ),
        .target(name: "CopilotFeature", dependencies: ["CopilotCore"]),
        .target(name: "CopilotUI", dependencies: ["CopilotFeature"]),
        .target(
            name: "CopilotIntegrationDriver",
            dependencies: [
                "CopilotAudio", "CopilotCore", "CopilotFeature", "CopilotIPC",
                "CopilotPlatform", "CopilotSupervisor",
            ]
        ),
        .executableTarget(
            name: "NativeIntegrationDriver",
            dependencies: ["CopilotIntegrationDriver"]
        ),
        .testTarget(name: "CopilotCoreTests", dependencies: ["CopilotCore"]),
        .testTarget(
            name: "CopilotIPCTests",
            dependencies: ["CopilotAudio", "CopilotCore", "CopilotIPC"],
            resources: [.process("Resources")]
        ),
        .testTarget(
            name: "CopilotRealtimeRingTests",
            dependencies: ["CopilotRealtimeRing"],
            linkerSettings: [.linkedFramework("CoreAudio")]
        ),
        .testTarget(
            name: "CopilotAudioTests",
            dependencies: ["CopilotAudio", "CopilotCore", "CopilotRealtimeRing"]
        ),
        .testTarget(
            name: "CopilotSupervisorTests",
            dependencies: ["CopilotSupervisor"]
        ),
        .testTarget(
            name: "CopilotPlatformTests",
            dependencies: ["CopilotAudio", "CopilotCore", "CopilotFeature", "CopilotPlatform"]
        ),
        .testTarget(
            name: "CopilotFeatureTests",
            dependencies: ["CopilotCore", "CopilotFeature"]
        ),
        .testTarget(
            name: "CopilotUITests",
            dependencies: ["CopilotFeature", "CopilotUI"]
        ),
        .testTarget(
            name: "CopilotIntegrationDriverTests",
            dependencies: ["CopilotIntegrationDriver"]
        ),
    ],
    cLanguageStandard: .c11
)
