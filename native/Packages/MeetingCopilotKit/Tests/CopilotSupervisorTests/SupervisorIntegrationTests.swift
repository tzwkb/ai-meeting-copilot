import Foundation
import Darwin
import XCTest
@testable import CopilotSupervisor

final class SupervisorIntegrationTests: XCTestCase {
    func testStopCancelsStartupWaitingForIncompleteReadyLine() async throws {
        let launcher = RecordingProcessLauncher(
            lines: [nil],
            exitBehavior: .onTerminate
        )
        let supervisor = CopilotServiceSupervisor(
            launchSpec: Self.bundledSpec,
            launcher: launcher,
            processController: launcher.processController,
            readyTimeout: .milliseconds(500),
            terminationTimeout: .milliseconds(10),
            killTimeout: .milliseconds(10)
        )
        let starting = Task { try await supervisor.start() }
        let launchDeadline = ContinuousClock.now.advanced(by: .milliseconds(200))
        while launcher.launchCount == 0 && ContinuousClock.now < launchDeadline {
            await Task.yield()
        }
        XCTAssertEqual(launcher.launchCount, 1)

        let stopStarted = ContinuousClock.now
        let stopped = await supervisor.stopAndAttestExit()

        XCTAssertTrue(stopped)
        XCTAssertLessThan(stopStarted.duration(to: .now), .milliseconds(200))
        XCTAssertEqual(launcher.terminateCount, 1)
        XCTAssertFalse(launcher.processController.isAlive(100))
        _ = await starting.result
    }

    func testCancelledStartupCleanupPollingDoesNotBusySpin() async throws {
        let launcher = RecordingProcessLauncher(
            lines: [nil],
            exitBehavior: .never
        )
        let supervisor = CopilotServiceSupervisor(
            launchSpec: Self.bundledSpec,
            launcher: launcher,
            processController: launcher.processController,
            readyTimeout: .seconds(5),
            terminationTimeout: .milliseconds(10),
            killTimeout: .milliseconds(10)
        )
        let starting = Task { try await supervisor.start() }
        let launchDeadline = ContinuousClock.now.advanced(by: .milliseconds(200))
        while launcher.launchCount == 0 && ContinuousClock.now < launchDeadline {
            await Task.yield()
        }
        XCTAssertEqual(launcher.launchCount, 1)

        let stopStarted = ContinuousClock.now
        let stopped = await supervisor.stopAndAttestExit()

        XCTAssertFalse(stopped)
        XCTAssertLessThan(stopStarted.duration(to: .now), .milliseconds(300))
        XCTAssertLessThan(launcher.processController.isAliveQueryCount, 100)
        XCTAssertLessThan(launcher.processController.processGroupQueryCount, 100)
        _ = await starting.result
    }

    func testImmediatelyCancelledStateStreamsDoNotRemainRegistered() async throws {
        let supervisor = CopilotServiceSupervisor(launchSpec: Self.bundledSpec)

        for _ in 0..<2_000 {
            let stream = supervisor.states()
            let consuming = Task(priority: .high) {
                for await _ in stream {}
            }
            consuming.cancel()
            await consuming.value
        }
        for _ in 0..<100 { await Task.yield() }

        let registeredCount = try await supervisor.registeredStateStreamCountForTests()
        XCTAssertEqual(registeredCount, 0)
    }

    func testConcurrentStartsShareOneLaunchAndEndpoint() async throws {
        let launcher = RecordingProcessLauncher(
            lines: [
                Self.readyLine(status: "final_validated", servicePID: 100),
                Self.readyLine(status: "final_validated", servicePID: 101),
            ],
            readyDelay: .milliseconds(50)
        )
        let supervisor = CopilotServiceSupervisor(
            launchSpec: Self.bundledSpec,
            launcher: launcher,
            processController: launcher.processController
        )

        let first = Task { try await supervisor.start() }
        let second = Task { try await supervisor.start() }
        let firstEndpoint = try await first.value
        let secondEndpoint = try await second.value

        XCTAssertEqual(firstEndpoint, secondEndpoint)
        XCTAssertEqual(launcher.launchCount, 1)
        let observedIdentity = await supervisor.currentProcessIdentity()
        let identity = try XCTUnwrap(observedIdentity)
        XCTAssertEqual(identity.launchInvocationCount, 1)
        await supervisor.stop()
    }

    func testReadyFailureCleansUnreportedDescendantsFromEveryAttempt() async throws {
        let launcher = RecordingProcessLauncher(
            lines: [
                Self.readyLine(status: "provisional_unvalidated", servicePID: 100),
                Self.readyLine(status: "provisional_unvalidated", servicePID: 101),
                Self.readyLine(status: "provisional_unvalidated", servicePID: 102),
            ],
            unreportedChildOffset: 1_000
        )
        let supervisor = CopilotServiceSupervisor(
            launchSpec: Self.bundledSpec,
            launcher: launcher,
            processController: launcher.processController,
            terminationTimeout: .milliseconds(10),
            killTimeout: .milliseconds(10),
            sleep: { _ in }
        )

        _ = try? await supervisor.start()

        for processID: Int32 in 1_100...1_102 {
            XCTAssertFalse(
                launcher.processController.isAlive(processID),
                "unreported descendant \(processID) survived cleanup"
            )
        }
    }

