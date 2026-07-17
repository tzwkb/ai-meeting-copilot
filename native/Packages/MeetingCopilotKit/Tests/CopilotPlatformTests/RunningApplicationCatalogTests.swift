@testable import CopilotFeature
@testable import CopilotPlatform
import XCTest

@MainActor
final class RunningApplicationCatalogTests: XCTestCase {
    func testCandidatesFilterSelfAndInvalidApplicationsAndSortDuplicateNamesDeterministically() {
        let candidates = RunningApplicationCatalog.candidates(
            from: [
                .init(pid: 12, bundleIdentifier: "com.example.zoom.beta", displayName: "Zoom", isRegular: true, isTerminated: false),
                .init(pid: 11, bundleIdentifier: "com.example.zoom", displayName: "Zoom", isRegular: true, isTerminated: false),
                .init(pid: 8, bundleIdentifier: "com.example.alpha", displayName: "alpha", isRegular: true, isTerminated: false),
                .init(pid: 9, bundleIdentifier: "com.tzwkb.meetingcopilot", displayName: "AI Meeting Copilot", isRegular: true, isTerminated: false),
                .init(pid: 10, bundleIdentifier: "com.example.terminated", displayName: "Ended", isRegular: true, isTerminated: true),
                .init(pid: 0, bundleIdentifier: "com.example.invalid", displayName: "Invalid", isRegular: true, isTerminated: false),
                .init(pid: 13, bundleIdentifier: "", displayName: "No bundle", isRegular: true, isTerminated: false),
                .init(pid: 14, bundleIdentifier: "com.example.no-name", displayName: "", isRegular: true, isTerminated: false),
                .init(pid: 15, bundleIdentifier: "com.example.agent", displayName: "Agent", isRegular: false, isTerminated: false),
            ],
            selfPID: 9,
            selfBundleIdentifier: "com.tzwkb.meetingcopilot"
        )

        XCTAssertEqual(candidates, [
            .init(pid: 8, bundleIdentifier: "com.example.alpha", displayName: "alpha"),
            .init(pid: 11, bundleIdentifier: "com.example.zoom", displayName: "Zoom"),
            .init(pid: 12, bundleIdentifier: "com.example.zoom.beta", displayName: "Zoom"),
        ])
    }

    func testSelectedApplicationValidationRejectsVanishedPIDWithoutAllSystemFallback() throws {
        let application = SelectedApplication(pid: 410, bundleIdentifier: "us.zoom.xos", displayName: "Zoom")
        let validator = SelectedApplicationValidator(lookup: StubApplicationLookup(values: [:]))

        XCTAssertThrowsError(try validator.validate(application)) {
            XCTAssertEqual($0 as? SelectedApplicationValidationError, .processNotFound)
        }
    }

    func testSelectedApplicationValidationRejectsPIDReusedByDifferentBundle() throws {
        let application = SelectedApplication(pid: 410, bundleIdentifier: "us.zoom.xos", displayName: "Zoom")
        let validator = SelectedApplicationValidator(
            lookup: StubApplicationLookup(values: [410: "com.example.reused"])
        )

        XCTAssertThrowsError(try validator.validate(application)) {
            XCTAssertEqual(
                $0 as? SelectedApplicationValidationError,
                .bundleIdentifierMismatch(expected: "us.zoom.xos", actual: "com.example.reused")
            )
        }
    }
}

private final class StubApplicationLookup: RunningApplicationLookingUp {
    let values: [Int32: String]

    init(values: [Int32: String]) {
        self.values = values
    }

    func bundleIdentifier(forPID pid: Int32) -> String? {
        values[pid]
    }
}
