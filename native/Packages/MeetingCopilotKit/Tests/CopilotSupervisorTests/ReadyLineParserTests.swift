import XCTest
@testable import CopilotSupervisor

final class ReadyLineParserTests: XCTestCase {
    func testReadyParserRejectsDiagnosticsExtraFieldsAndTrailingContent() throws {
        let valid = #"{"type":"ready","port":43125,"protocol_version":1,"runtime_validation_status":"provisional_unvalidated"}"#
        let parsed = try ReadyLineParser.parse(valid)
        XCTAssertEqual(parsed.port, 43_125)
        XCTAssertEqual(parsed.runtimeValidationStatus, .provisionalUnvalidated)
        XCTAssertThrowsError(try ReadyLineParser.parse("debug: starting"))
        XCTAssertThrowsError(try ReadyLineParser.parse(valid + " trailing"))
        XCTAssertThrowsError(try ReadyLineParser.parse(
            #"{"type":"ready","port":43125,"protocol_version":1,"runtime_validation_status":"provisional_unvalidated","secret":"x"}"#
        ))
        XCTAssertThrowsError(try ReadyLineParser.parse(
            #"{"type":"ready","port":43125,"protocol_version":1,"runtime_validation_status":"unknown"}"#
        ))
    }
}
