import CopilotIntegrationDriver
import Darwin
import Foundation

@main
enum NativeIntegrationDriver {
    static func main() async {
        do {
            let options = try IntegrationDriverOptions.parse(
                Array(CommandLine.arguments.dropFirst())
            )
            let runner = IntegrationScenarioRunner(
                executor: SupervisorScenarioExecutor(options: options)
            )
            let report = try await runner.run(
                scenario: options.scenario,
                repetitions: options.repetitions
            )
            if let reportURL = options.report {
                try FileManager.default.createDirectory(
                    at: reportURL.deletingLastPathComponent(),
                    withIntermediateDirectories: true
                )
                let encoder = JSONEncoder()
                encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
                try encoder.encode(report).write(to: reportURL, options: .atomic)
            }
        } catch {
            let message = "NativeIntegrationDriver failed: \(error)\n"
            FileHandle.standardError.write(Data(message.utf8))
            exit(2)
        }
    }
}
