import XCTest
@testable import CopilotSupervisor

final class RestartPolicyTests: XCTestCase {
    func testThirdFailureInsideSixtySecondsRequiresUserAction() {
        var policy = RestartPolicy()
        XCTAssertEqual(policy.recordFailure(at: 0), .restart(after: .milliseconds(250)))
        XCTAssertEqual(policy.recordFailure(at: 1), .restart(after: .milliseconds(500)))
        XCTAssertEqual(policy.recordFailure(at: 2), .stopAndRequireUser)
    }

    func testStableSixtySecondsResetsFailureWindow() {
        var policy = RestartPolicy()
        _ = policy.recordFailure(at: 0)
        _ = policy.recordFailure(at: 1)
        policy.recordStable(at: 61)
        XCTAssertEqual(policy.recordFailure(at: 62), .restart(after: .milliseconds(250)))
    }
}