    func testOversizedCredentialIsRejectedBeforeExecutableRuns() throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let marker = root.appendingPathComponent("launched")
        let spec = ServiceLaunchSpec(
            mode: .bundled,
            executable: URL(fileURLWithPath: "/usr/bin/touch"),
            arguments: [marker.path],
            resourceRoot: root,
            environmentAllowlist: []
        )
        var credential: ProviderCredential? = ProviderCredential(
            providerID: "deepseek",
            secret: Data(repeating: 0x61, count: 16 * 1_024 * 1_024)
        )

        XCTAssertThrowsError(try ProcessLauncher(parentEnvironment: [:]).launch(
            spec: spec,
            credential: &credential
        )) { error in
            XCTAssertEqual(error as? ProcessLauncherError, .credentialEnvelopeTooLarge)
        }
        Thread.sleep(forTimeInterval: 0.05)
        XCTAssertFalse(FileManager.default.fileExists(atPath: marker.path))
        XCTAssertNil(credential)
    }

    func testRealLauncherKillsUnreportedChildrenThatIgnoreTerminate() async throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let childPIDs = root.appendingPathComponent("child-pids")
        let script = root.appendingPathComponent("launcher.sh")
        try Data(
            """
            #!/bin/sh
            /bin/sh -c 'trap "" TERM; while :; do /bin/sleep 1; done' &
            echo $! >> "$1"
            printf 'not-ready\n'
            trap '' TERM
            wait
            """.utf8
        ).write(to: script)
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o755],
            ofItemAtPath: script.path
        )
        let launchSpec = ServiceLaunchSpec(
            mode: .bundled,
            executable: script,
            arguments: [childPIDs.path],
            resourceRoot: root,
            environmentAllowlist: []
        )
        let supervisor = CopilotServiceSupervisor(
            launchSpec: launchSpec,
            readyTimeout: .milliseconds(500),
            terminationTimeout: .milliseconds(20),
            killTimeout: .milliseconds(100),
            sleep: { _ in }
        )

        _ = try? await supervisor.start()

        let recorded = try String(contentsOf: childPIDs, encoding: .utf8)
            .split(separator: "\n")
            .compactMap { Int32($0) }
        XCTAssertEqual(recorded.count, 3)
        for processIdentifier in recorded {
            XCTAssertEqual(Darwin.kill(processIdentifier, 0), -1)
            XCTAssertEqual(errno, ESRCH)
        }
    }

    func testProcessLauncherCreatesAnIndependentProcessGroup() async throws {
        var credential: ProviderCredential?
        let launched = try ProcessLauncher(parentEnvironment: [:]).launch(
            spec: ServiceLaunchSpec(
                mode: .bundled,
                executable: URL(fileURLWithPath: "/bin/sleep"),
                arguments: ["60"],
                resourceRoot: URL(fileURLWithPath: "/tmp"),
                environmentAllowlist: []
            ),
            credential: &credential
        )
        XCTAssertEqual(launched.processGroupIdentifier, launched.processIdentifier)
        XCTAssertTrue(launched.isProcessGroupAlive())
        launched.kill()
        _ = await launched.waitForExit()
        XCTAssertFalse(launched.isProcessGroupAlive())
    }

    func testFailedCleanupRemainsQuarantinedAcrossConcurrentAndRepeatedStops() async throws {
        let launcher = RecordingProcessLauncher(
            lines: [Self.readyLine(status: "final_validated", servicePID: 100)],
            exitBehavior: .never
        )
        let supervisor = CopilotServiceSupervisor(
            launchSpec: Self.bundledSpec,
            launcher: launcher,
            processController: launcher.processController,
            terminationTimeout: .milliseconds(20),
            killTimeout: .milliseconds(20)
        )
        _ = try await supervisor.start()

        let first = Task { await supervisor.stopAndAttestExit() }
        try await Task.sleep(for: .milliseconds(2))
        let second = Task { await supervisor.stopAndAttestExit() }

        let firstResult = await first.value
        let secondResult = await second.value
        let repeatedResult = await supervisor.stopAndAttestExit()
        XCTAssertFalse(firstResult)
        XCTAssertFalse(secondResult)
        XCTAssertFalse(repeatedResult)
        XCTAssertTrue(launcher.processController.isAlive(100))
        guard case .needsUserAction("service_cleanup_failed") = await supervisor.currentState else {
            XCTFail("failed cleanup must remain quarantined and visible")
            return
        }
    }

    func testStartWaitsForInFlightStopBeforeLaunchingReplacement() async throws {
        let launcher = RecordingProcessLauncher(
            lines: [
                Self.readyLine(status: "final_validated", servicePID: 100),
                Self.readyLine(status: "final_validated", servicePID: 101),
            ],
            exitBehavior: .onKill
        )
        let supervisor = CopilotServiceSupervisor(
            launchSpec: Self.bundledSpec,
            launcher: launcher,
            processController: launcher.processController,
            terminationTimeout: .milliseconds(40),
            killTimeout: .milliseconds(20)
        )
        _ = try await supervisor.start()

        let stopping = Task { await supervisor.stopAndAttestExit() }
        try await Task.sleep(for: .milliseconds(2))
        let restarting = Task { try await supervisor.start() }

        let stopResult = await stopping.value
        XCTAssertTrue(stopResult)
        _ = try await restarting.value
        XCTAssertEqual(launcher.launchCount, 2)
        guard case .ready = await supervisor.currentState else {
            XCTFail("replacement must remain ready after the prior stop completes")
            return
        }
        let observedIdentity = await supervisor.currentProcessIdentity()
        XCTAssertEqual(observedIdentity?.launcherProcessIdentifier, 101)
        _ = await supervisor.stopAndAttestExit()
    }

    func testUnattestedLaunchCleanupErrorsNeverRetry() async throws {
        for launchError in [
            ProcessLauncherError.processCleanupFailed,
            ProcessLauncherError.processGroupSetupFailed,
        ] {
            let launcher = ThrowingProcessLauncher(error: launchError)
            let supervisor = CopilotServiceSupervisor(
                launchSpec: Self.bundledSpec,
                launcher: launcher,
                sleep: { _ in }
            )

            do {
                _ = try await supervisor.start()
                XCTFail("unattested launcher cleanup must fail closed")
            } catch {
                XCTAssertEqual(
                    error as? ServiceSupervisorError,
                    .automaticRecoveryExhausted
                )
            }
            XCTAssertEqual(launcher.launchCount, 1)
            guard case .needsUserAction("launcher_cleanup_unattested") =
                await supervisor.currentState else {
                XCTFail("launcher cleanup uncertainty must require user action")
                return
            }
            let laterStop = await supervisor.stopAndAttestExit()
            XCTAssertFalse(laterStop)
        }
    }

    func testLauncherExitWithLiveServiceUsesGroupCleanupThenRecovers() async throws {
        let launcher = RecordingProcessLauncher(lines: [
            Self.readyLine(status: "final_validated", servicePID: 200),
            Self.readyLine(status: "final_validated", servicePID: 201),
        ])
        launcher.processController.registerService(200, launcherPID: 100)
        launcher.processController.registerService(201, launcherPID: 101)
        let supervisor = CopilotServiceSupervisor(
            launchSpec: Self.bundledSpec,
            launcher: launcher,
            processController: launcher.processController,
            terminationTimeout: .milliseconds(20),
            killTimeout: .milliseconds(20),
            sleep: { _ in }
        )
        _ = try await supervisor.start()

        launcher.simulateLauncherExit(100)
        let deadline = ContinuousClock.now.advanced(by: .seconds(1))
        while launcher.launchCount < 2 && ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(5))
        }

        XCTAssertEqual(launcher.launchCount, 2)
        XCTAssertFalse(launcher.processController.isAlive(200))
        guard case .ready = await supervisor.currentState else {
            XCTFail("a cleaned orphan must recover instead of requiring user action")
            return
        }
        _ = await supervisor.stopAndAttestExit()
    }

    func testBundledModeRejectsProvisionalRuntimeReadyLine() async throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        let executable = root.appendingPathComponent(
            "copilot-service/copilot-service",
            isDirectory: false
        )
        try FileManager.default.createDirectory(
            at: executable.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        try Data().write(to: executable)
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o755],
            ofItemAtPath: executable.path
        )
        defer { try? FileManager.default.removeItem(at: root) }
        let launcher = RecordingProcessLauncher(lines: [
            Self.readyLine(status: "provisional_unvalidated", servicePID: 200),
            Self.readyLine(status: "provisional_unvalidated", servicePID: 201),
            Self.readyLine(status: "provisional_unvalidated", servicePID: 202),
        ])
        for offset in 0..<3 {
            launcher.processController.registerService(
                Int32(200 + offset),
                launcherPID: Int32(100 + offset)
            )
        }
        let supervisor = CopilotServiceSupervisor(
            launchSpec: try ServiceLaunchSpec.bundled(resourcesRoot: root),
            launcher: launcher,
            processController: launcher.processController,
            sleep: { _ in }
        )

        do {
            _ = try await supervisor.start()
            XCTFail("bundled mode must reject a provisional runtime")
        } catch {
            XCTAssertEqual(
                error as? ServiceSupervisorError,
                .automaticRecoveryExhausted
            )
        }
        XCTAssertEqual(launcher.terminateCount, 3)
        for processID: Int32 in 100...102 {
            XCTAssertFalse(launcher.processController.isAlive(processID))
        }
        for processID: Int32 in 200...202 {
            XCTAssertFalse(launcher.processController.isAlive(processID))
        }
    }

