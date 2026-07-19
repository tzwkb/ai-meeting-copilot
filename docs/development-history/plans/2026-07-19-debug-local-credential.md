# Debug Local Credential Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (- [ ]) syntax for tracking.

**Goal:** Make the existing Debug meeting copilot usable with a persistent DeepSeek key outside the repository while Release remains Keychain-only and fail-closed.

**Architecture:** Add a Debug-only Swift LocalCredentialFileBackend behind CredentialStore. The Debug App and source-debug native driver select it, then reuse the existing one-shot stdin envelope so Python still keeps the key only in memory. A stdin-only Python tool provisions the fixed Application Support file with 0700/0600 permissions.

**Tech Stack:** Swift 6, Foundation, Darwin POSIX APIs, XCTest, Python 3.12, pytest, macOS 14.2, XcodeGen/Xcode.

## Global Constraints

- Credential path: ~/Library/Application Support/AI-Meeting-Copilot/Credentials/deepseek.key.
- Directory mode exactly 0700; file mode exactly 0600; both owned by the effective user.
- Value is one non-empty UTF-8 line, no terminal newline, embedded CR/LF, NUL, surrounding whitespace, or more than 16 KiB.
- Never put the key in Git, argv, environment variables, UserDefaults, WebSocket messages, reports, logs, or error text.
- local_file is Debug/source-debug only. Release rejects it before credential read or service launch.
- Keep the existing length-prefixed stdin envelope from Swift to Python.
- Never reset or modify ~/Library/Keychains/login.keychain-db.
- Delete only /Users/spellbook/Library/Keychains/AI-Meeting-Copilot.keychain-db, after the new file is successfully read.
- The worktree contains prior MVP changes. After the fresh baseline suites pass, create one local baseline checkpoint commit; subsequent tasks commit only their task-scoped files or staged hunks. Do not push, merge, or publish.

## File Map

- Create native/Packages/MeetingCopilotKit/Sources/CopilotPlatform/LocalCredentialFileBackend.swift: Debug-only POSIX backend.
- Modify native/Packages/MeetingCopilotKit/Sources/CopilotPlatform/CredentialStore.swift: content-free local-store error.
- Modify native/Packages/MeetingCopilotKit/Tests/CopilotPlatformTests/CredentialStoreTests.swift: backend tests.
- Modify native/Packages/MeetingCopilotKit/Sources/CopilotIntegrationDriver/IntegrationScenarioRunner.swift: source parsing and selection.
- Modify native/Packages/MeetingCopilotKit/Tests/CopilotIntegrationDriverTests/IntegrationScenarioRunnerTests.swift: parser and single-read regression.
- Modify native/App/MeetingRuntimeController.swift: Debug App default backend.
- Modify scripts/validation/run-real-endpoint.py and its tests: local-file metadata preflight and driver flag.
- Create scripts/dev/store-diagnostic-credential.py and python-service/tests/unit/test_store_diagnostic_credential.py.
- Modify benchmarks/config/real-endpoint.yaml and user-facing docs.

---

### Task 1: Debug-Only Local Credential Backend

**Files:**
- Create: native/Packages/MeetingCopilotKit/Sources/CopilotPlatform/LocalCredentialFileBackend.swift
- Modify: native/Packages/MeetingCopilotKit/Sources/CopilotPlatform/CredentialStore.swift
- Test: native/Packages/MeetingCopilotKit/Tests/CopilotPlatformTests/CredentialStoreTests.swift

**Interfaces:**
- Consumes: CredentialReference and CredentialStoreBackend.
- Produces: LocalCredentialFileBackend.init(fileURL:expectedReference:), defaultDeepSeekURL(), and CredentialStoreError.localFileUnavailable.

- [ ] **Step 1: Write failing tests**

Add a LocalCredentialFixture using a fresh temporary directory and this reference:

~~~swift
let reference = CredentialReference(
    service: "com.tzwkb.meetingcopilot.diagnostic",
    account: "deepseek"
)
~~~

Test round-trip, private modes, idempotent deletion, and missing-file nil:

~~~swift
func testLocalBackendRoundTripsWithPrivateModes() throws {
    let fixture = try LocalCredentialFixture()
    let backend = LocalCredentialFileBackend(
        fileURL: fixture.fileURL,
        expectedReference: fixture.reference
    )
    try backend.save(Data("sk-seeded-value".utf8), for: fixture.reference)
    XCTAssertEqual(try backend.load(fixture.reference), Data("sk-seeded-value".utf8))
    XCTAssertEqual(try fixture.mode(of: fixture.directoryURL), 0o700)
    XCTAssertEqual(try fixture.mode(of: fixture.fileURL), 0o600)
    try backend.delete(fixture.reference)
    try backend.delete(fixture.reference)
    XCTAssertNil(try backend.load(fixture.reference))
}
~~~

