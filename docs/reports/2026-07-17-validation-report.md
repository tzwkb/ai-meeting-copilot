# AI Meeting Copilot 实现与验收报告

- 初始日期：2026-07-17
- 最终树复验：2026-07-18
- 分支：`feat/meeting-copilot-mvp`
- 结论：当前树的聚合测试、确定性 E2E、Debug/Release 构建和本地模型执行检查通过；当前 Xcode UI 运行被锁屏环境阻断。项目尚未完成真实质量、真实 1–2 秒、真实 DeepSeek 和签名发布验收。

## 已实现范围

- SwiftUI 原生宿主、Core Audio/麦克风双通道、15 秒内存回放、服务监管、Keychain、快捷键、会议生命周期和紧凑建议窗。
- 设置页支持全系统声音或运行中应用选择，包含 PID/bundle identity 重校验和 fail-closed 指定进程捕获。
- Python asyncio 服务、版本化 WebSocket IPC、本地 ASR/embedding、Markdown 增量索引、Qdrant 混合检索、会议记忆、流式 LLM、降级回答和每 5 秒原子保存。
- DeepSeek 非敏感默认配置为 `https://api.deepseek.com` 和 `deepseek-v4-flash`；credential 只允许从 Keychain 经一次性 stdin envelope 注入。
- Debug/source profile 明确标记 `provisional_unvalidated`；Release 拒绝 source/source-fixture 和 `--debug-source-profile`。

不包含虚拟形象、声音克隆、自动发言、自动入会或自动操作会议软件。

## 当前树聚合结果

| 检查 | 结果 |
|---|---:|
| Python pytest | 630 passed / 0 failed / 7 skipped |
| Ruff | clean |
| strict mypy | 94 source files clean |
| `uv lock --check` | passed，127 packages |
| Swift package tests | 128/128 passed |
| `swift build` | passed |

7 个跳过项仍按 pytest 结果记为 skipped，不被改写成通过；各自前置条件以测试的 skip reason 为准。正式模型质量结论见下文。

## 当前树 deterministic E2E

命令：

```bash
uv run --project python-service python scripts/validation/run-e2e.py \
  --config benchmarks/config/e2e.yaml --runs 1
```

结果为 `passed_deterministic`；Swift native-driver 和 Python full-stack fixture 两个 job 均 exit 0。

- request：`complete`，`degraded=false`
- provider/model identity：与 fixture 配置一致
- remote final sequence correlation：1
- retrieval / citation integrity：通过
- fabricated citations：0
- sensitive scanner findings：0
- stale UI updates：0
- fake full-path diagnostic：12.413625 ms

12.413625 ms 使用 scripted fake provider，`release_latency_eligible=false`。它证明当前控制流、协议、检索、引用和 UI 事件链路，不证明真实模型与 DeepSeek 的 p50/p95，也不能用于真实 1–2 秒声明。

## Xcode 构建与 UI

- Xcode 26.6 与 XCTest 已安装可用。
- 当前树 Debug `build-for-testing`：passed。
- 当前树 Release build：passed。
- 当前树完整 Xcode UI：4 个测试全部在 `XCUIApplication.activate` 处失败；前台属于 `loginwindow`/锁屏会话，没有进入产品断言。
- 早期解锁交互会话曾通过 4/4；这是旧版本环境证据，不计作当前树 UI 通过。

因此，当前证据支持“App targets 可构建”，不支持“当前树完整 UI tests 已通过”。需在解锁的前台桌面会话重跑 UI tests。

## 应用与服务启动 smoke

- App 无 Keychain credential 启动后存活 47 秒，保持 1 个窗口、0 个 child process；随后手动发送 `TERM`，不是崩溃退出。
- Source service 接收零长度 credential envelope 后发出 `ready`，状态为 `provisional_unvalidated`；无 stderr、无遗留 orphan process。

这些检查证明无密钥启动边界和进程清理行为，不代表真实 DeepSeek 端点已验收。

## 本地模型执行证据

- Sherpa INT8：仅从 verified artifact root 导入；真实 warm-up 388.2 ms。
- Whisper Metal：与 Core ML 使用严格分离且禁止 fallback 的 runtime；真实 warm-up 711.3 ms。
- Multilingual E5：真实 inference focused test 1 passed。
- Local Qdrant：真实 integration focused test 1 passed。
- 模型 runtime Mach-O 审计：passed。

Warm-up 与 focused tests 只证明当前机器上的 artifact 能加载和执行。它们不是授权语料上的 ASR 正确率、检索质量或端到端 1–2 秒证据。Whisper Core ML 仍需授权 encoder 和 macOS 14.2 attestation 才能成为候选。

## 静态、隐私和发布检查

- Deployment gate：passed。
- Model runtime Mach-O gate：passed。
- 敏感 runtime-surface scanner：0 findings。
- Debug/source runtime 对外报告 `provisional_unvalidated`，原生设置页显示开发运行时警告。
- Release build 通过不等于可分发包通过；Release 仍要求 `final_validated` bundled runtime，并拒绝 source launch。

## 真实 DeepSeek 验收

本轮没有使用已暴露的 credential，也没有把 credential 写入仓库、fixture 或日志。真实端点验收必须先轮换该 credential，再由用户本人通过原生 SecureField/Keychain 流程录入替代 key。

当前 fail-closed 检查 exit 2，报告状态为 `blocked_real_endpoint`，原因是
`authorized_fixture_manifest_missing` 与 `keychain_item_missing`；没有发起 API 请求。

在完成该步骤前，不能声称 DeepSeek 真实请求、真实生成质量或真实网络延迟已经通过。

## 尚未完成

- 授权的 180-sample ASR 正式基准与候选选择。
- 授权的 100-question retrieval 正式基准与阈值验收。
- 真实模型、真实 Qdrant、真实 DeepSeek 组合下的 1–2 秒端到端测量。
- 轮换 credential 后的 Keychain/DeepSeek 真实端点验收。
- 解锁前台会话中的当前树完整 Xcode UI tests。
- 企业微信、腾讯会议、微信语音、Zoom、钉钉和浏览器会议的平台/设备矩阵。
- 影子会议、两小时 soak、长会议 continuation store 和完整发布级分阶段指标。
- 签名、公证和 macOS clean-machine 安装运行验收。

## 当前判定

当前版本适合进入真实模型质量、真实会议和真实端点验收。它不是已签名发布版本，也不能宣称真实 1–2 秒 SLO、正式 ASR/检索质量或当前树完整 UI tests 已通过。