#if DEBUG
    func testProcessIdentityCountsEveryLauncherInvocationIncludingReadyRetry() async throws {
        let sourceRoot = try Self.makeSourceRepository()
        defer { try? FileManager.default.removeItem(at: sourceRoot) }
        let launcher = RecordingProcessLauncher(lines: [
            Self.readyLine(status: "final_validated", servicePID: 100),
            Self.readyLine(status: "provisional_unvalidated", servicePID: 101),
        ])
        let supervisor = CopilotServiceSupervisor(
            launchSpec: try ServiceLaunchSpec.source(
                repositoryRoot: sourceRoot
            ),
            launcher: launcher,
            processController: launcher.processController,
            sleep: { _ in }
        )

        _ = try await supervisor.start()
        let observedIdentity = await supervisor.currentProcessIdentity()
        let identity = try XCTUnwrap(observedIdentity)

        XCTAssertEqual(identity.launchInvocationCount, 2)
        XCTAssertEqual(identity.processGeneration, 1)
        XCTAssertEqual(identity.processIdentifier, 101)
        XCTAssertEqual(identity.launcherProcessIdentifier, 101)
        await supervisor.stop()
    }

    func testSourceModeRejectsFinalRuntimeReadyLine() async throws {
        let sourceRoot = try Self.makeSourceRepository()
        defer { try? FileManager.default.removeItem(at: sourceRoot) }
        let launcher = RecordingProcessLauncher(lines: [
            Self.readyLine(status: "final_validated", servicePID: 100),
            Self.readyLine(status: "final_validated", servicePID: 101),
            Self.readyLine(status: "final_validated", servicePID: 102),
        ])
        let supervisor = CopilotServiceSupervisor(
            launchSpec: try ServiceLaunchSpec.source(
                repositoryRoot: sourceRoot
            ),
            launcher: launcher,
            processController: launcher.processController,
            sleep: { _ in }
        )

        do {
            _ = try await supervisor.start()
            XCTFail("source mode must reject a final runtime identity")
        } catch {
            XCTAssertEqual(
                error as? ServiceSupervisorError,
                .automaticRecoveryExhausted
            )
        }
        XCTAssertEqual(launcher.terminateCount, 3)
    }
