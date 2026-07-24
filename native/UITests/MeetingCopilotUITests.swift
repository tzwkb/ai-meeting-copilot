import XCTest

@MainActor
final class MeetingCopilotUITests: XCTestCase {
    func testOverlayUsesOneFixedCardWithoutDetailsToggle() {
        let app = launch(state: "long-zh")
        XCTAssertTrue(app.groups["suggestion-overlay"].waitForExistence(timeout: 5))
        XCTAssertTrue(
            app.descendants(matching: .any)["answer-language-menu"]
                .waitForExistence(timeout: 2)
        )
        XCTAssertTrue(app.scrollViews["compact-answer-scroll"].waitForExistence(timeout: 2))
        XCTAssertFalse(app.buttons["suggestion-details-toggle"].exists)
        XCTAssertFalse(app.scrollViews["suggestion-details-scroll"].exists)
        XCTAssertFalse(app.staticTexts["Evidence & context"].exists)
    }

    func testLongConversationHistoryScrollsWhileControlsRemainHittable() {
        let app = launch(state: "conversation-history")
        let scroll = app.scrollViews["compact-answer-scroll"]

        XCTAssertTrue(scroll.waitForExistence(timeout: 5))
        XCTAssertTrue(app.buttons["Pause"].isHittable)
        XCTAssertTrue(app.buttons["End"].isHittable)
        scroll.swipeUp()
        XCTAssertTrue(app.buttons["Pause"].isHittable)
        XCTAssertTrue(app.buttons["End"].isHittable)
    }

    func testLongChineseAndEnglishDraftsWrapInsideTheFixedHistoryArea() {
        let fixtures = [
            ("long-zh", "本季度先冻结跨产品共享术语"),
            ("long-en", "We will first freeze the terminology shared across products"),
        ]
        for (state, expectedPrefix) in fixtures {
            let app = launch(state: state)
            let overlay = app.groups["suggestion-overlay"]
            let answerScroll = app.scrollViews["compact-answer-scroll"]
            let answer = app.descendants(matching: .any)["compact-live-answer-0"]

            XCTAssertTrue(overlay.waitForExistence(timeout: 5))
            XCTAssertTrue(answerScroll.waitForExistence(timeout: 2))
            XCTAssertTrue(answer.waitForExistence(timeout: 2))
            XCTAssertGreaterThanOrEqual(answerScroll.frame.height, 96)
            XCTAssertLessThanOrEqual(answerScroll.frame.height, 116)
            XCTAssertFalse(app.buttons["suggestion-details-toggle"].exists)
            XCTAssertGreaterThan(answer.frame.height, 40)
            XCTAssertLessThanOrEqual(answer.frame.width, answerScroll.frame.width + 1)
            XCTAssertTrue(
                answer.label.hasPrefix(expectedPrefix),
                "\(state) answer has an unexpected label: \(answer.label)"
            )
            app.terminate()
        }
    }

    func testCompactHistoryShowsTheCompleteAnswer() {
        let app = launch(state: "compact-overflow")
        defer { app.terminate() }
        let answerScroll = app.scrollViews["compact-answer-scroll"]
        let first = app.descendants(matching: .any)["compact-live-answer-0"]
        let last = app.descendants(matching: .any)["compact-live-answer-2"]

        XCTAssertTrue(answerScroll.waitForExistence(timeout: 5))
        XCTAssertTrue(first.waitForExistence(timeout: 2))
        XCTAssertTrue(last.waitForExistence(timeout: 2))
        XCTAssertTrue(
            first.label.contains("First, freeze the shared terminology"),
            "unexpected first answer label: \(first.label)"
        )
        XCTAssertTrue(
            last.label.contains("owner-by-owner action list"),
            "unexpected last answer label: \(last.label)"
        )
    }

