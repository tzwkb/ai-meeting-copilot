# Xcode UI accessibility repair

## Scope

- Failing test: `MeetingCopilotUITests/testCompactAndExpandedStatesAreAccessible`
- Production view: `ExpandedSuggestionDetail`
- Test query: `MeetingCopilotUITests`

## Root cause

The XCTest accessibility snapshot showed:

- `suggestion-overlay` was exposed as a `Group`, not an `Other`.
- `suggestion-details` had no container element. Its identifier was propagated to multiple child `StaticText` and `Button` elements because the root view did not declare an accessibility container.

The original `app.otherElements[...]` queries therefore could not match either state. The compact card already used the intended `.accessibilityElement(children: .contain)` pattern; the expanded detail did not.

## Repair

- Query both semantic containers through `app.groups[...]`.
- Add `.accessibilityElement(children: .contain)` to `ExpandedSuggestionDetail` before assigning `suggestion-details`.

This keeps all child controls accessible while exposing one stable details group. Assertions were not removed or weakened.

## TDD evidence

1. Baseline:
   - Focused test: 1 executed, 2 failures.
   - Snapshot confirmed `suggestion-overlay` was a `Group`; `suggestion-details` was duplicated across child elements.
2. RED after correcting both queries to `Group`:
   - Compact group passed.
   - Details group failed: 1 executed, 1 failure.
3. GREEN after adding the details accessibility container:
   - Focused UI test: 1 executed, 0 failures, 3.626 seconds.

## Regression results

```text
xcodebuild -project native/MeetingCopilot.xcodeproj \
  -scheme MeetingCopilot \
  -derivedDataPath native/DerivedData \
  -only-testing:MeetingCopilotUITests test

Executed 4 tests, with 0 failures (0 unexpected) in 21.110 seconds
** TEST SUCCEEDED **
```

```text
swift test --package-path native/Packages/MeetingCopilotKit

Executed 124 tests, with 0 failures (0 unexpected) in 0.293 seconds
Test Suite 'All tests' passed
```

Xcode emitted existing environment/toolchain warnings about multiple matching Mac destinations and unavailable LLDB debugger metadata. They did not affect build or test results.