#endif

    func testTimeoutTerminatesOrphanAndThirdFailureNeedsUserAction() async throws {
        let launcher = RecordingProcessLauncher(lines: [nil, nil, nil])
        let supervisor = CopilotServiceSupervisor(
            launchSpec: ServiceLaunchSpec(
                mode: .bundled,
                executable: URL(fileURLWithPath: "/tmp/fake-service"),
                arguments: [],
                resourceRoot: URL(fileURLWithPath: "/tmp"),
                environmentAllowlist: []
            ),
            launcher: launcher,
            processController: launcher.processController,
            readyTimeout: .milliseconds(1),
            sleep: { _ in }
        )
        for _ in 0..<3 {
            _ = try? await supervisor.start()
        }
        let state = await supervisor.currentState
        XCTAssertEqual(launcher.terminateCount, 3)
        guard case .needsUserAction = state else {
            XCTFail("third startup failure must require user action")
            return
        }
    }

    func testStopAttestsGracefulServiceExitWithoutKill() async throws {
        let launcher = RecordingProcessLauncher(
            lines: [Self.readyLine(status: "final_validated", servicePID: 100)],
            exitBehavior: .onTerminate
        )
        let supervisor = CopilotServiceSupervisor(
            launchSpec: ServiceLaunchSpec(
                mode: .bundled,
                executable: URL(fileURLWithPath: "/tmp/fake-service"),
                arguments: [],
                resourceRoot: URL(fileURLWithPath: "/tmp"),
                environmentAllowlist: []
            ),
            launcher: launcher,
            processController: launcher.processController,
            terminationTimeout: .milliseconds(10),
            killTimeout: .milliseconds(10)
        )
        _ = try await supervisor.start()

        let exited = await supervisor.stopAndAttestExit()
        XCTAssertTrue(exited)
        XCTAssertEqual(launcher.terminateCount, 1)
        XCTAssertEqual(launcher.killCount, 0)
    }

    func testStopKillsServiceThatIgnoresTerminateAndAttestsExit() async throws {
        let launcher = RecordingProcessLauncher(
            lines: [Self.readyLine(status: "final_validated", servicePID: 100)],
            exitBehavior: .onKill
        )
        let supervisor = CopilotServiceSupervisor(
            launchSpec: ServiceLaunchSpec(
                mode: .bundled,
                executable: URL(fileURLWithPath: "/tmp/fake-service"),
                arguments: [],
                resourceRoot: URL(fileURLWithPath: "/tmp"),
                environmentAllowlist: []
            ),
            launcher: launcher,
            processController: launcher.processController,
            terminationTimeout: .milliseconds(10),
            killTimeout: .milliseconds(10)
        )
        _ = try await supervisor.start()

        let exited = await supervisor.stopAndAttestExit()
        XCTAssertTrue(exited)
        XCTAssertEqual(launcher.terminateCount, 1)
        XCTAssertEqual(launcher.killCount, 1)
    }

    func testStopFailsClosedAndRemainsBoundedWhenServiceNeverExits() async throws {
        let launcher = RecordingProcessLauncher(
            lines: [Self.readyLine(status: "final_validated", servicePID: 100)],
            exitBehavior: .never
        )
        let supervisor = CopilotServiceSupervisor(
            launchSpec: ServiceLaunchSpec(
                mode: .bundled,
                executable: URL(fileURLWithPath: "/tmp/fake-service"),
                arguments: [],
                resourceRoot: URL(fileURLWithPath: "/tmp"),
                environmentAllowlist: []
            ),
            launcher: launcher,
            processController: launcher.processController,
            terminationTimeout: .milliseconds(10),
            killTimeout: .milliseconds(10)
        )
        _ = try await supervisor.start()
        let started = ContinuousClock.now

        let exited = await supervisor.stopAndAttestExit()
        XCTAssertFalse(exited)
        XCTAssertLessThan(started.duration(to: .now), .milliseconds(200))
        XCTAssertEqual(launcher.terminateCount, 1)
        XCTAssertEqual(launcher.killCount, 1)
        guard case .needsUserAction = await supervisor.currentState else {
            XCTFail("an unattested exit must remain visible")
            return
        }
    }

    func testReadyServicePIDMustBeLiveAndBelongToLauncher() async throws {
        let launcher = RecordingProcessLauncher(lines: [
            Self.readyLine(status: "final_validated", servicePID: 200),
            Self.readyLine(status: "final_validated", servicePID: 201),
            Self.readyLine(status: "final_validated", servicePID: 202),
        ])
        for processID: Int32 in 200...202 {
            launcher.processController.registerService(processID, launcherPID: 999)
        }
        let supervisor = CopilotServiceSupervisor(
            launchSpec: Self.bundledSpec,
            launcher: launcher,
            processController: launcher.processController,
            terminationTimeout: .milliseconds(10),
            killTimeout: .milliseconds(10),
            sleep: { _ in }
        )

        do {
            _ = try await supervisor.start()
            XCTFail("an unrelated ready PID must not be accepted")
        } catch {
            XCTAssertEqual(error as? ServiceSupervisorError, .automaticRecoveryExhausted)
        }
        XCTAssertEqual(launcher.terminateCount, 3)
        for processID: Int32 in 200...202 {
            XCTAssertTrue(launcher.processController.isAlive(processID))
        }
    }

    func testActualServicePIDIsReportedAndStoppedBeforeLauncher() async throws {
        let launcher = RecordingProcessLauncher(lines: [
            Self.readyLine(status: "final_validated", servicePID: 200),
        ])
        launcher.processController.registerService(200, launcherPID: 100)
        let supervisor = CopilotServiceSupervisor(
            launchSpec: Self.bundledSpec,
            launcher: launcher,
            processController: launcher.processController,
            terminationTimeout: .milliseconds(10),
            killTimeout: .milliseconds(10)
        )

        _ = try await supervisor.start()
        let observedIdentity = await supervisor.currentProcessIdentity()
        let identity = try XCTUnwrap(observedIdentity)
        XCTAssertEqual(identity.processIdentifier, 200)
        XCTAssertEqual(identity.launcherProcessIdentifier, 100)

        let exited = await supervisor.stopAndAttestExit()
        XCTAssertTrue(exited)
        XCTAssertEqual(
            launcher.processController.events,
            ["service_terminate:200", "launcher_terminate:100"]
        )
        XCTAssertFalse(launcher.processController.isAlive(200))
        XCTAssertFalse(launcher.processController.isAlive(100))
    }

    func testActualServiceAndLauncherHaveIndependentBoundedKillEscalation() async throws {
        let launcher = RecordingProcessLauncher(
            lines: [Self.readyLine(status: "final_validated", servicePID: 200)],
            exitBehavior: .onKill
        )
        launcher.processController.registerService(
            200,
            launcherPID: 100,
            exitBehavior: .onKill
        )
        let supervisor = CopilotServiceSupervisor(
            launchSpec: Self.bundledSpec,
            launcher: launcher,
            processController: launcher.processController,
            terminationTimeout: .milliseconds(10),
            killTimeout: .milliseconds(10)
        )

        _ = try await supervisor.start()
        let exited = await supervisor.stopAndAttestExit()
        XCTAssertTrue(exited)
        XCTAssertEqual(
            launcher.processController.events,
            [
                "service_terminate:200", "service_kill:200",
                "launcher_terminate:100", "launcher_kill:100",
            ]
        )
        XCTAssertFalse(launcher.processController.isAlive(200))
        XCTAssertFalse(launcher.processController.isAlive(100))
    }

    func testActualServiceExitFailureStillCleansLauncherAndFailsAttestation() async throws {
        let launcher = RecordingProcessLauncher(lines: [
            Self.readyLine(status: "final_validated", servicePID: 200),
        ])
        launcher.processController.registerService(
            200,
            launcherPID: 100,
            exitBehavior: .never
        )
        let supervisor = CopilotServiceSupervisor(
            launchSpec: Self.bundledSpec,
            launcher: launcher,
            processController: launcher.processController,
            terminationTimeout: .milliseconds(10),
            killTimeout: .milliseconds(10)
        )

        _ = try await supervisor.start()
        let started = ContinuousClock.now
        let exited = await supervisor.stopAndAttestExit()
        XCTAssertFalse(exited)
        XCTAssertLessThan(started.duration(to: .now), .milliseconds(200))
        XCTAssertTrue(launcher.processController.isAlive(200))
        XCTAssertFalse(launcher.processController.isAlive(100))
        XCTAssertEqual(launcher.terminateCount, 1)
        guard case .needsUserAction = await supervisor.currentState else {
            XCTFail("a surviving service child must remain visible")
            return
        }
    }

    private static let bundledSpec = ServiceLaunchSpec(
        mode: .bundled,
        executable: URL(fileURLWithPath: "/tmp/fake-service"),
        arguments: [],
        resourceRoot: URL(fileURLWithPath: "/tmp"),
        environmentAllowlist: []
    )

