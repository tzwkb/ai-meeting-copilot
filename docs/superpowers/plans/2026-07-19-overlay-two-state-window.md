# Overlay Two-State Window Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the macOS meeting overlay visibly switch between a 260 pt compact window and a 560 pt expanded window while keeping long details scrollable.

**Architecture:** `SuggestionOverlayModel` emits expansion-state changes without importing AppKit. `OverlayWindowController` owns frame calculation, screen clamping, top anchoring, and animation; `SuggestionOverlayView` owns the expanded scroll container. Tests observe public behavior through the model and XCUI accessibility tree.

**Tech Stack:** Swift 6, SwiftUI Observation, AppKit `NSPanel`, XCTest, XCUITest, XcodeGen, macOS 14.2+

## Global Constraints

- Compact target height is 260 pt, capped by the active screen's visible height.
- Expanded target height is exactly 560 pt, capped by the active screen's visible height.
- Width remains unchanged during expansion changes.
- Preserve the window's top edge when the target frame fits; otherwise clamp the entire frame to the visible screen.
- Hidden overlays resize without becoming visible and without animation.
- Expanded detail content scrolls vertically; compact controls remain outside the scroll area.
- Respect macOS Reduce Motion for visible-window frame changes.
- Do not change opacity, z-order, capture behavior, or meeting runtime logic.

---

### Task 1: Expansion State Drives the AppKit Window Frame

**Files:**
- Modify: `native/AppTests/OverlayWindowControllerTests.swift`
- Modify: `native/Packages/MeetingCopilotKit/Sources/CopilotUI/SuggestionOverlayModel.swift`
- Modify: `native/App/OverlayWindowController.swift`

**Interfaces:**
- Consumes: existing `SuggestionOverlayModel.isExpanded` and `toggleExpanded()`.
- Produces: `SuggestionOverlayModel.configureExpansionStateAction(_:)` with an optional `@MainActor @Sendable (Bool) -> Void` callback.
- Produces: controller-owned 260/560 pt frame transitions; no AppKit type crosses into `CopilotUI`.

- [ ] **Step 1: Write failing controller behavior tests**

Add tests that use only existing public state changes:

```swift
func testExpansionChangesHeightWhilePreservingTopAndWidth() throws {
    let model = SuggestionOverlayModel()
    let controller = OverlayWindowController(model: model)
    defer { controller.close() }

    let window = try XCTUnwrap(controller.window)
    let visible = try XCTUnwrap(NSScreen.main?.visibleFrame)
    let start = NSRect(
        x: visible.midX - 270,
        y: visible.maxY - 260,
        width: 540,
        height: 260
    )
    window.setFrame(start, display: false)

    model.toggleExpanded()

    XCTAssertEqual(window.frame.height, min(560, visible.height), accuracy: 1)
    XCTAssertEqual(window.frame.width, start.width, accuracy: 1)
    XCTAssertEqual(window.frame.maxY, start.maxY, accuracy: 1)

    model.toggleExpanded()

    XCTAssertEqual(window.frame.height, 260, accuracy: 1)
    XCTAssertEqual(window.frame.maxY, start.maxY, accuracy: 1)
}

func testHiddenOverlayResizesWithoutBecomingVisible() throws {
    let model = SuggestionOverlayModel()
    let controller = OverlayWindowController(model: model)
    defer { controller.close() }

    let window = try XCTUnwrap(controller.window)
    XCTAssertFalse(window.isVisible)

    model.isExpanded = true

    XCTAssertFalse(window.isVisible)
    XCTAssertGreaterThan(window.frame.height, 260)
}

func testRepeatedExpansionValueDoesNotReapplyLayout() throws {
    let model = SuggestionOverlayModel()
    let controller = OverlayWindowController(model: model)
    defer { controller.close() }

    let window = try XCTUnwrap(controller.window)
    var manualFrame = window.frame
    manualFrame.size.height = 300
    window.setFrame(manualFrame, display: false)

    model.isExpanded = false

    XCTAssertEqual(window.frame.height, 300, accuracy: 1)
}
```

- [ ] **Step 2: Run the focused tests and confirm RED**

Run:

```bash
cd native
xcodegen generate
xcodebuild test \
  -project MeetingCopilot.xcodeproj \
  -scheme MeetingCopilotUnitTests \
  -destination 'platform=macOS' \
  -only-testing:MeetingCopilotTests/OverlayWindowControllerTests
```

