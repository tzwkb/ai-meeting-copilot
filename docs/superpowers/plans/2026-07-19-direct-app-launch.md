# Direct Local App Launch Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the current local Debug delivery fully usable by double-clicking its App, and remove the three indexed Xcode cache Apps that make macOS show four MeetingCopilot entries.

**Architecture:** A Debug-only resolver chooses an explicit environment root first, then a machine-local absolute root injected into the delivery App's `Info.plist`, then the existing bundled-service path. A repeatable Python packager injects the key, ad-hoc signs and scans a staged copy before atomically replacing the delivery App. Release never reads either source-root input.

**Tech Stack:** Swift 6, Foundation, XCTest, Python 3.12 standard library, pytest, XcodeGen/Xcode 26.6, macOS LaunchServices, codesign.

## Global Constraints

- `Info.plist` key: `AIMeetingCopilotDebugRepositoryRootV1`.
- Resolution order in Debug: `AI_MEETING_COPILOT_REPOSITORY_ROOT` environment variable, App-local key, bundled service.
- Any explicit non-empty source root is authoritative: invalid paths fail closed and never search another source checkout.
- Release accepts only the existing bundled `final_validated` runtime path.
- The local packager must not read, copy or print an API Key.
- Keep exactly one `.app` in `/Users/spellbook/Documents/Codex/2026-07-17/wo/outputs/AI-Meeting-Copilot-MVP-交付`.
- Remove duplicates only with path-targeted unregister and recoverable moves to `~/.Trash`; never use global `lsregister -kill`.
- Do not delete knowledge Markdown, meeting notes, credentials, project source or the login Keychain.

## File Map

- Create `native/App/ServiceLaunchResolver.swift`: Debug-only source-root selection and launch-spec construction.
- Create `native/AppTests/ServiceLaunchResolverTests.swift`: resolver precedence, fallback and stale-path tests.
- Modify `native/App/MeetingRuntimeController.swift`: delegate service launch selection to the resolver.
- Modify `native/project.yml`: compile the resolver in the App unit-test target.
- Modify `native/Packages/MeetingCopilotKit/Sources/CopilotSupervisor/ServiceLaunchSpec.swift`: require the Debug runtime profile to be a regular file.
- Modify `native/Packages/MeetingCopilotKit/Tests/CopilotSupervisorTests/ServiceLaunchSpecTests.swift`: missing-profile regression.
- Create `scripts/dev/package-local-debug-app.py`: staged Info.plist injection, signing, scan, backup and replacement.
- Create `python-service/tests/unit/test_package_local_debug_app.py`: real filesystem/codesign packager coverage.
- Modify `docs/runbook.md` and `docs/limitations.md`: direct double-click is the primary local entry point.

---

### Task 1: Debug Runtime Resolver

**Files:**
- Create: `native/App/ServiceLaunchResolver.swift`
- Create: `native/AppTests/ServiceLaunchResolverTests.swift`
- Modify: `native/App/MeetingRuntimeController.swift:1324-1331`
- Modify: `native/project.yml:61-66`
- Modify: `native/Packages/MeetingCopilotKit/Sources/CopilotSupervisor/ServiceLaunchSpec.swift:58-79`
- Modify: `native/Packages/MeetingCopilotKit/Tests/CopilotSupervisorTests/ServiceLaunchSpecTests.swift`

**Interfaces:**
- Consumes: `ServiceLaunchSpec.source(repositoryRoot:)` and `ServiceLaunchSpec.bundled()`.
- Produces: `MeetingServiceLaunchResolver.infoDictionaryKey` and `MeetingServiceLaunchResolver.makeLaunchSpec(environment:infoDictionary:bundled:)`.

- [ ] **Step 1: State branching assumptions**

Record in the test file: an empty environment value is absent; a non-empty environment value is authoritative; the Info.plist value is used only when the environment value is absent; invalid authoritative values throw; no source value invokes the bundled closure.

- [ ] **Step 2: Write failing resolver and profile tests**

Create temporary repository fixtures with executable `python-service/.venv/bin/python` and `config/debug-runtime-profile.json`. Add tests equivalent to:

```swift
func testInfoDictionaryRootIsUsedWithoutEnvironment() throws {
    let root = try makeRepositoryFixture()
    let spec = try MeetingServiceLaunchResolver.makeLaunchSpec(
        environment: [:],
        infoDictionary: [
            MeetingServiceLaunchResolver.infoDictionaryKey: root.path,
        ],
        bundled: { throw ProbeError.bundledCalled }
    )
    XCTAssertEqual(spec.mode, .source)
    XCTAssertEqual(spec.resourceRoot, root.standardizedFileURL)
}

func testEnvironmentRootOverridesInfoDictionaryRoot() throws {
    let environmentRoot = try makeRepositoryFixture()
    let plistRoot = try makeRepositoryFixture()
    let spec = try MeetingServiceLaunchResolver.makeLaunchSpec(
        environment: ["AI_MEETING_COPILOT_REPOSITORY_ROOT": environmentRoot.path],
        infoDictionary: [MeetingServiceLaunchResolver.infoDictionaryKey: plistRoot.path],
        bundled: { throw ProbeError.bundledCalled }
    )
    XCTAssertEqual(spec.resourceRoot, environmentRoot.standardizedFileURL)
}

func testMissingInputsUseBundledSpec() throws {
    let resources = try makeBundledServiceFixture()
    let spec = try MeetingServiceLaunchResolver.makeLaunchSpec(
        environment: [:], infoDictionary: [:],
        bundled: { try .bundled(resourcesRoot: resources) }
    )
    XCTAssertEqual(spec.mode, .bundled)
}

func testStaleInfoDictionaryRootDoesNotInvokeBundledFallback() {
    var bundledCalled = false
    XCTAssertThrowsError(try MeetingServiceLaunchResolver.makeLaunchSpec(
        environment: [:],
        infoDictionary: [MeetingServiceLaunchResolver.infoDictionaryKey: "/missing/repository"],
        bundled: { bundledCalled = true; throw ProbeError.bundledCalled }
    ))
    XCTAssertFalse(bundledCalled)
}
```

Add `testSourceModeRejectsMissingDebugRuntimeProfile` beside existing `ServiceLaunchSpecTests`: create only the executable Python fixture and expect `.serviceMissing`.

- [ ] **Step 3: Run RED**

```bash
swift test --package-path native/Packages/MeetingCopilotKit \
  --filter CopilotSupervisorTests.ServiceLaunchSpecTests
xcodegen generate --spec native/project.yml --project native
xcodebuild test -project native/MeetingCopilot.xcodeproj \
  -scheme MeetingCopilotUnitTests -destination 'platform=macOS' \
  -only-testing:MeetingCopilotTests/ServiceLaunchResolverTests
```

Expected: the profile test fails because the profile is not checked, and the App test fails to compile because the resolver does not exist.

- [ ] **Step 4: Implement the minimal resolver**

Create:

```swift
import CopilotSupervisor
import Foundation

enum MeetingServiceLaunchResolver {
#if DEBUG
    static let environmentKey = "AI_MEETING_COPILOT_REPOSITORY_ROOT"
    static let infoDictionaryKey = "AIMeetingCopilotDebugRepositoryRootV1"
#endif

    static func makeLaunchSpec(
        environment: [String: String] = ProcessInfo.processInfo.environment,
        infoDictionary: [String: Any] = Bundle.main.infoDictionary ?? [:],
        bundled: () throws -> ServiceLaunchSpec = { try .bundled() }
    ) throws -> ServiceLaunchSpec {
#if DEBUG
        if let root = nonEmpty(environment[environmentKey]) {
            return try .source(repositoryRoot: URL(fileURLWithPath: root, isDirectory: true))
        }
        if let root = nonEmpty(infoDictionary[infoDictionaryKey] as? String) {
            return try .source(repositoryRoot: URL(fileURLWithPath: root, isDirectory: true))
        }
#endif
        return try bundled()
    }

#if DEBUG
    private static func nonEmpty(_ value: String?) -> String? {
        guard let value, !value.isEmpty else { return nil }
        return value
    }
#endif
}
```

Change `MeetingRuntimeController.serviceLaunchSpec()` to `try MeetingServiceLaunchResolver.makeLaunchSpec()` and add `App/ServiceLaunchResolver.swift` to `MeetingCopilotTests` sources.

In `ServiceLaunchSpec.source`, require `config/debug-runtime-profile.json` to exist, be a regular file and not be a symbolic link before returning the spec; otherwise throw `.serviceMissing`.

- [ ] **Step 5: Run GREEN and regression**

