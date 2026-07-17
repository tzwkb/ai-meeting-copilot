import CopilotAudio
import CopilotFeature
import Foundation

@MainActor
public struct SelectedApplicationCaptureAdapter {
    private let applicationLookup: any RunningApplicationLookingUp
    private let currentPID: Int32

    public init(
        applicationLookup: any RunningApplicationLookingUp,
        currentPID: Int32 = ProcessInfo.processInfo.processIdentifier
    ) {
        self.applicationLookup = applicationLookup
        self.currentPID = currentPID
    }

    public func perform(
        scope: CopilotFeature.CaptureScope,
        operation: (CopilotAudio.CaptureScope) async throws -> Void
    ) async throws {
        let audioScope = try map(scope)
        do {
            try await operation(audioScope)
        } catch {
            guard case let .selectedApplication(application) = scope,
                  error is AudioProcessResolutionError || error is CoreAudioHALError else {
                throw error
            }
            throw normalizedCaptureError(for: application)
        }
    }

    private func map(
        _ scope: CopilotFeature.CaptureScope
    ) throws -> CopilotAudio.CaptureScope {
        switch scope {
        case .allSystemAudio:
            return .allSystem(excluding: [currentPID])
        case let .selectedApplication(application):
            do {
                try SelectedApplicationValidator(
                    lookup: applicationLookup
                ).validate(application)
            } catch SelectedApplicationValidationError.processNotFound {
                throw MeetingSessionError.capture("capture_process_not_found")
            } catch SelectedApplicationValidationError.bundleIdentifierMismatch {
                throw MeetingSessionError.capture("capture_process_identity_changed")
            }
            return .processes([application.pid])
        }
    }

    private func normalizedCaptureError(
        for application: SelectedApplication
    ) -> MeetingSessionError {
        guard let bundleIdentifier = applicationLookup.bundleIdentifier(
            forPID: application.pid
        ) else {
            return .capture("capture_process_not_found")
        }
        guard bundleIdentifier == application.bundleIdentifier else {
            return .capture("capture_process_identity_changed")
        }
        return .capture("capture_selected_process_failed")
    }
}