Expected: the new expansion-height tests fail because changing `isExpanded` does not currently resize the `NSPanel`.

- [ ] **Step 3: Add the model callback**

Update the property and add an observation-ignored action:

```swift
public var isExpanded: Bool {
    didSet {
        guard isExpanded != oldValue else { return }
        expansionStateAction?(isExpanded)
    }
}

@ObservationIgnored
private var expansionStateAction: (@MainActor @Sendable (Bool) -> Void)?

public func configureExpansionStateAction(
    _ action: (@MainActor @Sendable (Bool) -> Void)?
) {
    expansionStateAction = action
}
```

- [ ] **Step 4: Add controller-owned layout calculation**

After `super.init(window:)`, connect the callback using a weak controller capture, restore the saved frame, and apply the initial state without animation:

```swift
model.configureExpansionStateAction { [weak self] isExpanded in
    self?.applyLayout(isExpanded: isExpanded)
}
restoreAndClampFrame()
applyLayout(isExpanded: model.isExpanded, animated: false)
```

Use fixed constants and a private helper:

```swift
private enum OverlayLayout {
    static let compactHeight: CGFloat = 260
    static let expandedHeight: CGFloat = 560
}

private func applyLayout(isExpanded: Bool, animated: Bool? = nil) {
    guard let window, let visible = visibleFrame(for: window) else { return }
    let targetHeight = min(
        isExpanded ? OverlayLayout.expandedHeight : OverlayLayout.compactHeight,
        visible.height
    )
    let previousTop = window.frame.maxY
    var frame = window.frame
    frame.size.height = targetHeight
    frame.origin.y = previousTop - targetHeight
    frame.origin.x = min(max(frame.minX, visible.minX), visible.maxX - frame.width)
    frame.origin.y = min(max(frame.minY, visible.minY), visible.maxY - frame.height)

    let shouldAnimate = animated
        ?? (window.isVisible && !NSWorkspace.shared.accessibilityDisplayShouldReduceMotion)
    window.setFrame(frame, display: true, animate: shouldAnimate)
}

private func visibleFrame(for window: NSWindow) -> NSRect? {
    let screen = window.screen
        ?? NSScreen.screens.first { $0.visibleFrame.intersects(window.frame) }
        ?? NSScreen.main
        ?? NSScreen.screens.first
    return screen?.visibleFrame
}
```

Reuse `visibleFrame(for:)` inside `restoreAndClampFrame()` so initialization and transitions select screens consistently.

- [ ] **Step 5: Run focused tests and confirm GREEN**

Run the Step 2 command again.

Expected: every `OverlayWindowControllerTests` test passes, including existing Settings/window-level lifecycle tests.

- [ ] **Step 6: Commit the state-to-window behavior**

```bash
git add \
  native/App/OverlayWindowController.swift \
  native/AppTests/OverlayWindowControllerTests.swift \
  native/Packages/MeetingCopilotKit/Sources/CopilotUI/SuggestionOverlayModel.swift \
  native/project.yml
git commit -m "fix: resize overlay for compact and expanded states"
```

### Task 2: Make Expanded Detail Scrollable and Accessible

**Files:**
- Modify: `native/UITests/MeetingCopilotUITests.swift`
- Modify: `native/Packages/MeetingCopilotKit/Sources/CopilotUI/SuggestionOverlayView.swift`
- Preserve existing behavior in: `native/Packages/MeetingCopilotKit/Sources/CopilotUI/CompactSuggestionCard.swift`
- Preserve existing behavior in: `native/Packages/MeetingCopilotKit/Sources/CopilotUI/ExpandedSuggestionDetail.swift`

**Interfaces:**
- Consumes: `SuggestionOverlayModel.isExpanded`.
- Produces: an expanded-only XCUI scroll view with identifier `suggestion-details-scroll`.
- Preserves: one toggle button that alternates between `Show suggestion details` and `Hide suggestion details`.

- [ ] **Step 1: Extend the UI test with the scroll-container contract**

Inside `testCompactAndExpandedStatesAreAccessible()` add:

```swift
let detailsScroll = app.scrollViews["suggestion-details-scroll"]
XCTAssertFalse(detailsScroll.exists)

showDetails.click()

XCTAssertTrue(detailsScroll.waitForExistence(timeout: 2))

hideDetails.click()

XCTAssertTrue(detailsScroll.waitForNonExistence(timeout: 2))
```

