import XCTest
@testable import CopilotSupervisor

final class ReadyLineParserTests: XCTestCase {
    func testReadyParserRejectsDiagnosticsExtraFieldsAndTrailingContent() throws {
        let valid = #"{"type":"ready","port":43125,"protocol_version":1,"runtime_validation_status":"provisional_unvalidated","service_process_id":321}"#
        let parsed = try ReadyLineParser.parse(valid)
        XCTAssertEqual(parsed.port, 43_125)
        XCTAssertEqual(parsed.runtimeValidationStatus, .provisionalUnvalidated)
        XCTAssertEqual(parsed.serviceProcessIdentifier, 321)
        XCTAssertThrowsError(try ReadyLineParser.parse("debug: starting"))
        XCTAssertThrowsError(try ReadyLineParser.parse(valid + " trailing"))
        XCTAssertThrowsError(try ReadyLineParser.parse(
            #"{"type":"ready","port":43125,"protocol_version":1,"runtime_validation_status":"provisional_unvalidated","service_process_id":321,"secret":"x"}"#
        ))
        XCTAssertThrowsError(try ReadyLineParser.parse(
            #"{"type":"ready","port":43125,"protocol_version":1,"runtime_validation_status":"unknown","service_process_id":321}"#
        ))
    }

    func testReadyParserRequiresPositiveServiceProcessIdentifier() throws {
        XCTAssertThrowsError(try ReadyLineParser.parse(
            #"{"type":"ready","port":43125,"protocol_version":1,"runtime_validation_status":"provisional_unvalidated"}"#
        ))
        XCTAssertThrowsError(try ReadyLineParser.parse(
            #"{"type":"ready","port":43125,"protocol_version":1,"runtime_validation_status":"provisional_unvalidated","service_process_id":0}"#
        ))
        XCTAssertThrowsError(try ReadyLineParser.parse(
            #"{"type":"ready","port":43125,"protocol_version":1,"runtime_validation_status":"provisional_unvalidated","service_process_id":-1}"#
        ))
    }
}