#if DEBUG
    private static func makeSourceRepository() throws -> URL {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        let python = root.appendingPathComponent("python-service/.venv/bin/python")
        let profile = root.appendingPathComponent("config/debug-runtime-profile.json")
        try FileManager.default.createDirectory(
            at: python.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        try FileManager.default.createDirectory(
            at: profile.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        guard FileManager.default.createFile(atPath: python.path, contents: Data()) else {
            throw CocoaError(.fileWriteUnknown)
        }
        try Data("{}".utf8).write(to: profile)
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o755],
            ofItemAtPath: python.path
        )
        return root
    }
#endif

    private static func readyLine(status: String, servicePID: Int32) -> String {
        #"{"type":"ready","port":43125,"protocol_version":1,"runtime_validation_status":"\#(status)","service_process_id":\#(servicePID)}"#
    }

}

private extension CopilotServiceSupervisor {
    func registeredStateStreamCountForTests() throws -> Int {
        let mirror = Mirror(reflecting: self)
        guard let storage = mirror.children.first(where: {
            $0.label == "continuations"
        })?.value else {
            throw CocoaError(.coderReadCorrupt)
        }
        return Mirror(reflecting: storage).children.count
    }
}

private final class RecordingProcessLauncher: ProcessLaunching, @unchecked Sendable {
    private let lock = NSLock()
    private var lines: [String?]
    private var recordedTerminateCount = 0
    private var recordedKillCount = 0
    private var nextProcessIdentifier: Int32 = 100
    private let exitBehavior: FakeExitBehavior
    private let readyDelay: Duration
    private let unreportedChildOffset: Int32?
    private var recordedLaunchCount = 0
    private var services: [Int32: FakeLaunchedService] = [:]
    let processController = FakeServiceProcessController()

