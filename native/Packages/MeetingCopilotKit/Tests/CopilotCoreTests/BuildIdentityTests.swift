import XCTest
@testable import CopilotCore

final class BuildIdentityTests: XCTestCase {
    func testProtocolVersionIsOne() {
        XCTAssertEqual(BuildIdentity.protocolVersion, 1)
    }
}
