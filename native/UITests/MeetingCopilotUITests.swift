import XCTest

@MainActor
final class MeetingCopilotUITests: XCTestCase {
    func testCompactAndExpandedStatesAreAccessible() {
        let app = launch(state: "long-zh")
        XCTAssertTrue(app.groups["suggestion-overlay"].waitForExistence(timeout: 5))
        let showDetails = app.buttons["Show suggestion details"]
        let hideDetails = app.buttons["Hide suggestion details"]
        let detailsScroll = app.scrollViews["suggestion-details-scroll"]
        let detailToggles = app.buttons.matching(identifier: "suggestion-details-toggle")
        XCTAssertTrue(showDetails.waitForExistence(timeout: 2))
        XCTAssertEqual(detailToggles.count, 1)
        XCTAssertTrue(detailToggles.firstMatch.isHittable)
        XCTAssertFalse(hideDetails.exists)
        XCTAssertFalse(detailsScroll.exists)

        showDetails.click()

        XCTAssertTrue(app.groups["suggestion-details"].waitForExistence(timeout: 2))
        XCTAssertTrue(detailsScroll.waitForExistence(timeout: 2))
        XCTAssertTrue(hideDetails.waitForExistence(timeout: 2))
        XCTAssertEqual(detailToggles.count, 1)
        XCTAssertTrue(detailToggles.firstMatch.isHittable)
        XCTAssertTrue(showDetails.waitForNonExistence(timeout: 2))

        hideDetails.click()

        XCTAssertTrue(detailsScroll.waitForNonExistence(timeout: 2))
        XCTAssertTrue(showDetails.waitForExistence(timeout: 2))
        XCTAssertTrue(hideDetails.waitForNonExistence(timeout: 2))
    }

    func testLongExpandedDetailsScrollWhileCompactControlsRemainHittable() {
        let app = launch(state: "scroll-overflow", expanded: true)
        let scroll = app.scrollViews["suggestion-details-scroll"]
        let collapse = app.buttons["Hide suggestion details"]
        let bottomMarker = app.staticTexts["Overflow transcript marker 20"]

        XCTAssertTrue(scroll.waitForExistence(timeout: 5))
        XCTAssertTrue(collapse.waitForExistence(timeout: 2))
        XCTAssertTrue(collapse.isHittable)
        XCTAssertTrue(bottomMarker.waitForExistence(timeout: 2))
        let before = bottomMarker.frame.minY
        scroll.swipeUp()
        XCTAssertLessThan(bottomMarker.frame.minY, before)
        XCTAssertTrue(collapse.isHittable)
    }

    func testLongChineseAndEnglishDraftsWrapWithoutHidingDetailsButton() {
        for state in ["long-zh", "long-en"] {
            let app = launch(state: state)
            let overlay = app.groups["suggestion-overlay"]
            let answerScroll = app.scrollViews["compact-answer-scroll"]
            let answer = app.staticTexts["compact-answer-text-0"]
            let details = app.buttons["Show suggestion details"]

            XCTAssertTrue(overlay.waitForExistence(timeout: 5))
            XCTAssertTrue(answerScroll.waitForExistence(timeout: 2))
            XCTAssertTrue(answer.waitForExistence(timeout: 2))
            XCTAssertGreaterThanOrEqual(answerScroll.frame.height, 54)
            XCTAssertLessThanOrEqual(answerScroll.frame.height, 82)
            XCTAssertTrue(details.waitForExistence(timeout: 2))
            XCTAssertTrue(details.isHittable)
            XCTAssertTrue(overlay.frame.contains(details.frame))

            let before = answer.frame.minY
            answerScroll.swipeUp()
            XCTAssertLessThan(answer.frame.minY, before)
            app.terminate()
        }
    }

    func testExpandedDetailsShowTheCompleteAnswerAtTheTop() {
        let app = launch(state: "compact-overflow", expanded: true)
        defer { app.terminate() }
        let detailsScroll = app.scrollViews["suggestion-details-scroll"]
        let answerSection = app.staticTexts["expanded-answer-section"]
        let answer = app.staticTexts["expanded-answer-text"]

        XCTAssertTrue(detailsScroll.waitForExistence(timeout: 5))
        XCTAssertTrue(answerSection.waitForExistence(timeout: 2))
        XCTAssertTrue(answer.waitForExistence(timeout: 2))
        let renderedAnswer = "\(answer.label)\n\(String(describing: answer.value))"
        XCTAssertTrue(
            renderedAnswer.contains("First, freeze the shared terminology"),
            renderedAnswer
        )
        XCTAssertTrue(renderedAnswer.contains("final go-or-no-go checkpoint"), renderedAnswer)
        XCTAssertLessThan(answer.frame.minY, app.staticTexts["KNOWLEDGE"].frame.minY)
    }

    func testCompactOverflowKeepsActiveControlsHittableInsideOverlay() {
        let app = launch(state: "compact-overflow")
        let overlay = app.groups["suggestion-overlay"]
        XCTAssertTrue(overlay.waitForExistence(timeout: 5))
        XCTAssertLessThanOrEqual(overlay.frame.height, 260)

        let controls = [
            app.buttons["suggestion-details-toggle"],
            app.buttons["Pause"],
            app.buttons["Draft now"],
            app.buttons["End"],
        ]
        for control in controls {
            XCTAssertTrue(control.waitForExistence(timeout: 2))
            XCTAssertTrue(control.isHittable)
            XCTAssertTrue(
                overlay.frame.contains(control.frame),
                "\(control.identifier) frame \(control.frame) is outside overlay \(overlay.frame)"
            )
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

    func testStartingShowsOnlyDisabledStartingControl() {
        let app = launch(state: "starting")
        let starting = app.buttons["Starting"]

        XCTAssertTrue(starting.waitForExistence(timeout: 5))
        XCTAssertFalse(starting.isEnabled)
        XCTAssertFalse(app.buttons["Pause"].exists)
        XCTAssertFalse(app.buttons["Draft now"].exists)
        XCTAssertFalse(app.buttons["End"].exists)
        XCTAssertFalse(app.buttons["Start"].exists)
    }

    private func launch(state: String, expanded: Bool = false) -> XCUIApplication {
        let app = XCUIApplication()
        app.launchArguments = ["--ui-state", state]
        if expanded { app.launchArguments.append("--ui-expanded") }
        app.launch()
        return app
    }
}