Use a table test for mode 0644, symlink, directory-as-file, empty data, 16 KiB + 1 byte, embedded newline, NUL, surrounding whitespace, and a mismatched reference. Seed sk-do-not-echo and assert String(describing: error) never contains it.

- [ ] **Step 2: Run RED**

~~~bash
swift test --package-path native/Packages/MeetingCopilotKit \
  --filter CopilotPlatformTests.CredentialStoreTests
~~~

Expected: compile failure because LocalCredentialFileBackend does not exist.

- [ ] **Step 3: Implement the minimal backend**

Extend the error enum:

~~~swift
public enum CredentialStoreError: Error, Sendable, Equatable {
    case keychain(OSStatus)
    case localFileUnavailable
    case invalidResult
}
~~~

Create the Debug-only public surface:

~~~swift
#if DEBUG
import Darwin
import Foundation

public struct LocalCredentialFileBackend: CredentialStoreBackend {
    public static let maximumByteCount = 16 * 1024
    public let fileURL: URL
    public let expectedReference: CredentialReference

    public init(fileURL: URL, expectedReference: CredentialReference) {
        self.fileURL = fileURL.standardizedFileURL
        self.expectedReference = expectedReference
    }

    public static func defaultDeepSeekURL(
        fileManager: FileManager = .default
    ) -> URL {
        let support = fileManager.urls(
            for: .applicationSupportDirectory,
            in: .userDomainMask
        ).first ?? fileManager.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support", isDirectory: true)
        return support
            .appendingPathComponent("AI-Meeting-Copilot", isDirectory: true)
            .appendingPathComponent("Credentials", isDirectory: true)
            .appendingPathComponent("deepseek.key", isDirectory: false)
    }

    public func load(_ reference: CredentialReference) throws -> Data?
    public func save(_ value: Data, for reference: CredentialReference) throws
    public func delete(_ reference: CredentialReference) throws
}
#endif
~~~

Implementation invariants:

1. Check reference == expectedReference before any I/O.
2. Validate parent with lstat: directory, no symlink, current UID, mode 0700.
3. Load with open(O_RDONLY | O_NOFOLLOW | O_CLOEXEC), then fstat: regular file, st_nlink == 1, current UID, mode 0600, size 1...16384. Read with EINTR handling. Reject invalid UTF-8, CR/LF, NUL, surrounding whitespace, and empty content. Return nil only for ENOENT.
4. Save by mkdir mode 0700 when absent and validate the parent. If the target exists, reject it unless lstat confirms a current-user regular non-symlink file with mode 0600 and one link. Create a UUID sibling using O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC and mode 0600, write with EINTR handling, fsync, close, and rename atomically. Defer unlink of an unfinished temp file.
5. Delete only the exact target with unlink; accept ENOENT.
6. Map unsafe metadata and unexpected POSIX failures to localFileUnavailable; invalid content to invalidResult. Never embed data in errors.

- [ ] **Step 4: Verify GREEN**

~~~bash
swift test --package-path native/Packages/MeetingCopilotKit \
  --filter CopilotPlatformTests.CredentialStoreTests
swift test --package-path native/Packages/MeetingCopilotKit \
  --filter CopilotPlatformTests
git diff --check -- \
  native/Packages/MeetingCopilotKit/Sources/CopilotPlatform \
  native/Packages/MeetingCopilotKit/Tests/CopilotPlatformTests
~~~

Expected: all pass, diff check exit 0.

---

### Task 2: Debug App and Native Driver Selection

**Files:**
- Modify: native/Packages/MeetingCopilotKit/Sources/CopilotIntegrationDriver/IntegrationScenarioRunner.swift
- Modify: native/Packages/MeetingCopilotKit/Tests/CopilotIntegrationDriverTests/IntegrationScenarioRunnerTests.swift
- Modify: native/App/MeetingRuntimeController.swift

**Interfaces:**
- Consumes: LocalCredentialFileBackend and IntegrationDriverOptions.
- Produces: CredentialSource.keychain/localFile, strict --credential-source, and Debug default-store factories.

- [ ] **Step 1: Write failing parser and read-count tests**

