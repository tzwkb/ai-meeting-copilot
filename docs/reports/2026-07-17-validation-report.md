# AI Meeting Copilot 实现与验收报告

- 初始日期：2026-07-17
- 当前树复验：2026-07-19
- 分支：`feat/meeting-copilot-mvp`
- 结论：真实 Whisper/E5/Qdrant Client Local/DeepSeek 的 100 轮 Attempt 27 通过临时运行门槛；严格两小时 soak 也通过资源、队列、连接、进程和耐久门。真实端点结果仍是 `source_debug` 下的 `provisional_unvalidated` 证据，`release_eligible=false`；打包、签名、公证、正式质量校准和干净机器验证仍未完成。

## 已实现范围

- SwiftUI 原生宿主、Core Audio/麦克风双通道、15 秒内存回放、服务监管、Keychain、快捷键、会议生命周期和紧凑建议窗。
- Python asyncio 服务、版本化 WebSocket IPC、Whisper.cpp ASR、E5 embedding、Markdown 增量索引、Qdrant Client Local 混合检索、会议记忆、DeepSeek 流式生成、严格 grounding、本地快速草稿和每 5 秒原子保存。
- Markdown 是人工维护的事实源；Qdrant 是可重建的检索索引，会议快路径不扫描 Markdown 目录。
- DeepSeek 的非敏感配置为 `https://api.deepseek.com` 和 `deepseek-v4-flash`；credential 只通过 Keychain 与一次性 stdin envelope 进入服务内存。

不包含虚拟形象、声音克隆、自动发言、自动入会或自动操作会议软件。

## 当前树聚合结果

| 检查 | 结果 |
|---|---:|
| Python pytest | 1093 passed / 0 failed / 7 skipped |
| Swift package tests | 197 passed / 0 failed |

Python 同一首跑随后通过 Ruff、strict mypy（95 个源文件）和 `uv lock --check`（127 个包）；pytest 的 2 条 warning 不改写为失败。最终 Xcode、打包和分发检查以本轮最终汇总为准。

计划中单列的故障注入与高负载 checkpoint 集也通过：28 passed / 0 failed。

## Xcode UI 状态

Xcode 本轮 `build-for-testing` 与 Release build 均通过，但完整 UI 测试没有通过：`MeetingCopilotUITests-Runner` 已启动，65.72 秒后因 `Timed out while enabling automation mode` 退出 65。xcresult 为 0 passed、1 runner initialization failure、0 skipped，没有 UI 测试用例实际执行。因此只能记录“测试构建与 Release build 完成”，不能写成“Xcode tests passed”。

## 真实端点验收：Attempt 27

100 个获授权轮次使用真实运行身份：

| 阶段 | Provider / model |
|---|---|
| ASR | `whisper-cpp` / `whisper-large-v3-turbo-q5_0` |
| Embedding | `e5-onnx` / `intfloat/multilingual-e5-small` |
| Vector store | `qdrant-client-local` |
| LLM | `deepseek` / `deepseek-v4-flash` |

结果：

- 状态：`passed_provisional_real_endpoint`。
- 完整、非降级且在 2 秒内的草稿：97/100；其余 3 个轮次是外部证据漏检。
- 从最后一个有效远端采样到首个完整可说草稿：p50 `285.521209 ms`，p95 `853.623209 ms`。
- 初始 LLM attempt / success：100/100；query embedding / retrieval generation：100/100。
- 10 个无证据轮次的 false positive：0；fabricated citations：0；scanner findings：0；stale UI updates：0。
- duplicate / incomplete / late / orphan suggestion final：全部 0。
- 运行来源：`source_debug`；runtime status：`provisional_unvalidated`；`release_eligible=false`；`fake=false`。

这证明当前机器与授权 fixture 上，97% 的轮次在 2 秒内显示完整、非降级的可说草稿，且 100% 完成一次真实 DeepSeek 初始请求。它不是已签名发布包、真实会议平台矩阵或通用语料质量结论。

## Grounding 与检索判定

- UI 首先显示本地、完整句、可引用的快速草稿；云端输出若缺少知识库依据、引用无效或处于降级状态，则不会覆盖该草稿。
- 没有外部知识命中时固定显示“无知识库依据”类型的草稿，不让云端一般知识伪装成知识库答案。
- Score-aware RRF 只决定候选顺序，不能把 RRF 原始值当证据置信度。当前临时证据门要求同一候选满足：dense cosine `≥0.85`，或 dense `≥0.80` 且 sparse `≥0.90`；sparse-only 候选不能成为证据。
- Attempt 27 观察到一个无证据变体为 dense `0.797502` / sparse `0.960906`，被 `0.80` 配对边界拒绝；标准中文、英文、混合证据样本仍通过。3 个证据轮次仍漏检，因此该规则只是当前 fixture 的临时校准，必须用正式黄金集扩大覆盖后再冻结发布阈值。
- 查询诊断只保存单次进程内随机 HMAC、索引快照 SHA-256、同一 fused candidate 的 dense/sparse 配对分数和 gate 结果；密钥、查询正文和知识正文不进入报告。

