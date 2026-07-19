import XCTest

@MainActor
final class MeetingCopilotUITests: XCTestCase {
    func testCompactAndExpandedStatesAreAccessible() {
        let app = launch(state: "long-zh")
        XCTAssertTrue(app.groups["suggestion-overlay"].waitForExistence(timeout: 5))
        let showDetails = app.buttons["Show suggestion details"]
        let hideDetails = app.buttons["Hide suggestion details"]
        let detailsScroll = app.scrollViews["suggestion-details-scroll"]
        XCTAssertTrue(showDetails.waitForExistence(timeout: 2))
        XCTAssertFalse(hideDetails.exists)
        XCTAssertFalse(detailsScroll.exists)

        showDetails.click()

        XCTAssertTrue(app.groups["suggestion-details"].waitForExistence(timeout: 2))
        XCTAssertTrue(detailsScroll.waitForExistence(timeout: 2))
        XCTAssertTrue(hideDetails.waitForExistence(timeout: 2))
        XCTAssertTrue(showDetails.waitForNonExistence(timeout: 2))

        hideDetails.click()

        XCTAssertTrue(detailsScroll.waitForNonExistence(timeout: 2))
        XCTAssertTrue(showDetails.waitForExistence(timeout: 2))
        XCTAssertTrue(hideDetails.waitForNonExistence(timeout: 2))
    }

    func testLongChineseAndEnglishDraftsWrapWithoutHidingDetailsButton() {
        for state in ["long-zh", "long-en"] {
            let app = launch(state: state)
            XCTAssertTrue(app.buttons["Show suggestion details"].waitForExistence(timeout: 5))
            app.terminate()
        }
    }

    func testNoEvidenceAndDegradedStatesStayVisible() {
        let noEvidence = launch(state: "no-evidence")
        XCTAssertTrue(noEvidence.staticTexts["No knowledge evidence"].waitForExistence(timeout: 5))
        noEvidence.terminate()

        let degraded = launch(state: "degraded", expanded: true)
        XCTAssertTrue(degraded.staticTexts["DEGRADED"].waitForExistence(timeout: 5))
        XCTAssertTrue(degraded.staticTexts["llm_timeout"].waitForExistence(timeout: 2))
    }

    func testRecoveryAndPermissionErrorsHaveKeyboardAccessibleControls() {
        let recovery = launch(state: "recovery", expanded: true)
        XCTAssertTrue(recovery.staticTexts["service_recovering"].waitForExistence(timeout: 5))
        recovery.terminate()

        let permission = launch(state: "permission", expanded: true)
        XCTAssertTrue(permission.staticTexts["audio_capture_permission_required"].waitForExistence(timeout: 5))
        XCTAssertTrue(permission.buttons["Hide suggestion details"].exists)
    }

    private func launch(state: String, expanded: Bool = false) -> XCUIApplication {
        let app = XCUIApplication()
        app.launchArguments = ["--ui-state", state]
        if expanded { app.launchArguments.append("--ui-expanded") }
        app.launch()
        return app
    }
}
