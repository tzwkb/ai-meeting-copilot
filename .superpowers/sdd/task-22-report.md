# Task 22 — Running meeting application picker

## Delivered

- Added `SelectedApplication` (`pid`, `bundleIdentifier`, `displayName`) to `CopilotFeature`; compact labels use only `displayName`.
- Added injected `RunningApplicationCataloging` and `RunningApplicationLookingUp` protocols plus the AppKit/`NSWorkspace` implementations in `CopilotPlatform`.
- Candidate filtering accepts only live regular applications with valid PID, bundle ID, and name; excludes this app; preserves duplicate names; and sorts by localized case-insensitive name, bundle ID, then PID.
- Added Meeting settings controls for all-system audio, selected application, refresh, and candidate disambiguation with bundle ID/PID.
- The selected PID is revalidated against its bundle ID immediately before capture. A missing PID reports `capture_process_not_found`; a reused PID reports `capture_process_identity_changed`; neither falls back to all-system audio. The session startup path stops and exposes the recoverable error through the existing controller behavior.
- Selected-process `AudioProcessResolutionError` and `CoreAudioHALError` failures from both start and resume are normalized at the shared capture adapter boundary. The adapter rechecks identity after failure, reports `capture_process_not_found` when the identity vanished, and otherwise exposes only static selected-process error codes.
- Settings VoiceOver labels disambiguate duplicate names with bundle ID and PID; compact overlay labels remain display-name only.
- Capture scope selection is configuration-locked while a meeting is active. No PID is persisted; default scope remains all-system audio.

## TDD evidence

RED:

```text
swift test --package-path native/Packages/MeetingCopilotKit --filter 'MeetingSessionControllerTests|RunningApplicationCatalogTests'
error: cannot find 'SelectedApplication' in scope
error: cannot find type 'RunningApplicationLookingUp' in scope
```

GREEN:

```text
swift test --package-path native/Packages/MeetingCopilotKit --filter 'MeetingSessionControllerTests|RunningApplicationCatalogTests'
Executed 10 tests, with 0 failures
```

Focused coverage includes identity label/equality, candidate filtering/sorting with duplicate names and self exclusion, stale PID rejection, bundle mismatch rejection, and the structured scope passed to capture.

Follow-up RED:

```text
error: value of type 'SelectedApplication' has no member 'settingsAccessibilityLabel'
error: cannot find 'SelectedApplicationCaptureAdapter' in scope
```

Follow-up GREEN:

```text
swift test --package-path native/Packages/MeetingCopilotKit --filter 'MeetingSessionControllerTests|RunningApplicationCatalogTests'
Executed 12 tests, with 0 failures
```

The adapter-level race test records the sole downstream scope as `.processes([410])`, rejects an unresolved PID as `capture_process_not_found`, and explicitly proves that no `.allSystem` fallback occurred. A separate HAL test verifies that a still-valid identity receives the content-free `capture_selected_process_failed` code.

## Source provenance

Task 22 ran on the documented shared MVP vertical slice, which already contained many untracked source files from preceding tasks. The task was required to preserve that work and stage only its exact files. The focused Task 22 commits therefore do not add untouched shared dependencies such as the existing audio coordinator, meeting-session controller, and remaining application/UI sources.

As a result, the Task 22 focused commits are not independently buildable when checked out without the shared vertical-slice baseline. All verification below was executed in the shared worktree with that baseline present. The omitted files remain intentionally unstaged for their owning tasks; this report does not redefine the focused commits as standalone.

## Verification

| Command | Result |
| --- | --- |
| `swift test --package-path native/Packages/MeetingCopilotKit` | PASS — 126 tests after follow-up |
| `swift build --package-path native/Packages/MeetingCopilotKit` | PASS |
| `xcodegen generate --spec native/project.yml` | PASS |
| `xcodebuild -project native/MeetingCopilot.xcodeproj -scheme MeetingCopilot -derivedDataPath native/DerivedData build` | PASS after follow-up |
| `xcodebuild -project native/MeetingCopilot.xcodeproj -scheme MeetingCopilot -derivedDataPath native/DerivedData test` | PASS — 4 UI tests after separate accessibility-test repair `0516c95` |
| `git diff --check` | PASS |

The initial Task 22 Xcode run exposed two failed `XCTAssertTrue` checks in the unchanged `suggestion-overlay` and `suggestion-details` accessibility queries. That test did not open Settings or exercise capture scope. A separate owning-task commit, `0516c95`, repaired those queries; the fresh full Xcode run now passes 4/4.
