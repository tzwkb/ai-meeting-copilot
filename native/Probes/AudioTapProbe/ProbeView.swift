import SwiftUI

struct ProbeView: View {
    @ObservedObject var model: ProbeViewModel

    var body: some View {
        Form {
            Section("权限与范围") {
                LabeledContent("系统音频权限", value: model.permissionStatus.rawValue)
                Picker("捕获范围", selection: $model.captureMode) {
                    ForEach(ProbeCaptureMode.allCases) { mode in
                        Text(mode.rawValue).tag(mode)
                    }
                }
                TextField(
                    model.captureMode == .selectedProcesses
                        ? "进程 PID（逗号或空格分隔）"
                        : "额外排除 PID（本探针始终自动排除）",
                    text: $model.processIDsText
                )
                LabeledContent(
                    "已解析 AudioObjectID",
                    value: model.resolvedObjectIDs.map(String.init).joined(separator: ", ")
                )
            }

            Section("实时统计") {
                metric("运行状态", model.isRunning ? "捕获中" : "已停止")
                metric("帧/秒", String(model.framesPerSecond))
                metric("RMS", model.rootMeanSquare.formatted(.number.precision(.fractionLength(6))))
                metric("采样率", model.sampleRate.formatted(.number.precision(.fractionLength(0))))
                metric("设备 ID", String(model.deviceID))
                metric("不连续次数", String(model.discontinuityCount))
                metric("Ring 丢帧", String(model.ringDrops))
                metric("最后 Core Audio 错误", model.lastCoreAudioError ?? "无")
            }

            HStack {
                Button("开始") {
                    Task { await model.start() }
                }
                .disabled(model.isRunning)
                Button("停止") {
                    Task { await model.stop() }
                }
                .disabled(!model.isRunning)
                Spacer()
                Text("探针不写入音频文件")
                    .foregroundStyle(.secondary)
            }
        }
        .formStyle(.grouped)
        .frame(minWidth: 680, minHeight: 560)
        .padding()
    }

    private func metric(_ label: String, _ value: String) -> some View {
        LabeledContent(label, value: value)
    }
}