## 最新 deterministic E2E

- 结果：100/100，`fake=true`。
- full-path p50 `14.339 ms`，p95 `16.203 ms`。
- 仍有 8 条 stage 诊断缺失。

该结果用于证明确定性控制流与协议回归，不用于真实性能、真实模型质量或发布资格结论；真实端点结果不能由 fake 结果替代。

## Credential 与内容安全

- 本轮真实请求经用户明确授权。
- 用户批准保留的应用 credential 预设只存在于 macOS login Keychain；真实验收通过隔离的临时 Keychain 授予受信任原生 driver，临时 Keychain 在验收结束后已删除，默认/search list 已恢复。
- credential 未写入仓库、fixture、报告或技术日志。
- 原始音频不落盘；技术日志不记录转写、建议或知识片段正文。

## 两小时 soak

第一轮 soak 在约 20 分钟时主动终止：复审发现旧 gate 没有独立墙钟证明、没有完整工作负载 turn attestation，且 RSS 只覆盖 native driver、未覆盖 Python service。修复后从零开始的严格 run 已通过：状态 `passed_soak`；单调时钟 `7200.233576 s`，独立墙钟 `7201.218548 s`；242/242 样本、5/5 warmups、240/240 workload turns、1 个保留请求；native RSS 斜率 `0.003770 MiB/min`，service RSS 斜率 `0.040026 MiB/min`；queue growth 0、orphan connections 0；driver 仅调用一次且 SHA-256 pin 匹配，service 启动一次、退出已证明，结束后无残留进程。该 fake workload 证明耐久性，不具备真实端点延迟资格。

该报告 pin 了原生 driver，并记录确定性 source-fixture 运行身份与稳定 service PID/generation；它没有对完整 Python service 源码树、runtime profile 或 schema 做加密快照绑定。因此它证明当次执行的耐久行为，不证明任意后续 Python 工作树与当次字节完全一致。

## 发布与打包缺口

当前 `release_eligible=false`。发布链首跑结果：

- `make release-locks` exit 2：正式 `config/runtime-profile.json` 不存在，现有 lock 明确为 `blocked_runtime_profile`，分发 URL map 为空。
- `make package-service` exit 2：`release input unavailable`；没有把 debug 源码服务冒充 bundled service。
- 修复 Release 架构配置后，最终 archive 成功；实际 Mach-O 为 arm64-only、minOS 14.2，App Category 为 `public.app-category.productivity`，`codesign --verify --deep --strict` 通过。
- archive 仅为 ad-hoc `Sign to Run Locally`，无 TeamIdentifier；Gatekeeper `spctl` 正确拒绝（exit 3）。
- clean-machine smoke exit 2：`bundled service missing`。这是上述正式 runtime profile / release locks 未完成的直接结果。
- 官方 runtime-surface、Attempt 27、soak 和交付目录独立扫描均为 0 findings；显式递归全仓库扫描首跑为 exit 2 / 45 findings，因为它会把扫描器自身、测试 canary、`.build` 和 `.venv` 纳入。该结果保留为源码树扫描缺口，不替代官方运行面扫描。

仍需完成：

- 将临时 source/debug runtime profile 提升为完成正式质量校准的 `final_validated` profile。
- 完成正式 ASR/检索黄金集；重新校准当前 strong-dense / paired dense+sparse 临时证据门并降低 3% evidence miss。
- 构建并 smoke 验证 bundled service，而不是依赖源码启动。
- 解除 UITest Runner 的 `Timed out while enabling automation mode` 初始化阻塞并完成完整 Xcode UI test。
- Developer ID 签名、公证、staple 与 Gatekeeper 验证。
- macOS 14.2.x 干净机器安装运行验收。
- 企业微信、腾讯会议、微信语音、Zoom、钉钉和浏览器会议的授权平台/设备矩阵。
- 3–5 场授权影子会议及真实噪声、重叠说话、设备切换覆盖。

## 当前判定

当前版本已经达到“开发机上、真实 DeepSeek、首个完整知识库草稿的临时 1–2 秒门槛”，且严格两小时耐久门通过。它不是可分发版本，不能把 `passed_provisional_real_endpoint` 或 `passed_soak` 描述为正式发布验收通过。