    var terminateCount: Int {
        lock.withLock { recordedTerminateCount }
    }

    var killCount: Int {
        lock.withLock { recordedKillCount }
    }

    var launchCount: Int {
        lock.withLock { recordedLaunchCount }
    }

    init(
        lines: [String?],
        exitBehavior: FakeExitBehavior = .onTerminate,
        readyDelay: Duration = .zero,
        unreportedChildOffset: Int32? = nil
    ) {
        self.lines = lines
        self.exitBehavior = exitBehavior
        self.readyDelay = readyDelay
        self.unreportedChildOffset = unreportedChildOffset
    }
    func launch(
        spec: ServiceLaunchSpec,
        credential: inout ProviderCredential?
    ) throws -> any LaunchedService {
        let (line, processIdentifier): (String?, Int32) = lock.withLock {
            let line = lines.isEmpty ? nil : lines.removeFirst()
            let processIdentifier = nextProcessIdentifier
            nextProcessIdentifier += 1
            recordedLaunchCount += 1
            return (line, processIdentifier)
        }
        processController.registerLauncher(
            processIdentifier,
            exitBehavior: exitBehavior
        )
        if let unreportedChildOffset {
            processController.registerService(
                processIdentifier + unreportedChildOffset,
                launcherPID: processIdentifier,
                exitBehavior: .onTerminate
            )
        }
        let service = FakeLaunchedService(
            processIdentifier: processIdentifier,
            line: line,
            readyDelay: readyDelay,
            exitBehavior: exitBehavior,
            isProcessGroupAlive: { [weak self] in
                self?.processController.isProcessGroupAlive(processIdentifier) ?? false
            },
            onTerminate: { [weak self] in
                self?.recordTerminate(processIdentifier)
            },
            onKill: { [weak self] in
                self?.recordKill(processIdentifier)
            }
        )
        lock.withLock { services[processIdentifier] = service }
        return service
    }

