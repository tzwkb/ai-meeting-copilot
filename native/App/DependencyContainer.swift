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
                suggestion: "本季度先冻结跨产品共享术语，为每个语言和地区指定唯一负责人，再完成高风险语言的界面截图、语音时长、法务要求、客服流程与回滚路径验证。之后按地区分三批发布，每一批都必须满足明确的进入条件、退出条件和数据观察窗口；我会每日汇总阻塞项、未解决依赖、升级联系人及影响范围，并在最终 go-or-no-go 会议前确认所有负责人已签字、回滚演练已通过、客户沟通模板已审核。若关键依赖没有按时关闭，该地区会自动退出本轮发布，而不会拖累其他已准备完成的地区；中文长答案结束标记。",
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
                suggestion: "We will first freeze the terminology shared across products, assign one accountable owner to every locale and region, and validate screenshots, voice-over timing, legal requirements, support workflows, and rollback readiness for the highest-risk languages. The release will then proceed in three regional waves, each with explicit entry criteria, exit criteria, and an observation window. I will publish a daily record of blockers, unresolved dependencies, escalation contacts, and customer impact before the final go-or-no-go review. Any region that misses a critical gate will leave the current wave without delaying regions that are ready; English long answer end marker.",
                evidenceStatus: .grounded,
                externalSources: [ExternalKnowledgeSnippet(
                    id: .s1,
                    relativePath: "release/quarterly-plan.md",
                    heading: "Rollout",
                    text: "Regional rollout follows terminology freeze."
                )]
            )
        case "scroll-overflow":
            let sourceIDs: [KnowledgeSourceID] = [.s1, .s2, .s3, .s4, .s5]
            let externalSources = sourceIDs.enumerated().map { index, id in
                ExternalKnowledgeSnippet(
                    id: id,
                    relativePath: "fixtures/overflow/source-\(index + 1).md",
                    heading: "Overflow source \(index + 1)",
                    text: "This deterministic source has enough detail to wrap across multiple lines.\nIt keeps the expanded details view taller than the overlay.\nIt is available only through the UI launch fixture."
                )
            }
            let transcript = (1...20).map { index in
                TranscriptSnippet(
                    id: "overflow-transcript-\(index)",
                    timestampLabel: String(format: "00:%02d", index),
                    channel: index.isMultiple(of: 2) ? .me : .remote,
                    text: index == 20
                        ? "Overflow transcript marker 20"
                        : "Overflow transcript line \(index) provides deterministic detail for scrolling coverage."
                )
            }
            state = SuggestionState(
                lastRemoteFinal: "Review the detailed rollout evidence and the meeting transcript.",
                suggestion: "The expanded detail panel contains a deterministic long-content fixture for scrolling coverage.",
                evidenceStatus: .grounded,
                externalSources: externalSources,
                transcript: transcript
            )
        case "compact-overflow":
            state = SuggestionState(
                lastRemoteFinal: "The customer is asking for a complete localization rollout summary that covers ownership, dependencies, validation gates, regional sequencing, rollback readiness, unresolved risks, and the exact communication plan for every stakeholder before the next checkpoint.",
                completeSentences: [
                    "First, freeze the shared terminology and assign an accountable owner to every locale, then validate the highest-risk languages against product screenshots, voice-over timing, legal requirements, and customer-support workflows before approving any regional release wave.",
                    "Second, publish a staged rollout calendar with explicit entry and exit criteria, tested rollback instructions, daily risk reviews, named escalation contacts, and a final go-or-no-go checkpoint that records every unresolved dependency for leadership.",
                    "Third, send a concise owner-by-owner action list so every stakeholder can respond without opening the expanded evidence panel.",
                ],
                evidenceStatus: .grounded,
                externalSources: [ExternalKnowledgeSnippet(
                    id: .s1,
                    relativePath: "fixtures/compact-overflow/source.md",
                    heading: "Compact overflow fixture",
                    text: "Launch-only deterministic evidence."
                )]
            )
        case "conversation-history":
            var transcript: [TranscriptSnippet] = []
            var history: [QuestionAnswerTurn] = []
            for index in 1...12 {
                let remoteOrder = index * 3 - 2
                let answerOrder = index * 3 - 1
                let meOrder = index * 3
                let question = "Question \(index): What changed since the last checkpoint?"
                transcript.append(TranscriptSnippet(
                    id: "fixture-remote-\(index)",
                    timestampLabel: String(format: "10:00:%02d", remoteOrder),
                    timelineSortKey: UInt64(remoteOrder),
                    channel: .remote,
                    text: question
                ))
                history.append(QuestionAnswerTurn(
                    id: "fixture-turn-\(index)",
                    question: question,
                    answer: "Answer \(index): Confirm the owner, risk, dependency, and next checkpoint.",
                    answerTimestampLabel: String(format: "10:00:%02d", answerOrder),
                    answerTimelineSortKey: UInt64(answerOrder)
                ))
                transcript.append(TranscriptSnippet(
                    id: "fixture-me-\(index)",
                    timestampLabel: String(format: "10:00:%02d", meOrder),
                    timelineSortKey: UInt64(meOrder),
                    channel: .me,
                    text: "I will confirm the owner and follow up."
                ))
            }
            state = SuggestionState(
                transcript: transcript,
                conversationHistory: history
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
        case nil, "starting": captureStatus = .idle
        case "permission": captureStatus = .permissionRequired
        case "recovery": captureStatus = .recovering
        default: captureStatus = .listening
        }
        let controlStatus: MeetingControlStatus
        switch selectedState {
        case "active-empty", "compact-overflow", "conversation-history", "no-evidence":
            controlStatus = .active
        case "starting": controlStatus = .starting
        default: controlStatus = .idle
        }
        return SuggestionOverlayModel(
            state: state,
            isExpanded: arguments.contains("--ui-expanded"),
            opacity: opacity,
            captureStatus: captureStatus,
            controlStatus: controlStatus
        )
    }

    private static func value(after flag: String, in arguments: [String]) -> String? {
        guard let index = arguments.firstIndex(of: flag), arguments.indices.contains(index + 1) else {
            return nil
        }
        return arguments[index + 1]
    }
}