~~~swift
func testRealEndpointAcceptsLocalFileOnlyForSourceDebug() throws {
    let options = try IntegrationDriverOptions.parse(
        realEndpointArguments + ["--credential-source", "local_file"]
    )
    XCTAssertEqual(options.credentialSource, .localFile)
}

func testNonRealScenarioRejectsCredentialSource() {
    XCTAssertThrowsError(try IntegrationDriverOptions.parse(
        deterministicArguments + ["--credential-source", "local_file"]
    ))
}
~~~

Add a lock-protected CountingCredentialBackend. Drive a real-endpoint start that stops on missing credential and assert exactly one load, proving the separate preflight is gone.

- [ ] **Step 2: Run RED**

~~~bash
swift test --package-path native/Packages/MeetingCopilotKit \
  --filter CopilotIntegrationDriverTests.IntegrationScenarioRunnerTests
~~~

Expected: compile failure for missing CredentialSource.

- [ ] **Step 3: Implement selection**

Add:

~~~swift
public enum CredentialSource: String, Sendable, Equatable {
    case keychain
    case localFile = "local_file"
}
~~~

Add credentialSource to IntegrationDriverOptions and allow --credential-source. Require it only for real-endpoint. Under DEBUG, source-debug requires local_file. Bundled-release requires keychain. Non-real scenarios reject the flag. Under !DEBUG, local_file is invalid.

Change SupervisorScenarioExecutor.init to accept CredentialStore? override. When no override and source is localFile, build a LocalCredentialFileBackend from defaultDeepSeekURL and the exact service/account reference. Otherwise use CredentialStore(). Delete the standalone load block in execute; keep only the supervisor credentialProvider so every actual launch/recovery loads once.

Add before MeetingRuntimeController:

~~~swift
private func defaultMeetingCredentialStore() -> CredentialStore {
#if DEBUG
    let reference = CredentialReference(service: credentialService, account: "deepseek")
    return CredentialStore(backend: LocalCredentialFileBackend(
        fileURL: LocalCredentialFileBackend.defaultDeepSeekURL(),
        expectedReference: reference
    ))
#else
    return CredentialStore()
#endif
}
~~~

Change only the initializer default to credentialStore: CredentialStore = defaultMeetingCredentialStore(). Injected test stores remain unchanged.

- [ ] **Step 4: Verify tests and Debug/Release builds**

~~~bash
swift test --package-path native/Packages/MeetingCopilotKit \
  --filter CopilotIntegrationDriverTests.IntegrationScenarioRunnerTests
swift test --package-path native/Packages/MeetingCopilotKit
xcodebuild -project native/MeetingCopilot.xcodeproj -scheme MeetingCopilot \
  -configuration Debug build CODE_SIGNING_ALLOWED=NO
xcodebuild -project native/MeetingCopilot.xcodeproj -scheme MeetingCopilot \
  -configuration Release build CODE_SIGNING_ALLOWED=NO
~~~

Expected: tests and both builds pass; Release parser coverage proves local_file rejection.

---

### Task 3: Source-Debug Runner and Stdin-Only Provisioner

**Files:**
- Modify: scripts/validation/run-real-endpoint.py
- Test: python-service/tests/integration/providers/test_real_endpoint_runner.py
- Create: scripts/dev/store-diagnostic-credential.py
- Test: python-service/tests/unit/test_store_diagnostic_credential.py
- Modify: benchmarks/config/real-endpoint.yaml

**Interfaces:**
- Consumes: native --credential-source local_file.
- Produces: RealEndpointConfig.credential_source, metadata-only local-file preflight, and store_credential(stdin, target=DEFAULT_PATH).

- [ ] **Step 1: Write failing Python tests**

Update every exact config fixture with credential_source. Assert source-debug accepts only local_file, bundled-release only keychain, and the driver command includes:

~~~python
assert command[command.index("--credential-source") + 1] == "local_file"
assert "sk-" not in " ".join(command)
~~~

Create provisioner tests:

~~~python
def test_store_credential_writes_private_atomic_file(tmp_path: Path) -> None:
    target = tmp_path / "Credentials" / "deepseek.key"
    store_credential(io.BytesIO(b"sk-seeded\n"), target=target)
    assert target.read_bytes() == b"sk-seeded"
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
~~~

Parameterize empty, two-line, NUL, surrounding whitespace, and oversized values; test symlink parent and unsafe existing target. Captured output/error must not contain the seeded secret.

- [ ] **Step 2: Run RED**