Keep the existing mutual-exclusion assertions for the Details and Collapse labels.

- [ ] **Step 2: Run the focused UI test and confirm RED**

Run:

```bash
cd native
xcodebuild test \
  -project MeetingCopilot.xcodeproj \
  -scheme MeetingCopilot \
  -destination 'platform=macOS' \
  -only-testing:MeetingCopilotUITests/MeetingCopilotUITests/testCompactAndExpandedStatesAreAccessible
```

Expected: the test fails because no scroll view has identifier `suggestion-details-scroll`.

- [ ] **Step 3: Wrap only expanded details in a vertical scroll view**

Replace the direct expanded detail with:

```swift
if model.isExpanded {
    ScrollView(.vertical) {
        ExpandedSuggestionDetail(model: model)
    }
    .accessibilityIdentifier("suggestion-details-scroll")
    .transition(.opacity.combined(with: .move(edge: .top)))
}
```

Leave `CompactSuggestionCard` outside the `ScrollView` so the suggestion and controls remain visible while details scroll.

- [ ] **Step 4: Run the focused UI test and confirm GREEN**

Run the Step 2 command again.

Expected: the test passes; the scroll container appears only while expanded, and only the correct disclosure label exists in each state.

- [ ] **Step 5: Commit the scroll behavior**

```bash
git add \
  native/Packages/MeetingCopilotKit/Sources/CopilotUI/CompactSuggestionCard.swift \
  native/Packages/MeetingCopilotKit/Sources/CopilotUI/ExpandedSuggestionDetail.swift \
  native/Packages/MeetingCopilotKit/Sources/CopilotUI/SuggestionOverlayView.swift \
  native/UITests/MeetingCopilotUITests.swift
git commit -m "fix: make expanded meeting details scrollable"
```

### Task 3: Full Regression, Visual Check, and Single-App Delivery

**Files:**
- Build from: `native/MeetingCopilot.xcodeproj`
- Replace: `/Users/spellbook/Documents/Codex/2026-07-17/wo/outputs/AI-Meeting-Copilot-MVP-交付/MeetingCopilot-Debug.app`
- Preserve: `/Users/spellbook/Documents/Codex/2026-07-17/wo/outputs/AI-Meeting-Copilot-MVP-交付/启动会议助手.command`

**Interfaces:**
- Consumes: Tasks 1 and 2.
- Produces: one runnable Debug app in the delivery directory.

- [ ] **Step 1: Run Swift Package tests**

```bash
cd native/Packages/MeetingCopilotKit
swift test
```

Expected: all package tests pass.

- [ ] **Step 2: Run App unit and full UI tests**

```bash
cd native
xcodebuild test \
  -project MeetingCopilot.xcodeproj \
  -scheme MeetingCopilotUnitTests \
  -destination 'platform=macOS'
xcodebuild test \
  -project MeetingCopilot.xcodeproj \
  -scheme MeetingCopilot \
  -destination 'platform=macOS'
```

Expected: all App unit and UI tests pass. Record an automation-runner failure as a gap if no UI test case actually executes.

- [ ] **Step 3: Build Debug and Release**

```bash
cd native
xcodebuild build \
  -project MeetingCopilot.xcodeproj \
  -scheme MeetingCopilot \
  -configuration Debug \
  -destination 'platform=macOS'
xcodebuild build \
  -project MeetingCopilot.xcodeproj \
  -scheme MeetingCopilot \
  -configuration Release \
  -destination 'platform=macOS'
```

Expected: both builds exit 0.

- [ ] **Step 4: Perform a real UI visual check**

Launch the Debug app and verify:

- collapsed frame is visibly compact;
- Details expands the same window downward to the larger frame;
- Collapse returns it to the compact frame;
- Settings stays in front of the overlay;
- long details scroll without moving the compact controls.

- [ ] **Step 5: Replace the delivery app recoverably**

Move the previous delivery app to a dated folder in `~/.Trash`, copy the newly built Debug app to the existing delivery path, and keep the launcher path unchanged. Do not recursively delete either app bundle.

- [ ] **Step 6: Run final integrity checks**

```bash
git diff --check
find /Users/spellbook/Documents/Codex/2026-07-17/wo/outputs/AI-Meeting-Copilot-MVP-交付 \
  -maxdepth 1 -name '*.app' -print
```

Expected: `git diff --check` exits 0 and the delivery directory contains exactly `MeetingCopilot-Debug.app`.