    func simulateLauncherExit(_ processIdentifier: Int32) {
        processController.simulateLauncherExit(processIdentifier)
        let service = lock.withLock { services[processIdentifier] }
        service?.simulateExit(status: 0)
    }

    private func recordTerminate(_ processIdentifier: Int32) {
        lock.withLock { recordedTerminateCount += 1 }
        processController.processGroupTerminate(processIdentifier)
    }

    private func recordKill(_ processIdentifier: Int32) {
        lock.withLock { recordedKillCount += 1 }
        processController.processGroupKill(processIdentifier)
    }
}

private final class ThrowingProcessLauncher: ProcessLaunching, @unchecked Sendable {
    private let lock = NSLock()
    private let error: ProcessLauncherError
    private var recordedLaunchCount = 0

    var launchCount: Int {
        lock.withLock { recordedLaunchCount }
    }

    init(error: ProcessLauncherError) {
        self.error = error
    }

    func launch(
        spec: ServiceLaunchSpec,
        credential: inout ProviderCredential?
    ) throws -> any LaunchedService {
        lock.withLock { recordedLaunchCount += 1 }
        throw error
    }
}

private enum FakeExitBehavior: Sendable {
    case onTerminate
    case onKill
    case never
}

private final class FakeServiceProcessController: ServiceProcessControlling,
    @unchecked Sendable {
    private let lock = NSLock()
    private var alive: Set<Int32> = []
    private var parents: [Int32: Int32] = [:]
    private var processGroups: [Int32: Int32] = [:]
    private var exitBehaviors: [Int32: FakeExitBehavior] = [:]
    private var recordedEvents: [String] = []
    private var recordedIsAliveQueryCount = 0
    private var recordedProcessGroupQueryCount = 0

    var events: [String] {
        lock.withLock { recordedEvents }
    }

    var isAliveQueryCount: Int {
        lock.withLock { recordedIsAliveQueryCount }
    }

    var processGroupQueryCount: Int {
        lock.withLock { recordedProcessGroupQueryCount }
    }

    func registerLauncher(_ processID: Int32, exitBehavior: FakeExitBehavior) {
        lock.withLock {
            alive.insert(processID)
            processGroups[processID] = processID
            exitBehaviors[processID] = exitBehavior
        }
    }

    func registerService(
        _ processID: Int32,
        launcherPID: Int32,
        exitBehavior: FakeExitBehavior = .onTerminate
    ) {
        lock.withLock {
            alive.insert(processID)
            parents[processID] = launcherPID
            processGroups[processID] = processGroups[launcherPID] ?? launcherPID
            exitBehaviors[processID] = exitBehavior
        }
    }

    func isLiveSameProcessOrDescendant(
        _ processIdentifier: Int32,
        of launcherProcessIdentifier: Int32
    ) -> Bool {
        lock.withLock {
            guard alive.contains(processIdentifier),
                  alive.contains(launcherProcessIdentifier) else { return false }
            var candidate = processIdentifier
            var visited: Set<Int32> = []
            while visited.insert(candidate).inserted {
                if candidate == launcherProcessIdentifier { return true }
                guard let parent = parents[candidate] else { return false }
                candidate = parent
            }
            return false
        }
    }

    func isAlive(_ processIdentifier: Int32) -> Bool {
        lock.withLock {
            recordedIsAliveQueryCount += 1
            return alive.contains(processIdentifier)
        }
    }

    func terminate(_ processIdentifier: Int32) -> Bool {
        signal(processIdentifier, kind: "service_terminate", exitsOn: .onTerminate)
    }

    func kill(_ processIdentifier: Int32) -> Bool {
        signal(processIdentifier, kind: "service_kill", exitsOn: .onKill)
    }

    func launcherTerminate(_ processIdentifier: Int32) {
        _ = signal(
            processIdentifier,
            kind: "launcher_terminate",
            exitsOn: .onTerminate
        )
    }

    func launcherKill(_ processIdentifier: Int32) {
        _ = signal(
            processIdentifier,
            kind: "launcher_kill",
            exitsOn: .onKill
        )
    }

    func isProcessGroupAlive(_ processGroupIdentifier: Int32) -> Bool {
        lock.withLock {
            recordedProcessGroupQueryCount += 1
            return alive.contains { processGroups[$0] == processGroupIdentifier }
        }
    }

    func processGroupTerminate(_ processGroupIdentifier: Int32) {
        signalGroup(
            processGroupIdentifier,
            launcherKind: "launcher_terminate",
            serviceKind: "service_terminate",
            exitsOn: .onTerminate
        )
    }

    func processGroupKill(_ processGroupIdentifier: Int32) {
        signalGroup(
            processGroupIdentifier,
            launcherKind: "launcher_kill",
            serviceKind: "service_kill",
            exitsOn: .onKill
        )
    }

    func simulateLauncherExit(_ processIdentifier: Int32) {
        lock.withLock {
            recordedEvents.append("launcher_exit:\(processIdentifier)")
            alive.remove(processIdentifier)
        }
    }

    private func signalGroup(
        _ processGroupIdentifier: Int32,
        launcherKind: String,
        serviceKind: String,
        exitsOn: FakeExitBehavior
    ) {
        lock.withLock {
            let members = alive
                .filter { processGroups[$0] == processGroupIdentifier }
                .sorted { lhs, rhs in
                    if lhs == processGroupIdentifier { return false }
                    if rhs == processGroupIdentifier { return true }
                    return lhs < rhs
                }
            for processIdentifier in members {
                let kind = processIdentifier == processGroupIdentifier
                    ? launcherKind
                    : serviceKind
                recordedEvents.append("\(kind):\(processIdentifier)")
                if exitBehaviors[processIdentifier] == exitsOn {
                    alive.remove(processIdentifier)
                }
            }
        }
    }

    private func signal(
        _ processIdentifier: Int32,
        kind: String,
        exitsOn: FakeExitBehavior
    ) -> Bool {
        lock.withLock {
            guard alive.contains(processIdentifier) else { return false }
            recordedEvents.append("\(kind):\(processIdentifier)")
            if exitBehaviors[processIdentifier] == exitsOn {
                alive.remove(processIdentifier)
            }
            return true
        }
    }
}