    func testCompactOverflowKeepsActiveControlsHittableInsideOverlay() {
        let app = launch(state: "compact-overflow")
        let overlay = app.groups["suggestion-overlay"]
        XCTAssertTrue(overlay.waitForExistence(timeout: 5))
        XCTAssertLessThanOrEqual(overlay.frame.height, 260)
        XCTAssertTrue(
            app.descendants(matching: .any)["compact-live-answer-2"]
                .waitForExistence(timeout: 2),
            "the compact scroll must retain every answer paragraph"
        )

        let controls = [
            app.buttons["Pause"],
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
        XCTAssertFalse(app.buttons["Regenerate"].exists)
    }

    func testNoEvidenceWarningDoesNotOccupyTheMeetingOverlay() {
        let activeEmpty = launch(state: "active-empty")
        XCTAssertTrue(activeEmpty.groups["suggestion-overlay"].waitForExistence(timeout: 5))
        XCTAssertTrue(activeEmpty.buttons["Pause"].exists)
        XCTAssertTrue(activeEmpty.buttons["End"].exists)
        XCTAssertFalse(activeEmpty.buttons["Draft now"].exists)
        XCTAssertFalse(activeEmpty.buttons["Regenerate"].exists)
        XCTAssertFalse(activeEmpty.staticTexts["No external knowledge supports this draft."].exists)
        activeEmpty.terminate()

        let noEvidence = launch(state: "no-evidence")
        XCTAssertTrue(noEvidence.groups["suggestion-overlay"].waitForExistence(timeout: 5))
        XCTAssertFalse(noEvidence.staticTexts["No knowledge evidence"].exists)
        XCTAssertFalse(noEvidence.staticTexts["No external knowledge supports this draft."].exists)
        XCTAssertFalse(noEvidence.buttons["suggestion-details-toggle"].exists)
        noEvidence.terminate()
    }

    func testDegradedStateStaysVisible() {
        let degraded = launch(state: "degraded")
        XCTAssertTrue(degraded.staticTexts["DEGRADED"].waitForExistence(timeout: 5))
        XCTAssertFalse(degraded.buttons["suggestion-details-toggle"].exists)
    }

    func testRecoveryAndPermissionErrorsHaveKeyboardAccessibleControls() {
        let recovery = launch(state: "recovery")
        XCTAssertTrue(recovery.groups["suggestion-overlay"].waitForExistence(timeout: 5))
        recovery.terminate()

        let permission = launch(state: "permission")
        XCTAssertTrue(permission.groups["suggestion-overlay"].waitForExistence(timeout: 5))
        XCTAssertFalse(permission.buttons["suggestion-details-toggle"].exists)
    }

    func testStartingShowsOnlyDisabledStartingControl() {
        let app = launch(state: "starting")
        let starting = app.buttons["Preparing"]

        XCTAssertTrue(starting.waitForExistence(timeout: 5))
        XCTAssertFalse(starting.isEnabled)
        XCTAssertFalse(app.buttons["Pause"].exists)
        XCTAssertFalse(app.buttons["Draft now"].exists)
        XCTAssertFalse(app.buttons["Regenerate"].exists)
        XCTAssertFalse(app.buttons["End"].exists)
        XCTAssertFalse(app.buttons["Start"].exists)
    }

    func testSetupSeparatesGeneralAIAndOverlayWithoutEmptyModelsTab() {
        let app = launch(state: "idle")
        defer { app.terminate() }

        let setup = app.buttons["Setup"]
        XCTAssertTrue(setup.waitForExistence(timeout: 5))
        setup.click()

        let settingsWindow = app.windows.firstMatch
        XCTAssertTrue(settingsWindow.exists)
        XCTAssertTrue(app.buttons["General"].exists)
        XCTAssertTrue(app.buttons["AI"].exists)
        XCTAssertTrue(app.buttons["Overlay"].exists)
        XCTAssertFalse(app.buttons["Models"].exists)
        XCTAssertFalse(settingsWindow.buttons["Start"].exists)
        XCTAssertFalse(settingsWindow.buttons["Pause / Resume"].exists)
        XCTAssertFalse(settingsWindow.buttons["End"].exists)
        XCTAssertFalse(settingsWindow.buttons["Draft now"].exists)

        app.buttons["AI"].click()

        XCTAssertTrue(app.windows["AI"].waitForExistence(timeout: 3))
        XCTAssertTrue(app.staticTexts["Speech recognition"].waitForExistence(timeout: 2))
        XCTAssertTrue(app.staticTexts["Whisper · On this Mac"].exists)
        XCTAssertTrue(app.staticTexts["Knowledge matching"].exists)
        XCTAssertTrue(app.staticTexts["E5 + Qdrant · On this Mac"].exists)
        XCTAssertTrue(
            app.descendants(matching: .any)["Advanced provider settings"].exists
        )
    }

    private func launch(state: String) -> XCUIApplication {
        let app = XCUIApplication()
        app.launchArguments = ["--ui-state", state]
        app.launch()
        return app
    }
}
