import CopilotCore
import CopilotFeature
import CopilotPlatform
import CopilotUI
import Foundation

@MainActor
final class DependencyContainer {
    let overlayModel: SuggestionOverlayModel
    let runtimeController: MeetingRuntimeController
    let hotkeyManager: HotkeyManager
    let modelInstallController: ModelInstallController?
    let modelInstallErrorCode: String?

    init(
        arguments: [String] = ProcessInfo.processInfo.arguments,
        defaults: UserDefaults = .standard
    ) {
        let overlayModel = Self.makeOverlayModel(arguments: arguments, defaults: defaults)
        self.overlayModel = overlayModel
        runtimeController = MeetingRuntimeController(overlayModel: overlayModel, defaults: defaults)
        hotkeyManager = HotkeyManager(
            registrar: CarbonHotkeyRegistrar(),
            preferences: UserDefaultsHotkeyPreferences(defaults: defaults)
        )
        do {
            modelInstallController = try ModelInstallController()
            modelInstallErrorCode = nil
        } catch {
            modelInstallController = nil
            modelInstallErrorCode = "model_install_resources_unavailable"
        }
    }

    func startHotkeys(toggleOverlay: @escaping @MainActor @Sendable () -> Void) {
        hotkeyManager.start(handlers: [
            .forceGenerate: { [weak runtimeController] in runtimeController?.forceGenerate() },
            .cycleLanguage: { [weak runtimeController] in runtimeController?.cycleLanguage() },
            .toggleOverlay: toggleOverlay,
            .pauseResume: { [weak runtimeController] in runtimeController?.pauseOrResume() },
        ])
        overlayModel.shortcutConflicts = Dictionary(uniqueKeysWithValues: hotkeyManager.conflicts.map {
            ($0.key.rawValue, $0.value)
        })
    }

    private static func makeOverlayModel(
        arguments: [String],
        defaults: UserDefaults
    ) -> SuggestionOverlayModel {
        var state = SuggestionState()
        let selectedState = value(after: "--ui-state", in: arguments)
        switch selectedState {
        case "long-zh":
            state = SuggestionState(
                lastRemoteFinal: "请说明本季度多语言发布计划、风险和负责人。",
                suggestion: "本季度将先完成术语冻结与高风险语言验证，再按地区分批发布；我会负责阻塞项跟踪，并在每次发布前同步可回滚状态。",
                evidenceStatus: .grounded,
                externalSources: [ExternalKnowledgeSnippet(
                    id: .s1,
                    relativePath: "release/quarterly-plan.md",
                    heading: "发布节奏",
                    text: "术语冻结后按地区分批发布。"
                )]
            )
        case "long-en":
            state = SuggestionState(
                lastRemoteFinal: "Can you summarize the rollout plan, ownership, and the major localization risks?",
                suggestion: "We will freeze terminology first, validate the highest-risk locales, then roll out by region with explicit owners and a tested rollback path.",
                evidenceStatus: .grounded,
                externalSources: [ExternalKnowledgeSnippet(
                    id: .s1,
                    relativePath: "release/quarterly-plan.md",
                    heading: "Rollout",
                    text: "Regional rollout follows terminology freeze."
                )]
            )
        case "degraded":
            state = SuggestionState(
                lastRemoteFinal: "What should we do next?",
                suggestion: "Confirm the owner and the next checkpoint.",
                degraded: true,
                normalizedErrorCode: "llm_timeout"
            )
        case "recovery":
            state = SuggestionState(
                suggestion: "The local service is recovering; the last complete draft remains visible.",
                processingNewUtterance: true,
                normalizedErrorCode: "service_recovering"
            )
        case "permission":
            state = SuggestionState(normalizedErrorCode: "audio_capture_permission_required")
        default:
            state = SuggestionState(
                lastRemoteFinal: selectedState == "no-evidence" ? "What is the current status?" : nil,
                suggestion: selectedState == "no-evidence" ? "I need to verify the latest status." : nil
            )
        }
        let opacity = defaults.object(forKey: "overlay.opacity") as? Double ?? 0.96
        let captureStatus: CaptureDisplayStatus
        switch selectedState {
        case nil: captureStatus = .idle
        case "permission": captureStatus = .permissionRequired
        case "recovery": captureStatus = .recovering
        default: captureStatus = .listening
        }
        return SuggestionOverlayModel(
            state: state,
            isExpanded: arguments.contains("--ui-expanded"),
            opacity: opacity,
            captureStatus: captureStatus
        )
    }

    private static func value(after flag: String, in arguments: [String]) -> String? {
        guard let index = arguments.firstIndex(of: flag), arguments.indices.contains(index + 1) else {
            return nil
        }
        return arguments[index + 1]
    }
}
