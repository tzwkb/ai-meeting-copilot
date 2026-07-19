# Overlay Boundary Regression Hardening Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close the remaining lifecycle and overflow test gaps before the overlay's one-shot full regression run.

**Architecture:** Extend the existing controller dependency seams to observe frame application without exposing AppKit to `CopilotUI`. Disconnect the expansion callback when the overlay window closes. Add a launch-only overflowing UI fixture so XCUITest can prove the detail region scrolls while compact controls remain fixed.

**Tech Stack:** Swift 6, AppKit, SwiftUI, XCTest, XCUITest, XcodeGen, macOS 14.2+

## Global Constraints

- Preserve the approved 260/560 pt target heights and active-visible-frame caps.
- Closing the overlay window must detach its expansion callback; later model changes must not apply another frame.
- Every screen lookup occurs at the expansion event, so a screen change uses the new visible frame.
- The entire target frame remains within horizontal and vertical visible bounds when top anchoring cannot fit.
- Hidden overlay expansion never reveals the window and passes `animate == false` to the frame applier.
- Resizing while Settings is frontmost must not change the overlay's `.normal` level or place it above Settings.
- The overflow fixture is activated only by `--ui-state scroll-overflow` and does not affect normal runtime data.
- The expanded scroll test must move overflow content and keep the Collapse control hittable.

---

### Task 1: Lifecycle, Screen-Boundary, and Real Overflow Coverage

**Files:**
- Modify: `native/AppTests/OverlayWindowControllerTests.swift`
- Modify: `native/App/OverlayWindowController.swift`
- Modify: `native/App/DependencyContainer.swift`
- Modify: `native/UITests/MeetingCopilotUITests.swift`

**Interfaces:**
- Consumes: existing `visibleFrameProvider`, `reduceMotionProvider`, and `frameApplier` controller seams.
- Produces: `OverlayWindowController.windowWillClose(_:)`, which clears the model expansion action.
- Produces: launch-only `scroll-overflow` state with deterministic source and transcript marker text.

- [ ] **Step 1: Add controller boundary tests**

Add these behavior tests without calling private layout helpers:

```swift
func testClosedOverlayIgnoresExpansionChanges()
func testExpansionUsesLatestVisibleFrameAfterScreenChange()
func testExpansionClampsEntireFrameWhenTopAnchorCannotFit()
func testHiddenOverlayResizesWithoutAnimationOrReveal()
func testCompactHeightCapsToSmallVisibleFrame()
func testExpansionKeepsSettingsAboveOverlay()
```

Exact assertions:

- Record `frameApplier` call count, close the controller, toggle `model.isExpanded`, and require no additional call.
- Change a captured `visibleFrameProvider` result from screen A to non-overlapping screen B before toggling; require the result to be inside B and use `min(560, B.height)`.
- Start a 540 pt-wide window below and to the right of an injected visible frame; require `minX >= visible.minX`, `maxX <= visible.maxX`, `minY >= visible.minY`, and `maxY <= visible.maxY` after expansion.
- Record the last frame-applier animation flag while the panel remains hidden; require `false` and `window.isVisible == false`.
- Inject a 240 pt-high visible frame at initialization with `isExpanded == false`; require frame height 240.
- Put a Settings `NSWindow` in front, post `didBecomeKey`, expand the model, and require overlay level `.normal` with Settings ordered above it.

- [ ] **Step 2: Run focused controller tests and confirm RED**

```bash
cd native
xcodegen generate
xcodebuild test \
  -project MeetingCopilot.xcodeproj \
  -scheme MeetingCopilotUnitTests \
  -destination 'platform=macOS' \
  -only-testing:MeetingCopilotTests/OverlayWindowControllerTests
```

Expected: `testClosedOverlayIgnoresExpansionChanges` fails because the live controller still receives expansion changes after `close()`; tests that describe already-correct boundary behavior may pass.

- [ ] **Step 3: Detach expansion handling when the overlay closes**

Retain the model without a cycle because its callback captures the controller weakly:

```swift
private let model: SuggestionOverlayModel

init(model: SuggestionOverlayModel, ...) {
    self.model = model
    // existing initialization
}

func windowWillClose(_: Notification) {
    model.configureExpansionStateAction(nil)
}
```

Do not alter the existing global `NSWindow.willCloseNotification` observer used for Settings and child-window ordering.

- [ ] **Step 4: Run focused controller tests and confirm GREEN**

Run the Step 2 command again.

Expected: every `OverlayWindowControllerTests` case passes with zero failures.

- [ ] **Step 5: Add a failing overflow UI contract**

Add `testLongExpandedDetailsScrollWhileCompactControlsRemainHittable()`:

```swift
let app = launch(state: "scroll-overflow", expanded: true)
let scroll = app.scrollViews["suggestion-details-scroll"]
let collapse = app.buttons["Hide suggestion details"]
let bottomMarker = app.staticTexts["Overflow transcript marker 20"]

XCTAssertTrue(scroll.waitForExistence(timeout: 5))
XCTAssertTrue(collapse.waitForExistence(timeout: 2))
XCTAssertTrue(collapse.isHittable)
XCTAssertTrue(bottomMarker.waitForExistence(timeout: 2))
let before = bottomMarker.frame.minY
scroll.swipeUp()
XCTAssertLessThan(bottomMarker.frame.minY, before)
XCTAssertTrue(collapse.isHittable)
```

In `testCompactAndExpandedStatesAreAccessible()`, query `app.buttons.matching(identifier: "suggestion-details-toggle")` and require count 1 and `firstMatch.isHittable` in both states.

- [ ] **Step 6: Run the overflow UI test and confirm RED**

```bash
cd native
xcodebuild test \
  -project MeetingCopilot.xcodeproj \
  -scheme MeetingCopilot \
  -destination 'platform=macOS' \
  -only-testing:MeetingCopilotUITests/MeetingCopilotUITests/testLongExpandedDetailsScrollWhileCompactControlsRemainHittable
```

Expected: failure because `scroll-overflow` has no fixture data and the bottom marker does not exist.

- [ ] **Step 7: Add the launch-only overflow fixture**

In `DependencyContainer.makeOverlayModel`, add `case "scroll-overflow"` that creates:

- a grounded suggestion;
- five `ExternalKnowledgeSnippet` values using `.s1` through `.s5` and multi-line text;
- twenty `TranscriptSnippet` values with deterministic IDs;
- the final line text exactly `Overflow transcript marker 20`.

Keep this branch inside the existing `--ui-state` switch; normal launches continue to use live runtime state.

- [ ] **Step 8: Run focused UI tests and confirm GREEN**

```bash
cd native
xcodebuild test \
  -project MeetingCopilot.xcodeproj \
  -scheme MeetingCopilot \
  -destination 'platform=macOS' \
  -only-testing:MeetingCopilotUITests/MeetingCopilotUITests/testCompactAndExpandedStatesAreAccessible \
  -only-testing:MeetingCopilotUITests/MeetingCopilotUITests/testLongExpandedDetailsScrollWhileCompactControlsRemainHittable
```

Expected: 2 tests pass with zero failures.

- [ ] **Step 9: Commit**

```bash
git add \
  native/App/OverlayWindowController.swift \
  native/AppTests/OverlayWindowControllerTests.swift \
  native/App/DependencyContainer.swift \
  native/UITests/MeetingCopilotUITests.swift
git commit -m "test: harden overlay lifecycle and overflow coverage"
```
