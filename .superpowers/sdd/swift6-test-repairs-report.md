# Swift 6 test repairs

Date: 2026-07-18

Toolchain: Xcode 26.6, Apple Swift 6.3.3

## Scope

Repair the Swift 6 XCTest compilation failures in:

- `ModelInstallControllerTests`
- `HotkeyManagerTests`
- `AudioReplayBufferTests`

Then diagnose and repair every runtime failure exposed by the first complete package test run:

- `AudioFrameConverterTests`
- `AudioCaptureCoordinatorTests`
- `RealtimeIngressTests`
- `RealtimeRingTests`

No test expectation was weakened to match the implementation.

## Initial evidence

Command:

```sh
swift test --package-path native/Packages/MeetingCopilotKit
```

The first compilation failed for three independent reasons:

1. Three model installer tests awaited `install()` without being asynchronous, and a fixture helper outside the test class called a `@MainActor` initializer without actor isolation.
2. Generic `Dictionary` construction inferred ordinary closures where `HotkeyHandler` requires `@MainActor @Sendable`.
3. Two JSON fixtures used multiline-string delimiters on a single line, which Swift rejects.

After those compilation repairs, the first complete run executed 119 tests and reported 10 failures:

- `AudioCaptureCoordinatorTests`: 5 assertions across 3 tests.
- `AudioFrameConverterTests`: 2 unexpected `invalidInputPlanes` errors.
- `RealtimeIngressTests`: 2 source-audit assertions.
- `RealtimeRingTests`: 1 source-audit assertion.

## Root causes and repairs

### Swift 6 XCTest declarations

- Marked the three tests that call `await` as `async throws`.
- Marked the fixture's controller factory `@MainActor`.
- Gave hotkey dictionaries an explicit `[HotkeyAction: HotkeyHandler]` value type so actor and sendability attributes are preserved through `map`.
- Replaced invalid single-line triple-quoted JSON with ordinary escaped string literals.

Production APIs were already correctly actor-isolated and sendable; no production concurrency signature changed.

### Audio conversion

An independent AVFAudio probe showed:

```text
before count=1 bytes=[0] data=[true]
after count=1 bytes=[5608] data=[true]
```

`AVAudioPCMBuffer` reports zero `mDataByteSize` until `frameLength` is set. The converter checked plane capacity before setting the validated frame length, so every non-empty legal input was rejected as `invalidInputPlanes`.

The repair sets `frameLength` immediately after buffer creation and before reading and validating the mutable audio buffer list. This single root fix also repaired all three failing coordinator scenarios.

### Realtime source audits

The intended invariant is that the CoreAudio realtime callback itself performs no allocation, locking, or logging. Registration and teardown lifecycle functions are not realtime callbacks and legitimately allocate and free their handle.

- The IOProc audit previously sliced from `amc_ring_io_proc` through end-of-file, so it incorrectly inspected the later create/destroy lifecycle functions. Its end boundary now stops at `amc_ring_io_proc_create`.
- The byte-push audit matched the data-field name `callback_format` as if it were a callback invocation. The field was renamed to `stream_format`; runtime behavior is unchanged.
- The cross-queue consumer test now captures a narrowly scoped `@unchecked Sendable` ring owner instead of a raw non-`Sendable` `OpaquePointer`. The owner keeps the pointer alive through the asynchronous consumer and destroys it on deinitialization.

## Verification

Focused compilation:

```text
swift build --package-path native/Packages/MeetingCopilotKit --target CopilotPlatformTests
Build complete

swift build --package-path native/Packages/MeetingCopilotKit --target CopilotAudioTests
Build complete

swift build --package-path native/Packages/MeetingCopilotKit --target CopilotRealtimeRingTests
Build complete
```

Original compile-failure groups:

```text
ModelInstallControllerTests: 5 passed, 0 failed
HotkeyManagerTests: 3 passed, 0 failed
AudioReplayBufferTests: 4 passed, 0 failed
Total: 12 passed, 0 failed
```

Runtime root-cause groups:

```text
AudioCaptureCoordinatorTests: 7 passed, 0 failed
AudioFrameConverterTests: 2 passed, 0 failed
RealtimeIngressTests: 5 passed, 0 failed
RealtimeRingTests: 3 passed, 0 failed
Total: 17 passed, 0 failed
```

Complete current package suite:

```text
swift test --package-path native/Packages/MeetingCopilotKit
Executed 124 tests, with 0 failures (0 unexpected)
Exit code: 0
```

The suite grew from 119 to 124 while this repair was in progress because the parallel application-picker task added five passing tests.
