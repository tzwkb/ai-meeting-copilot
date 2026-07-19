import XCTest

@MainActor
final class MeetingRuntimeControllerDeliveryDefaultsTests: XCTestCase {
    func testDeliveryDefaultsUseSiblingKnowledgeAndOutputDirectories() throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        let app = root.appendingPathComponent("MeetingCopilot-Debug.app", isDirectory: true)
        let knowledge = root.appendingPathComponent("我的知识库", isDirectory: true)
        let output = root.appendingPathComponent("会议纪要", isDirectory: true)
        try FileManager.default.createDirectory(at: app, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: knowledge, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }

        let defaults = MeetingRuntimeController.deliveryDefaultRoots(appBundleURL: app)

        XCTAssertEqual(defaults?.knowledgeRoot, knowledge.standardizedFileURL)
        XCTAssertEqual(defaults?.outputRoot, output.standardizedFileURL)
    }

    func testDeliveryDefaultsAreAbsentWhenSiblingDirectoriesAreMissing() throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        let app = root.appendingPathComponent("MeetingCopilot-Debug.app", isDirectory: true)
        try FileManager.default.createDirectory(at: app, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }

        XCTAssertNil(MeetingRuntimeController.deliveryDefaultRoots(appBundleURL: app))
    }
}