```bash
swift test --package-path native/Packages/MeetingCopilotKit \
  --filter CopilotSupervisorTests.ServiceLaunchSpecTests
xcodegen generate --spec native/project.yml --project native
xcodebuild test -project native/MeetingCopilot.xcodeproj \
  -scheme MeetingCopilotUnitTests -destination 'platform=macOS' \
  -only-testing:MeetingCopilotTests/ServiceLaunchResolverTests
git diff --check
```

Expected: all focused tests pass and diff check exits 0.

- [ ] **Step 6: Commit**

```bash
git add native/App/ServiceLaunchResolver.swift \
  native/App/MeetingRuntimeController.swift native/AppTests/ServiceLaunchResolverTests.swift \
  native/project.yml \
  native/Packages/MeetingCopilotKit/Sources/CopilotSupervisor/ServiceLaunchSpec.swift \
  native/Packages/MeetingCopilotKit/Tests/CopilotSupervisorTests/ServiceLaunchSpecTests.swift
git commit -m "feat: resolve local debug runtime from app"
```

---

### Task 2: Repeatable Local Debug Packager

**Files:**
- Create: `scripts/dev/package-local-debug-app.py`
- Create: `python-service/tests/unit/test_package_local_debug_app.py`
- Modify: `docs/runbook.md`
- Modify: `docs/limitations.md`

**Interfaces:**
- Consumes: `--source-app`, `--repository-root`, `--delivery-directory`, optional `--backup-root`.
- Produces: `MeetingCopilot-Debug.app` containing `AIMeetingCopilotDebugRepositoryRootV1`, plus one JSON stdout record containing only destination and backup paths.

- [ ] **Step 1: Write failing packager tests**

Create a minimal valid temporary macOS App bundle with an executable and Info.plist. Invoke the missing script with the real repository root and temporary delivery/backup roots. Assert:

```python
assert result.returncode == 0
delivered = delivery / "MeetingCopilot-Debug.app"
with (delivered / "Contents/Info.plist").open("rb") as source:
    info = plistlib.load(source)
assert info["AIMeetingCopilotDebugRepositoryRootV1"] == str(repository_root.resolve())
assert list(delivery.glob("*.app")) == [delivered]
assert subprocess.run(
    ["codesign", "--verify", "--deep", "--strict", str(delivered)], check=False
).returncode == 0
```

Add a second test with an existing destination; assert its marker moves under the supplied backup root. Add a third test with an unrelated second `.app`; assert exit 2 and no mutation.

- [ ] **Step 2: Run RED**

```bash
uv run --project python-service pytest \
  python-service/tests/unit/test_package_local_debug_app.py -q
```

Expected: FAIL because `scripts/dev/package-local-debug-app.py` is absent.

- [ ] **Step 3: Implement the packager**

Use only the Python standard library. The main sequence must be:

```python
validate_regular_directory(source_app)
validate_regular_directory(repository_root)
validate_executable(repository_root / "python-service/.venv/bin/python")
validate_regular_file(repository_root / "config/debug-runtime-profile.json")
ensure_only_expected_app(delivery_directory, "MeetingCopilot-Debug.app")

with tempfile.TemporaryDirectory(prefix=".meeting-copilot-local-", dir=delivery_directory) as stage:
    staged_app = Path(stage) / "MeetingCopilot-Debug.app"
    run(["/usr/bin/ditto", str(source_app), str(staged_app)])
    update_plist(staged_app / "Contents/Info.plist", repository_root.resolve())
    run(["/usr/bin/codesign", "--force", "--deep", "--sign", "-", str(staged_app)])
    run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(staged_app)])
    run([
        str(repository_root / "python-service/.venv/bin/python"), "-I", "-B",
        str(repository_root / "scripts/validation/scan-sensitive-artifacts.py"),
        str(staged_app),
    ], require_zero_findings=True)
    backup = backup_existing_destination(destination, backup_root)
    shutil.move(staged_app, destination)
```

`update_plist` must load and dump with `plistlib`, and must reject every source App that already carries `AIMeetingCopilotDebugRepositoryRootV1`; packaging always begins from an unconfigured build product. `ensure_only_expected_app` fails if any top-level `.app` other than the destination exists. All errors print content-free messages to stderr and exit 2. Stdout is a JSON object with `destination` and nullable `backup`; never include environment data or credential contents.

- [ ] **Step 4: Run GREEN and checks**

