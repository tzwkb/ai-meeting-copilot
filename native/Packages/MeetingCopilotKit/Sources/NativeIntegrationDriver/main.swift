import CopilotIntegrationDriver
import Darwin
import Foundation

@main
enum NativeIntegrationDriver {
    static func main() async {
        var failureReportURL: URL?
        do {
            let options = try IntegrationDriverOptions.parse(
                Array(CommandLine.arguments.dropFirst())
            )
            failureReportURL = options.failureReport
            let runner = IntegrationScenarioRunner(
                executor: SupervisorScenarioExecutor(options: options)
            )
            let report: IntegrationReport
            if let duration = options.soakDurationSeconds,
               let interval = options.soakSampleIntervalSeconds,
               let tolerance = options.soakSampleToleranceSeconds {
                report = try await runner.runPersistentSoak(
                    durationSeconds: duration,
                    sampleIntervalSeconds: interval,
                    sampleToleranceSeconds: tolerance
                )
            } else {
                report = try await runner.run(
                    scenario: options.scenario,
                    repetitions: options.repetitions
                )
            }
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
            if let failureReportURL {
                try? FileManager.default.createDirectory(
                    at: failureReportURL.deletingLastPathComponent(),
                    withIntermediateDirectories: true
                )
                let encoder = JSONEncoder()
                encoder.outputFormatting = [.sortedKeys]
                try? encoder.encode(NativeIntegrationFailureReport(error: error)).write(
                    to: failureReportURL,
                    options: .atomic
                )
            }
            exit(2)
        }
    }
}