~~~bash
cd python-service
.venv/bin/python -I -B -m pytest \
  tests/integration/providers/test_real_endpoint_runner.py \
  tests/unit/test_store_diagnostic_credential.py -q
~~~

Expected: failures for missing credential_source and missing provisioner module.

- [ ] **Step 3: Implement runner configuration**

Require credential_source in the exact schema:

~~~python
if runtime_mode == "source_debug" and credential_source != "local_file":
    raise RealEndpointValidationError("credential_source_runtime_mismatch")
if runtime_mode == "bundled_release" and credential_source != "keychain":
    raise RealEndpointValidationError("credential_source_runtime_mismatch")
~~~

For local_file, replace the Keychain-existence preflight with metadata-only lstat checks: fixed deepseek path, parent current-user 0700, regular non-symlink file current-user 0600, size 1...16384. Python must not read the key. Pass --credential-source local_file to the native driver.

- [ ] **Step 4: Implement the stdin-only writer**

Expose:

~~~python
MAX_SECRET_BYTES = 16 * 1024
DEFAULT_PATH = (
    Path.home()
    / "Library/Application Support/AI-Meeting-Copilot/Credentials/deepseek.key"
)

class CredentialProvisionError(ValueError):
    pass

def store_credential(stdin: BinaryIO, *, target: Path = DEFAULT_PATH) -> None:
    raw = stdin.readline(MAX_SECRET_BYTES + 3)
    extra = stdin.read(1)
    if extra or len(raw) > MAX_SECRET_BYTES + 2:
        raise CredentialProvisionError("credential_input_invalid")
    if raw.endswith(b"\r\n"):
        raw = raw[:-2]
    elif raw.endswith(b"\n"):
        raw = raw[:-1]
    if (
        not raw
        or len(raw) > MAX_SECRET_BYTES
        or b"\n" in raw
        or b"\r" in raw
        or b"\x00" in raw
    ):
        raise CredentialProvisionError("credential_input_invalid")
    text = raw.decode("utf-8")
    if text.strip() != text:
        raise CredentialProvisionError("credential_input_invalid")
    atomic_private_write(target, raw)
~~~

atomic_private_write creates or validates the parent as current-user 0700, creates a same-directory 0600 temporary with os.open and O_EXCL | O_NOFOLLOW, writes and fsyncs, then os.replace; it always unlinks unfinished temporary data. main has no CLI options, reads sys.stdin.buffer, prints only credential_saved and the fixed path, and emits content-free errors.

Set credential_source: local_file in benchmarks/config/real-endpoint.yaml.

- [ ] **Step 5: Verify GREEN and static checks**

~~~bash
cd python-service
.venv/bin/python -I -B -m pytest \
  tests/integration/providers/test_real_endpoint_runner.py \
  tests/unit/test_store_diagnostic_credential.py -q
.venv/bin/ruff check ../scripts/dev/store-diagnostic-credential.py \
  ../scripts/validation/run-real-endpoint.py \
  tests/integration/providers/test_real_endpoint_runner.py \
  tests/unit/test_store_diagnostic_credential.py
.venv/bin/mypy --strict ../scripts/dev/store-diagnostic-credential.py \
  ../scripts/validation/run-real-endpoint.py
~~~

Expected: tests, Ruff, and strict mypy pass.

---

### Task 4: Provision Key, Run DeepSeek, Build Usable App

**Files:**
- Runtime: ~/Library/Application Support/AI-Meeting-Copilot/Credentials/deepseek.key
- Build: native/DerivedData/Build/Products/Debug/MeetingCopilot.app

**Interfaces:**
- Consumes: the already authorized key through stdin.
- Produces: a private local credential, true DeepSeek gate, and launchable Debug App.

- [ ] **Step 1: Provision without echo**

Run in a PTY with no key in the command:

~~~bash
python-service/.venv/bin/python -I -B scripts/dev/store-diagnostic-credential.py
~~~

Send the authorized key once through stdin. Verify metadata only:

~~~bash
stat -f 'uid=%u mode=%Lp size=%z' \
  "$HOME/Library/Application Support/AI-Meeting-Copilot/Credentials/deepseek.key"
~~~

Expected: current UID, mode 600, size 1...16384.

- [ ] **Step 2: Build driver and run 100 true turns**

~~~bash
swift build --package-path native/Packages/MeetingCopilotKit \
  --product NativeIntegrationDriver