```bash
uv run --project python-service pytest \
  python-service/tests/unit/test_package_local_debug_app.py -q
uv run --project python-service ruff check \
  scripts/dev/package-local-debug-app.py \
  python-service/tests/unit/test_package_local_debug_app.py
git diff --check
```

Expected: all tests and checks pass.

- [ ] **Step 5: Update documentation and commit**

Change the runbook's immediate-use step 1 to double-click `MeetingCopilot-Debug.app`; describe `.command` as optional diagnosis only. Update limitations to state that direct launch is current-Mac Debug functionality, not a portable or notarized release.

```bash
git add scripts/dev/package-local-debug-app.py \
  python-service/tests/unit/test_package_local_debug_app.py \
  docs/runbook.md docs/limitations.md
git commit -m "build: package directly launchable debug app"
```

---

### Task 3: Build, Replace, Clean Duplicates and Verify

**Files:**
- Update: `/Users/spellbook/Documents/Codex/2026-07-17/wo/outputs/AI-Meeting-Copilot-MVP-交付/MeetingCopilot-Debug.app`
- Move recoverably: the two DerivedData roots listed in the design.

**Interfaces:**
- Consumes: Task 2 packager and the current repository root.
- Produces: one directly launchable local Debug App and one targeted Trash backup directory.

- [ ] **Step 1: Run aggregate source verification**

```bash
swift test --package-path native/Packages/MeetingCopilotKit
xcodegen generate --spec native/project.yml --project native
xcodebuild test -project native/MeetingCopilot.xcodeproj \
  -scheme MeetingCopilotUnitTests -destination 'platform=macOS'
xcodebuild build -project native/MeetingCopilot.xcodeproj \
  -scheme MeetingCopilot -configuration Debug -destination 'platform=macOS' \
  -derivedDataPath /tmp/meeting-copilot-direct-launch-debug
xcodebuild build -project native/MeetingCopilot.xcodeproj \
  -scheme MeetingCopilot -configuration Release -destination 'platform=macOS' \
  -derivedDataPath /tmp/meeting-copilot-direct-launch-release
if strings /tmp/meeting-copilot-direct-launch-release/Build/Products/Release/MeetingCopilot.app/Contents/MacOS/MeetingCopilot \
  | rg 'AIMeetingCopilotDebugRepositoryRootV1|AI_MEETING_COPILOT_REPOSITORY_ROOT'; then
  exit 1
fi
```

Expected: package, App unit tests and both builds pass; neither Debug source-root key is present in the Release executable.

- [ ] **Step 2: Package without destroying the current delivery**

Stop only currently running MeetingCopilot processes. Run the new packager with the Debug build, current repository root, exact delivery directory and a fresh `~/.Trash/AI-Meeting-Copilot-direct-launch.*` backup root. Verify the App's key, code signature, zero scanner findings and exactly one top-level `.app`.

- [ ] **Step 3: Clean the three indexed cache Apps**

Resolve and re-check the two exact DerivedData roots. Use the LaunchServices `lsregister -u` command on the two cached MeetingCopilot Apps and one cached UI Runner. Move both DerivedData roots into one fresh `~/.Trash/MeetingCopilot-build-cache.*` directory. Parse LaunchServices paths for remaining MeetingCopilot build/test bundles and target-unregister every path except the delivery App. Register the delivery App with `lsregister -f`. Do not invoke `lsregister -kill`.

- [ ] **Step 4: Prove direct double-click behavior**

Ensure no MeetingCopilot process is running. Use Computer Use to open the delivery App directly from Finder, not the `.command`. Verify the delivered process path, the compact overlay, Details/Collapse and Settings ordering. Confirm the process was not launched with `AI_MEETING_COPILOT_REPOSITORY_ROOT`; use the App's resolver test/probe to confirm the Info.plist root yields `.source` and the supervisor reaches ready after meeting roots are configured.

- [ ] **Step 5: Final regression and inventory**

Run the complete unlocked UI suite, strict code-sign verification, delivery-wide sensitive scanner, `git diff --check`, `git status --short`, Spotlight bundle-ID queries and Computer Use `list_apps`. Expected: UI 6/6, scanner 0, one indexed delivery App, no indexed UI Runner and no duplicate MeetingCopilot entries.

- [ ] **Step 6: Record and commit final documentation evidence**

Update `.superpowers/sdd/progress.md` with first-run versus retry evidence. Commit only tracked documentation changes if any; keep the feature branch/worktree for local use and do not publish.
