import CoreAudio
import Darwin
import XCTest
@testable import CopilotAudio

final class AudioProcessResolverTests: XCTestCase {
    func testPIDIsTranslatedToProcessObjectBeforeTapPlanning() throws {
        let query = RecordingProcessQuery(results: [42: .success(9_001)])
        let resolver = HALAudioProcessResolver(query: query)
        let planner = AudioTapDescriptionPlanner(
            resolver: resolver,
            liveness: StubLiveness(alive: [42]),
            currentPID: 7
        )

        let plan = try planner.plan(for: .processes([42]))
        let tapDescription = CoreAudioHAL.makeTapDescription(for: plan)
        XCTAssertEqual(plan, .processes([9_001]))
        XCTAssertEqual(tapDescription.processes, [9_001])
        XCTAssertEqual(query.queriedPIDs, [42])
        XCTAssertNotEqual(tapDescription.processes, [42])
    }

    func testDuplicatePIDIsQueriedOnce() throws {
        let query = RecordingProcessQuery(results: [42: .success(9_001)])
        let resolver = HALAudioProcessResolver(query: query)
        _ = try resolver.resolve(Set([42, 42]))
        XCTAssertEqual(query.queriedPIDs, [42])
    }

    func testUnknownObjectIsUnresolved() throws {
        let query = RecordingProcessQuery(results: [42: .success(kAudioObjectUnknown)])
        let resolution = try HALAudioProcessResolver(query: query).resolve([42])
        XCTAssertEqual(resolution.objectIDs, [])
        XCTAssertEqual(resolution.unresolvedPIDs, [42])
    }

    func testHALErrorIsPropagated() {
        let query = RecordingProcessQuery(results: [42: .failure(TestError.hal)])
        XCTAssertThrowsError(try HALAudioProcessResolver(query: query).resolve([42])) {
            XCTAssertEqual($0 as? TestError, .hal)
        }
    }

    func testProcessExitingDuringResolutionIsReportedUnresolvedInSelectedMode() {
        let query = RecordingProcessQuery(results: [42: .success(kAudioObjectUnknown)])
        let planner = AudioTapDescriptionPlanner(
            resolver: HALAudioProcessResolver(query: query),
            liveness: StubLiveness(alive: []),
            currentPID: 7
        )
        XCTAssertThrowsError(try planner.plan(for: .processes([42]))) {
            XCTAssertEqual($0 as? AudioProcessResolutionError, .unresolvedPIDs([42]))
        }
    }

    func testSelectedModeFailsIfAnyPIDIsUnresolved() {
        let query = RecordingProcessQuery(results: [
            41: .success(9_001),
            42: .success(kAudioObjectUnknown),
        ])
        let planner = AudioTapDescriptionPlanner(
            resolver: HALAudioProcessResolver(query: query),
            liveness: StubLiveness(alive: [41, 42]),
            currentPID: 7
        )
        XCTAssertThrowsError(try planner.plan(for: .processes([41, 42]))) {
            XCTAssertEqual($0 as? AudioProcessResolutionError, .unresolvedPIDs([42]))
        }
    }

    func testAllSystemExcludesCurrentProcessAndIgnoresVanishedExclusion() throws {
        let query = RecordingProcessQuery(results: [
            7: .success(7_007),
            42: .success(kAudioObjectUnknown),
        ])
        let planner = AudioTapDescriptionPlanner(
            resolver: HALAudioProcessResolver(query: query),
            liveness: StubLiveness(alive: [7]),
            currentPID: 7
        )
        XCTAssertEqual(
            try planner.plan(for: .allSystem(excluding: [42])),
            .allSystem(excluding: [7_007])
        )
    }

    func testAllSystemDoesNotIgnoreAliveUnresolvedExclusion() {
        let query = RecordingProcessQuery(results: [
            7: .success(7_007),
            42: .success(kAudioObjectUnknown),
        ])
        let planner = AudioTapDescriptionPlanner(
            resolver: HALAudioProcessResolver(query: query),
            liveness: StubLiveness(alive: [7, 42]),
            currentPID: 7
        )
        XCTAssertThrowsError(try planner.plan(for: .allSystem(excluding: [42]))) {
            XCTAssertEqual($0 as? AudioProcessResolutionError, .unresolvedPIDs([42]))
        }
    }
}

private enum TestError: Error, Equatable {
    case hal
}

private final class RecordingProcessQuery: AudioProcessObjectQuerying, @unchecked Sendable {
    let results: [pid_t: Result<AudioObjectID, Error>]
    var queriedPIDs: [pid_t] = []

    init(results: [pid_t: Result<AudioObjectID, Error>]) {
        self.results = results
    }

    func processObjectID(for pid: pid_t) throws -> AudioObjectID {
        queriedPIDs.append(pid)
        return try results[pid, default: .success(kAudioObjectUnknown)].get()
    }
}

private struct StubLiveness: ProcessLivenessChecking {
    let alive: Set<pid_t>

    func isAlive(_ pid: pid_t) -> Bool {
        alive.contains(pid)
    }
}