private final class FakeLaunchedService: LaunchedService, @unchecked Sendable {
    let sessionToken = Data(repeating: 7, count: 32)
    let processIdentifier: Int32
    var processGroupIdentifier: Int32 { processIdentifier }
    private let line: String?
    private let readyDelay: Duration
    private let onTerminate: @Sendable () -> Void
    private let onKill: @Sendable () -> Void
    private let processGroupAlive: @Sendable () -> Bool
    private let exitBehavior: FakeExitBehavior
    private let exitLatch = FakeExitLatch()
    init(
        processIdentifier: Int32,
        line: String?,
        readyDelay: Duration,
        exitBehavior: FakeExitBehavior,
        isProcessGroupAlive: @escaping @Sendable () -> Bool,
        onTerminate: @escaping @Sendable () -> Void,
        onKill: @escaping @Sendable () -> Void
    ) {
        self.processIdentifier = processIdentifier
        self.line = line
        self.readyDelay = readyDelay
        self.exitBehavior = exitBehavior
        processGroupAlive = isProcessGroupAlive
        self.onTerminate = onTerminate
        self.onKill = onKill
    }
    func readReadyLine(maxBytes: Int) async throws -> String {
        if readyDelay > .zero {
            try await Task.sleep(for: readyDelay)
        }
        guard let line else {
            try await Task.sleep(for: .seconds(60))
            throw ProcessLauncherError.readyStreamClosed
        }
        return line
    }
    func waitForExit() async -> Int32 { await exitLatch.wait() }
    func isProcessGroupAlive() -> Bool { processGroupAlive() }
    func terminate() {
        onTerminate()
        if exitBehavior == .onTerminate {
            Task { await exitLatch.signal(status: 0) }
        }
    }
    func kill() {
        onKill()
        if exitBehavior == .onKill {
            Task { await exitLatch.signal(status: 9) }
        }
    }

    func simulateExit(status: Int32) {
        Task { await exitLatch.signal(status: status) }
    }
}

private actor FakeExitLatch {
    private var status: Int32?
    private var waiters: [CheckedContinuation<Int32, Never>] = []

    func wait() async -> Int32 {
        if let status { return status }
        return await withCheckedContinuation { waiters.append($0) }
    }

    func signal(status: Int32) {
        guard self.status == nil else { return }
        self.status = status
        let pending = waiters
        waiters.removeAll()
        for waiter in pending { waiter.resume(returning: status) }
    }
}
