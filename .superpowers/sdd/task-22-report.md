# Task 22 — Running meeting application picker

## Delivered

- Added `SelectedApplication` (`pid`, `bundleIdentifier`, `displayName`) to `CopilotFeature`; compact labels use only `displayName`.
- Added injected `RunningApplicationCataloging` and `RunningApplicationLookingUp` protocols plus the AppKit/`NSWorkspace` implementations in `CopilotPlatform`.
- Candidate filtering accepts only live regular applications with valid PID, bundle ID, and name; excludes this app; preserves duplicate names; and sorts by localized case-insensitive name, bundle ID, then PID.
- Added Meeting settings controls for all-system audio, selected application, refresh, and candidate disambiguation with bundle ID/PID.
- The selected PID is revalidated against its bundle ID immediately before capture. A missing PID reports `capture_process_not_found`; a reused PID reports `capture_process_identity_changed`; neither falls back to all-system audio. The session startup path stops and exposes the recoverable error through the existing controller behavior.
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

## Verification

| Command | Result |
| --- | --- |
| `swift test --package-path native/Packages/MeetingCopilotKit` | PASS — 124 tests |
| `swift build --package-path native/Packages/MeetingCopilotKit` | PASS |
| `xcodegen generate --spec native/project.yml` | PASS |
| `xcodebuild -project native/MeetingCopilot.xcodeproj -scheme MeetingCopilot -derivedDataPath native/DerivedData test` | App compiled; test run had 3 passed / 1 failed: `MeetingCopilotUITests/testCompactAndExpandedStatesAreAccessible()` |
| `git diff --check` | PASS |

The focused rerun of the failed UI test reports two failed `XCTAssertTrue` checks: the unchanged `suggestion-overlay` and `suggestion-details` accessibility queries. It does not open Settings or exercise capture scope, and Task 22 does not change the overlay/detail UI or their IDs. The failure is recorded as a pre-existing UI-query/accessibility-hierarchy verification gap; it is not masked by the passing Swift package suite.