DRIVER=native/Packages/MeetingCopilotKit/.build/arm64-apple-macosx/debug/NativeIntegrationDriver
DIGEST=$(shasum -a 256 "$DRIVER" | awk '{print $1}')
caffeinate -dimsu python-service/.venv/bin/python -I -B \
  scripts/validation/run-real-endpoint.py \
  --config benchmarks/config/real-endpoint.yaml \
  --expected-driver-sha256 "$DIGEST" \
  --turns 100 \
  --output /Users/spellbook/Documents/Codex/2026-07-17/wo/work/real-endpoint-local-file-final
~~~

Expected: fake=false; 100 turns; success >=95%; p50 <=1000 ms; p95 <=2000 ms; zero fabricated citations and scanner findings. Preserve any actual failure; never weaken gates.

- [ ] **Step 3: Delete only the project Keychain after successful file read**

After the run reaches service launch:

~~~bash
/usr/bin/security default-keychain -d user -s \
  /Users/spellbook/Library/Keychains/login.keychain-db
/usr/bin/security delete-keychain \
  /Users/spellbook/Library/Keychains/AI-Meeting-Copilot.keychain-db
/usr/bin/security list-keychains -d user -s \
  /Users/spellbook/Library/Keychains/login.keychain-db
~~~

Read back default/search-list metadata. Never alter a login Keychain item.

- [ ] **Step 4: Build and launch Debug App**

~~~bash
xcodegen generate --spec native/project.yml --project native
xcodebuild -project native/MeetingCopilot.xcodeproj -scheme MeetingCopilot \
  -configuration Debug -derivedDataPath native/DerivedData \
  build CODE_SIGNING_ALLOWED=NO
open native/DerivedData/Build/Products/Debug/MeetingCopilot.app
~~~

Expected: build exit 0; app starts and reports credential configured without a Keychain prompt. The user handles first-use microphone and screen-capture permission prompts.

---

### Task 5: Full Regression, Soak, and Handoff

**Files:**
- Modify: docs/runbook.md
- Modify: docs/limitations.md
- Modify: docs/validation/real-endpoint-fixture-contract.md
- Modify: delivery README and generated evidence copies only.

**Interfaces:**
- Consumes: usable Debug App and real-endpoint evidence.
- Produces: fresh regressions, current two-hour soak, and startup instructions.

- [ ] **Step 1: Run fresh regression**

~~~bash
cd python-service
.venv/bin/python -I -B -m pytest -q
.venv/bin/ruff check src tests ../scripts
.venv/bin/mypy --strict src ../scripts
cd ../native/Packages/MeetingCopilotKit
swift test
cd ../../..
xcodebuild -project native/MeetingCopilot.xcodeproj -scheme MeetingCopilot \
  -configuration Debug build-for-testing CODE_SIGNING_ALLOWED=NO
xcodebuild -project native/MeetingCopilot.xcodeproj -scheme MeetingCopilot \
  -configuration Release build CODE_SIGNING_ALLOWED=NO
git diff --check
~~~

Expected: every command exits 0. Report fresh counts, not historical counts.

- [ ] **Step 2: Run current-driver two-hour soak**

~~~bash
caffeinate -dimsu python-service/.venv/bin/python -I -B \
  scripts/validation/run-soak.py \
  --duration 2h \
  --config benchmarks/config/e2e.yaml \
  --output /Users/spellbook/Documents/Codex/2026-07-17/wo/work/soak-local-file-final \
  --expected-driver-sha256 "$DIGEST"
~~~

Expected: one service generation, successful teardown attestation, monotonic resource samples, no orphan, zero sensitive findings.

- [ ] **Step 3: Update durable docs and evidence**

Document:

- Debug credential is plaintext at the fixed 0600 path and readable by same-user processes.
- Release refuses local_file and remains blocked pending signed App + Data Protection Keychain.
- Key never enters Git, argv, environment, WebSocket, logs, reports, or delivery.
- Startup: launch Debug App, choose Knowledge Root/output, grant macOS permissions manually, start meeting.
- Avatar, voice cloning, and autonomous speaking remain out of scope.

Copy only generated gate/native/run JSON to delivery. Run the official sensitive scanner over delivery and parse its JSON.

- [ ] **Step 4: Final evidence review**

~~~bash
git status --short
git diff --check
ps -axo pid=,ppid=,stat=,command= | \
  rg 'NativeIntegrationDriver|copilot_service|run-real-endpoint|run-soak' || true
~~~

Confirm no orphan, no project Keychain search-list entry, and no credential file in Git status. Hand off the Debug App path, runbook, real gate, soak gate, and Release-only blockers.
