# AI Meeting Copilot MVP 开发设计规格

- 状态：已审批；真实端点 provisional 门槛已通过，平台、正式质量和发布验收待完成
- 日期：2026-07-17
- 目标设备：Apple M5 Pro、48 GB 内存、macOS 26；最低系统版本 macOS 14.2
- 目标用户：McCain，Localization Engineer

## 执行快照（2026-07-19）

- 当前实现身份：Whisper.cpp `whisper-large-v3-turbo-q5_0`、`multilingual-e5-small`、Qdrant Client Local、DeepSeek `deepseek-v4-flash`。
- Attempt 27：`passed_provisional_real_endpoint`，97/100 完整、非降级且在 2 秒内；p50 `285.521209 ms`，p95 `853.623209 ms`；初始 LLM attempt/success 100/100，无证据 false positive、fabricated citations、scanner findings、stale UI updates 和记录到的协议异常均为 0。
- 运行身份仍为 `source_debug` / `provisional_unvalidated` / `release_eligible=false`，不能解释为发布通过。
- 当前最终回归：Python 1093 passed / 7 skipped / 0 failed，Ruff clean，strict mypy 95 个源文件通过，`uv lock --check` 解析 127 个包；Swift package 197 passed / 0 failed，`swift build`、Xcode `build-for-testing` 和 Release build 通过。Xcode app-hosted test 仍失败：UITest Runner 启动后因 `Timed out while enabling automation mode` 在 65.72 秒退出 65，0 passed、1 runner initialization failure，没有用例实际执行。这不是 Developer ID 发布签名或 Xcode tests pass。
- 当前 deterministic fake E2E 为 100/100，p50 `14.339 ms`、p95 `16.203 ms`，仍缺 8 条 stage 诊断，不能作为真实或发布性能证据。
- 第一轮 soak 在约 20 分钟时因 gate attestation 复审发现墙钟、工作负载和 service RSS 覆盖不足而主动终止；修复后从零开始的严格 2 小时 run 已通过：7200.234 秒、242/242 样本、5/5 warmups、240/240 workload turns、native/service RSS 斜率 0.003770/0.040026 MiB/min、queue growth 0、orphan connections 0，并证明 service 退出和清理。该 fake workload 不具备真实端点延迟资格；bundled service、正式阈值校准、签名、公证和干净机器发布链路仍未完成。
- Release archive 已修复并验证为 arm64-only / minOS 14.2，App Category 正确，ad-hoc codesign 结构验证通过；但正式 runtime profile 缺失导致 release locks 与 bundled service fail-closed，Gatekeeper exit 3，clean-machine smoke 在 `bundled service missing` 处 exit 2。因此仍不是可分发包。

## 1. 目标

构建一个 macOS 会议辅助工具：捕获会议系统声音并结合用户麦克风上下文，实时识别中英及句内混说，从本地 Markdown 知识库检索依据，在对方一句话结束后的 1–2 秒内显示一版可直接说或稍作修改即可说的回答草稿。

产品采用 human-in-the-loop：应用只给建议，由用户判断并亲自发言。

### 1.1 成功标准

- 热路径从最后一个有效远端语音采样到首个完整可说短句：p50 ≤ 1 秒，p95 ≤ 2 秒。
- 查询 embedding：p95 ≤ 120 ms；Qdrant 检索：p95 ≤ 80 ms。
- 中、英、句内混说三类黄金查询集的 Recall@5 均 ≥ 85%。
- 引用正确率 ≥ 90%；没有可靠依据时警告率 100%；伪造引用为 0。
- 3–5 场获授权的影子会议中，有效轮次延迟达标率 ≥ 95%，误触发不高于每 15 分钟 1 次。
- 原始音频文件、API 密钥和会议正文进入技术日志的次数均为 0。

这里的“首个完整可说短句”是已经表达完整意思的句子或要点，不是加载提示、单个 token 或未完成的半句话。有效成功轮次必须在时限内产生该短句、最终状态为 `complete` 且 `degraded=false`；后续云端润色不是首稿成功的前置条件，也不得把真实降级清除为成功。正常热路径不包括首次下载模型、应用冷启动、音频设备重连和断网恢复；这些场景单独计量。

## 2. 范围

### 2.1 MVP 包含

- macOS 原生桌面应用。
- 企业微信、腾讯会议、微信语音、Zoom、钉钉和浏览器会议的系统声音捕获。
- 系统声音与用户麦克风双通道、分开标记。
- 本地 ASR 适配器接口支持 partial/final 与端点检测；当前 Whisper.cpp profile 在 endpoint/flush 时产出 final，不依赖 streaming partial。
- 普通 Markdown 文件夹作为知识事实源，可用 VS Code 或任何文本编辑器维护。
- 本地 Qdrant 持久化索引、稠密与稀疏混合检索、来源引用。
- OpenAI-compatible 流式 LLM 接口和可替换 Provider。
- 紧凑可展开的置顶建议窗口。
- 自动语言判断，以及中文/English 快捷键切换。
- 每 5 秒自动保存会议 Markdown；异常退出后恢复到最近一次成功保存。
- 内容脱敏的性能和故障日志。

### 2.2 MVP 不包含

- OBS、虚拟形象、声音克隆、自动发言、自动点击会议控件。
- 会议平台 Bot、自动入会、模拟用户身份。
- 隐藏进程、规避屏幕共享检测或不可见悬浮窗。
- PDF、DOCX、网页、Notion、SharePoint 等文档加载实现；仅保留 `DocumentLoader` 扩展边界。
- 远端参与者级别的说话人分离；MVP 只区分 `Remote` 与 `Me` 两个通道。
- 云端同步、多人知识库权限、自动更新器和 App Store 发布。
- 会后高级总结、任务分派和团队协作工作流。

## 3. 已确认的产品决策

| 决策 | 结论 |
|---|---|
| 工作模式 | A 方案：用户参会、AI 只显示建议 |
| 客户端架构 | SwiftUI 原生端 + Python 本地智能服务 |
| 会议平台 | 通过 macOS 音频层适配，不做平台专用插件 |
| 知识事实源 | 普通 Markdown Knowledge Root，不依赖 Obsidian |
| 检索 | 会议快路径只查询预构建的本地 Qdrant 索引 |
| 触发 | 每个有效远端 final 默认生成；`⌘↵` 基于当前稳定或 final 转写强制生成，partial 仅适用于实际提供它的未来 ASR adapter |
| 语言 | 自动 / 中文 / English；句内混说的自动模式优先中文 |
| UI | C：紧凑可展开，显示一句转写、1–2 条建议、来源数和延迟 |
| 留存 | 不保存原始音频；会议正文每 5 秒自动保存为 Markdown |
| 模型位置 | ASR 与 embedding 优先本地，LLM 首版走可配置云 API |
| 供应商 | `SpeechToTextProvider`、`EmbeddingProvider`、`LLMProvider` 可替换 |

## 4. 总体架构

```mermaid
%%{init: {"theme":"base","themeVariables":{"background":"#ffffff","primaryTextColor":"#111827","primaryBorderColor":"#334155","lineColor":"#334155","clusterBkg":"#f8fafc","clusterBorder":"#64748b","edgeLabelBackground":"#ffffff"}}}%%
flowchart TB
    subgraph Native[macOS 原生端 · SwiftUI]
        AT[Core Audio Process Tap\n系统声音]
        MIC[AVAudioEngine\n用户麦克风]
        SUP[服务监管\n权限 / 心跳 / 重启]
        KC[Keychain\nProvider credential]
        HK[全局快捷键]
        UI[紧凑可展开建议窗]
        RB[(15 秒内存环形缓冲)]
        AT --> RB
        MIC --> RB
    end

    subgraph Service[本地智能服务 · Python asyncio]
        IPC[WebSocket Gateway\n令牌 / 协议版本]
        ASR[Whisper.cpp\nendpoint / flush final]
        ORCH[实时协调器\nrevision / cancel / language]
        MM[本地会议记忆\n最近窗口 / 旧发言 / 抽取锚点]
        RET[混合检索器\nRRF 排序 / strong-dense 或 dense+sparse 共识门]
        DRAFT[本地 Grounded 草稿\n完整句 / 无依据提示]
        LLM[无状态 LLMProvider\n可选流式 refinement]
        GUARD[Grounding Guard\n逐句严格抽取核验]
        STORE[会议 Markdown Store\n每 5 秒原子保存]
        IDX[增量索引器]
        EMB[EmbeddingProvider]
        IPC --> ASR --> ORCH
        ORCH <--> MM
        ORCH --> RET --> DRAFT
        RET --> LLM --> GUARD
        ORCH --> STORE
        GUARD --> STORE
    end

    KR[Markdown Knowledge Root\n人工维护的事实源] --> IDX --> EMB --> Q[(本地 Qdrant\n派生检索索引)]
    Q --> RET
    RB -->|二进制音频帧| IPC
    KC -->|一次性 stdin envelope| SUP
    HK -->|控制消息| IPC
    DRAFT -->|首个完整可说草稿| UI
    GUARD -->|合规 refinement| UI
    SUP -.监管.-> IPC

    classDef native fill:#172554,stroke:#2563eb,color:#ffffff,stroke-width:2px
    classDef service fill:#064e3b,stroke:#059669,color:#ffffff,stroke-width:2px
    classDef source fill:#581c87,stroke:#9333ea,color:#ffffff,stroke-width:2px
    classDef index fill:#7c2d12,stroke:#ea580c,color:#ffffff,stroke-width:2px
    class AT,MIC,SUP,KC,HK,UI,RB native
    class IPC,ASR,ORCH,MM,RET,DRAFT,LLM,GUARD,STORE,IDX,EMB service
    class KR source
    class Q index
```

### 4.1 边界原则

- Swift 只负责 macOS 原生能力、音频采集、UI、快捷键和子进程生命周期，不实现检索或模型业务。
- Python 只通过版本化 IPC 接收音频与控制事件，不直接操作 macOS UI。
- Qdrant 是 Markdown 的派生索引，不是第二个需要人工编辑的知识库。
- 会议实时查询不扫描 Knowledge Root；文件扫描、切块和 embedding 全部在后台完成。
- 每个组件通过接口和事件通信，可单独使用 fake 实现测试。

### 4.2 未来升级到 B 方案

Python 服务只依赖版本化的音频/转写事件，不依赖声音来自 Core Audio 还是会议 Bot。未来 B 方案可增加 `MeetingBotAdapter`，向同一 IPC/协调器输入事件，并复用知识索引、检索、生成、引用和测试基线。MVP 不实现自动入会、身份模拟或自动发言。

## 5. 组件设计

### 5.1 Swift 原生端

| 组件 | 职责 | 依赖 |
|---|---|---|
| `AudioCaptureManager` | 创建/销毁 Core Audio process tap、aggregate device 与 IOProc，捕获麦克风，处理设备变化 | Core Audio、AVFoundation |
| `AudioFrameRouter` | 重采样为 16 kHz mono PCM，分通道编号，维护 15 秒内存缓冲 | Accelerate/AVAudioConverter |
| `CopilotServiceSupervisor` | 启动 Python 服务、注入会话令牌与一次性 credential envelope、健康检查和受控重启 | Foundation Process / Pipe |
| `IPCClient` | WebSocket 握手、二进制音频帧、JSON 控制/事件 | URLSessionWebSocketTask |
| `MeetingSessionController` | 手动开始、暂停、恢复、结束会议；维护 UI 状态 | 上述组件 |
| `SuggestionOverlay` | 显示最新有效建议、来源、语言和延迟；展开详情 | SwiftUI |
| `HotkeyManager` | 通过 `RegisterEventHotKey` 注册可配置全局快捷键并检测冲突 | Carbon HIToolbox |
| `CredentialStore` | 保存 API Key 和敏感配置 | macOS Keychain |

系统声音提供两种捕获范围：

1. “指定应用”优先，只捕获用户选择的会议进程。
2. “全部系统声音”作为兼容模式，排除本应用；浏览器会议会明确提示其他标签页声音也可能进入。

系统音频不是天然等于“远端发言”。通知、共享视频和其他应用都可能被捕获，因此 UI 必须显示当前捕获范围，触发层还要执行静音、短噪声、重复片段和低置信度过滤。

系统声音的具体原生链路是 `CATapDescription → AudioHardwareCreateProcessTap → private aggregate device → AudioDeviceCreateIOProcID`，不是用 AVAudioEngine 直接捕获系统输出。AVAudioEngine 主要负责麦克风。应用必须声明 `NSAudioCaptureUsageDescription` 和 `NSMicrophoneUsageDescription`。

### 5.2 Python 本地服务

| 组件 | 职责 | 主要输出 |
|---|---|---|
| `IPCGateway` | 鉴权、协议协商、消息顺序和心跳 | 标准化音频/控制事件 |
| `SpeechPipeline` | VAD、端点检测、partial/final ASR、双通道标记 | `TranscriptEvent` |
| `RealtimeCoordinator` | 滚动上下文、预检索、final 修正、请求代际和取消 | `GenerationRequest` |
| `MeetingMemory` | 保存 final 事件账本、最近窗口、内存旧发言检索和可机械验证的原文锚点；从会议 Markdown 恢复 | `MeetingContext` |
| `KnowledgeIndexer` | 监听 Markdown、解析、切块、版本化 upsert/delete | Qdrant point |
| `HybridRetriever` | 稠密/稀疏检索、RRF 排序、同候选原始 dense/sparse 配对证据门；临时规则为 dense `≥0.85`，或 dense `≥0.80` 且 sparse `≥0.90`，sparse-only 禁止 | `SourceRef[0..5]` |
| `PromptAssembler` | 将对话、证据、语言和安全规则组装为请求 | provider request |
| `AnswerGenerator` | 流式生成、超时、逻辑取消和降级 | `SuggestionEvent` |
| `MeetingStore` | 每 5 秒原子保存、结束归档、崩溃恢复 | Markdown 文件 |
| `MetricsLogger` | 记录阶段耗时、状态和错误分类，不记正文 | 轮转 JSONL 日志 |

### 5.3 Provider 接口

首版定义以下稳定边界：

```text
SpeechToTextProvider
  warmup()
  push_audio(channel, frame) -> TranscriptEvent[]
  flush(channel) -> TranscriptEvent[]
  reset(session_id)

EmbeddingProvider
  model_id
  dimension
  embed_documents(texts) -> vectors
  embed_query(text) -> vector

SparseEncoder
  model_id
  encode_documents(texts) -> sparse_vectors
  encode_query(text) -> sparse_vector

VectorStore
  create_version(schema) -> index_version
  commit_document(index_version, document_revision, points, deleted_ids)
  query(index_version, dense, sparse, limit) -> SourceRef[]
  activate(index_version)
  healthcheck()

LLMProvider
  stream_answer(request, cancellation_token) -> AsyncIterator[AnswerDelta]
  healthcheck()

DocumentLoader
  supports(path)
  load(path) -> ParsedDocument
```

MVP 只实现 Markdown `DocumentLoader`。Provider 内部可更换实现，但不得改变上层事件语义、取消规则或来源格式。

### 5.4 依赖选择

| 用途 | 选择 | 说明 |
|---|---|---|
| Python 环境 | Python 3.12 + `uv` | 使用 lockfile 固定实际版本 |
| 本机 WebSocket | `websockets` + asyncio | 只需单一 IPC，不引入完整 Web 框架 |
| 文件监听 | `watchfiles` | 监听 macOS 文件变化并在业务层 debounce |
| Markdown | `markdown-it-py` + `PyYAML.safe_load` | 保留标题、列表、表格和 frontmatter 结构 |
| 稠密 embedding | ONNX Runtime + Hugging Face `tokenizers` | 不依赖 PyTorch 的 E5-small 快路径 |
| 向量存储 | `qdrant-client` / `qdrant-edge-py` | Phase 0 实测 Local Mode 与可打包的进程内 Edge |
| 云 LLM | `httpx.AsyncClient` | 连接池、异步 streaming 和显式取消 |
| 配置/事件校验 | Pydantic | 输出版本化 JSON Schema；关键音频帧仍为二进制 |
| Python 测试 | pytest、pytest-asyncio、Hypothesis、respx | 单元、竞态、HTTP failure injection |
| Swift 测试 | XCTest | Core Audio 状态机、IPC、UI model 与进程监管 |

若 whisper.cpp 获胜，`WhisperCppProvider` 通过固定版本的动态库和薄 C ABI/ctypes bridge 常驻调用，不按 utterance 启动 CLI；若 Zipformer 获胜，使用 sherpa-onnx 官方 Python API。两者都必须在启动阶段 warmup。

## 6. 本机 IPC

### 6.1 连接

- Python 只监听 `127.0.0.1` 的随机空闲端口。
- Python 以端口 `0` 绑定后，通过受控 stdout 管道只回传一条不含密钥的 `ready {port, protocol_version}`；Swift 不通过扫描端口发现服务。
- Swift 每次启动生成 256-bit 随机会话令牌，通过子进程环境变量传入，不放在命令行、配置文件或日志中。
- 云端 Provider credential 由 Swift 从 Keychain 读取，通过子进程标准输入的一次性长度前缀 envelope 送入 Python 内存；命令行只允许非敏感的 `--credential-stdin` 标志，密钥不进入参数、环境变量、配置文件或日志。无云端 credential 时发送零长度 envelope。
- WebSocket 握手携带 Bearer token、`Origin` 和协议版本；任一不匹配均拒绝。
- Swift 每 2 秒发送心跳；连续丢失 3 次进入恢复流程。
- 控制与事件使用 JSON；音频使用二进制帧，避免 base64 开销。

二进制音频帧头固定为 32 字节，按大端编码 magic、协议版本、channel、flags、全局单调 sequence、Swift 单调时钟时间戳、sample count 和 payload byte count，随后是 16 kHz mono PCM S16LE payload；`payload_bytes` 必须等于 `sample_count × 2`。Python 只有在帧进入有界 ASR 处理队列后才发送累计 `audio_ack(sequence)`，不能在 WebSocket 刚收包时提前 ACK。

每个连接最多允许约 2 秒未 ack 音频；超过后停止扩大发送队列，继续写 15 秒 ring buffer 并显示“处理落后”。积压超过 ring buffer 时放弃最旧未处理音频、重置当前 ASR utterance，并从最新静音边界恢复，避免过时答案在几十秒后出现。partial 与 suggestion delta 可合并为最新值，final、error 和 checkpoint 不得丢弃。

### 6.2 事件身份与顺序

所有实时事件至少包含：

```text
session_id
utterance_id
revision
request_id
service_emitted_monotonic_ns
```

- `revision` 递增，final 不得被较旧 partial 覆盖。
- 每次生成分配新的 `request_id`；UI 只接受当前 request 的事件。
- 云端 LLM 无状态；Python 本地维护会议 final 事件账本、最近上下文、可检索的旧发言和本地抽取的原文 span。每次请求重新组装有限上下文，不依赖供应商 conversation history；模型建议不自动写回事实记忆，MVP 也不为后台记忆压缩额外发送云请求。
- 新发言到来后，旧请求立即“逻辑失效”。供应商物理取消为尽力执行，但迟到数据永远不能更新 UI。
- `session_id` 是捕获 epoch UUID：同一 Swift 进程内的 Python 重连/重放保持不变，Swift 重启后重新生成。`utterance_id` 由 epoch 内的 `channel + first_frame_sequence + final_frame_sequence` 确定；全局身份和去重键始终是 `(session_id, utterance_id, revision)`，不能单独使用 sequence 或 `utterance_id`。
- Swift 的 `last_audio_ack` 与 `latest_silence` 使用 `SequenceCursor(session_id, sequence)`；已持久化 final 使用 `FinalRevisionCursor(session_id, utterance_id, revision, end_sequence)`；已完成建议使用 `SuggestionCursor(session_id, trigger_utterance_id, trigger_revision, end_sequence)`。Python 重启时，Swift 发送带稳定 `meeting_id`/ledger generation 和这些强类型 cursor 的 `resume_checkpoint`，等待 `checkpoint_restored` 后才重放最多 15 秒音频。重放抑制只应用于 cursor 的同一 `session_id`；Swift 重启产生的新 epoch 即使 sequence 从 0 重用，也不能被旧 cursor 抑制。已完成建议的同-epoch音频只恢复上下文、禁止重复触发，尚未产出建议的 final 仍允许重新生成。ACK 落后于同 epoch 已淘汰的 ring 数据时，Swift 先发送一次 `reset_audio_stream` 并等待确认，再从仍保留的最新静音边界重放。
- 每个 `pause_session` 与 `end_session` 携带新的、最长 64 个 ASCII 字符的 `operation_id`。仅由该命令强制产生的 `checkpoint` 回显同一 ID；周期 checkpoint 不携带 ID，不能解除暂停/结束等待。恢复只等待独立的 `checkpoint_restored`，该事件禁止携带 lifecycle operation ID。
- 休眠唤醒、设备重建或 capture overrun 产生 discontinuity 时，Swift 在普通 2 秒发送窗口判断前隔离全部旧未 ACK/待重放音频，发送带唯一 `reset_id` 的 `reset_audio_stream`，并在收到完全匹配的 `audio_reset_ack` 前禁止任何二进制帧。首个新帧成为新窗口原点并带 `discontinuity`；不得跨时钟跳变计算持续时间，也不得重放或触发旧帧。
- Swift 崩溃后内存 checkpoint 一并消失，不尝试重放，只从最近 Markdown 恢复正文。

### 6.3 消息类型

- Swift → Python：`hello`、`configure_runtime`、`start_session`、`resume_checkpoint`、`list_recoverable_meetings`、`resume_recovered_meeting`、`archive_recovered_meeting`、`pause_session`、`end_session`、`set_language`、`force_generate`、`reset_audio_stream`、`audio_frame`、`heartbeat`。
- Python → Swift：`ready`、`config_applied`、`recoverable_meetings`、`health`、`heartbeat_ack`、`audio_ack`、`audio_reset_ack`、`checkpoint`、`checkpoint_restored`、`transcript_partial`、`transcript_final`、`retrieval_status`、`suggestion_delta`、`suggestion_final`、`degraded`、`error`。

`configure_runtime` 只携带非敏感配置，其中 `model_root` 必须位于当前用户 Application Support 的应用目录。模型由 `.app` 内打包的 service 子命令按签名 manifest 下载和验 hash；干净机器不运行外部 Python、uv 或脚本。

`SuggestionEvent` 将外部知识 `knowledge_source_ids: S1…S5` 与会议回忆 `meeting_refs: M1…M4` 分成强类型字段；后者携带 session ID、utterance ID、时间与声道。`evidence_status` 和 UI 外部来源数只由 `S` 决定，只有 `M` 时仍显示“无外部知识依据”。

## 7. 音频与 ASR

### 7.1 音频采集

- Core Audio 先用 `kAudioHardwarePropertyTranslatePIDToProcessObject` 将 PID 解析为 `AudioObjectID`，再由 `CATapDescription` 描述指定进程或全局混音；不得把 PID 直接当 process object。随后创建 process tap、private aggregate device 和 IOProc；最低 macOS 14.2。
- IOProc 和麦克风 tap 只向预分配 C11-atomic SPSC ring 复制借用的 `AudioBufferList`；回调内不创建 `Data`、不分配、不加锁、不记录日志。非实时 worker 才重采样、构造 Swift 值和发送 IPC。
- 麦克风经 AVAudioEngine 单独捕获，不与系统通道混音。
- 统一为 16 kHz、mono、PCM float/int16 内部格式，保留原始单调时钟时间戳。
- 设备、采样率或声道发生变化时重建转换链路；重建期间 UI 显示降级状态。
- 15 秒环形缓冲仅存在 Swift 内存；停止会议、退出应用或超过窗口后立即释放，不写临时音频文件。

### 7.2 触发规则

- 只有远端系统通道的有效 final 自动触发建议。
- 麦克风 final 进入滚动对话上下文，但不自动触发。
- 过滤：纯静音、低于最短语音阈值的噪声、完全重复的 final、可配置的纯寒暄。
- 关键路径不运行“是不是问题”的 LLM 分类器；除上述廉价本地过滤外，每个有效远端 final 都生成建议。
- 无法可靠分离多人重叠语音时保留转写并显示低置信度，不假装已正确识别说话人。
- 两通道在重叠时间窗出现相似 transcript 时执行跨通道 echo 去重。只有 transcript 相似度 ≥ 0.90、时间重叠且音频 envelope 相关性超过校准阈值时，才把麦克风片段标记为 `echo_duplicate` 并排除出滚动上下文；低于阈值则保留并标记 `echo_uncertain`。系统通道始终保留，麦克风通道本身不触发建议。
- `⌘↵` 使用当前稳定 partial 强制生成，不等待端点。

端点检测的初始调参范围为：最短有效语音 180–250 ms，句末静音 200–350 ms。最终值由真实录音基准确定，且延迟统计必须从最后一个有效语音采样开始，包含句末静音。

### 7.3 ASR 候选与决策门槛

默认候选为 `whisper.cpp` 的 `large-v3-turbo` Q5_0 量化模型。分别测试 Metal-only 与 Core ML encoder + Metal decoder，不能假设组合一定更快。其优势是中英通用、Apple Silicon 支持成熟、可完全本地运行。需要明确：`whisper.cpp` 的 stream 示例本质是滑动窗口重复推理，不直接提供产品所需的可靠 partial/final 语义；`SpeechPipeline` 必须自行实现稳定性、revision 和端点封装。

`sherpa-onnx` 作为真正流式的低延迟候选，第一轮固定测试其在线中英 Zipformer，而不是笼统测试“sherpa-onnx”。运行时许可证和具体模型权重许可证分别记录；其默认端点参数不能直接沿用，必须针对 1–2 秒目标调参并验证不会过早截断。

在目标 M5 Pro 上使用同一套中文、英文、句内混说、口音、专有名词和抢话样本比较：

- 中文 CER ≤ 15%。
- 英文 WER ≤ 18%。
- 领域术语召回率 ≥ 90%。
- 端点后的 final 修正 p95 ≤ 250 ms；整套系统仍满足 2 秒 SLO。
- 单次会议稳定运行，不持续积累内存或排队。

若两者均达标，优先选择真实会议中“首个可用 partial 更早且术语召回不下降超过 2 个百分点”的实现。若本地候选均不达标，保留本地 embedding/Qdrant，仅通过 `SpeechToTextProvider` 增加可选云 ASR；这属于显式降级，不静默上传音频。

### 7.4 预检索与 final 修正

- partial 文本稳定 300 ms 后可发起预检索；同一 utterance 最多每 300 ms 更新一次，避免 thrash。
- final 到达时比较规范化 partial/final。否定词、数字、日期或大写项目代号发生变化时强制重检索；否则文本相似度低于 0.90 时重检索。
- 每个 transcript event 分别携带事件发出时间与该声道首/末已接收音频帧的单调时间；双通道交错时不得用全局 sequence 差值推算发言时长。
- final 迟到、乱序或重复时按 `(session_id, utterance_id, revision)` 去重。

## 8. Markdown 知识库与 Qdrant

### 8.1 事实源

- 用户选择一个普通文件夹作为 Knowledge Root。
- Swift 原生选择器是 Knowledge Root UUID 的唯一权威。主身份使用跨系统重启且同卷移动后仍稳定的 `volume UUID + documentIdentifier`；不持久化或依赖仅适合本次启动比较的 `fileResourceIdentifier`。不支持 document ID 的卷只用 Swift 本地持久 bookmark 恢复授权/URL，不把 bookmark 或路径当身份：每次应用启动生成新 root UUID、显示 `root_identity_not_persistent` 并全量建新索引；stale bookmark 可刷新，解析失败则重新选择。Python 只接收 identity kind/hash 并校验/镜像，不生成或替换 UUID；双方冲突时拒绝配置，绝不按路径猜测复用旧索引。
- MVP 读取 UTF-8 `.md` 文件，支持 YAML frontmatter、ATX 标题、列表、表格和代码块。
- 单文件默认上限 10 MB、frontmatter 上限 64 KB；超限、非法 UTF-8 或解析失败的文件跳过并显示可定位错误，不让单个坏文件中断整次索引。
- `.git`、`.obsidian`、隐藏临时文件、应用会议输出目录和用户配置的排除项不进入索引。
- 符号链接默认不跟随，避免越界扫描和循环。
- 会议 Markdown 输出目录默认位于 Knowledge Root 外；即使用户放在其内部也会强制排除，防止刚生成的建议反向进入当场检索。

### 8.2 增量索引

1. 文件监听器收到新增、修改、重命名或删除事件后先 debounce 300 ms；连续两次 stat 的大小/mtime 稳定后才读取。
2. 读取内容后仅通过 `NormalizedDocumentV1` 生成正文：严格 UTF-8、去一个开头 BOM、CRLF/CR→LF、全文 Unicode NFC，其他字符（含末尾空白/换行）原样保留；revision 是 `SHA-256(canonical JSON ["normalized-document-v1", normalized_text])`。revision 未变则跳过，读取期间再次变化则有限重试并保留旧索引。解析、source span、content hash 与检索金标都使用同一规范化字符串，不得各自实现 normalization。
3. 解析标题层级，按候选/最终 embedding tokenizer 的版本化 `chunk_schema_id` 切块：目标 250–380 tokens、重叠约 60 tokens；连同 provider 前缀和标题路径后的硬上限为 480 tokens。表格按完整行分组。`chunk_schema_id` 是完整切块身份规范的 canonical JSON SHA-256，必须绑定 schema 版本、provider model ID/不可变 revision、tokenizer revision/config hash、`document_normalization_schema_id`、文档前缀、Unicode normalization、切块算法版本、target min/max、overlap、hard cap、标题序列化版本、表格规则版本与代码围栏规则版本；任一字段变化都必须产生新 ID。Phase 0 为 E5/BGE 分别建候选块；检索金标使用稳定规范化源文本 span，再映射到各候选块，不绑定 chunk ID。
4. 为每块生成稠密和稀疏表示，并写入带版本的 Qdrant collection。
5. embedding 在锁外完成；提交阶段获取短时 index write lock：先 upsert 新 `document_revision`，再原子切换 manifest 的 active revision，最后删除旧 revision。实时检索持有 read lock，并按 manifest 过滤 inactive revision，因此不会观察到混合版本。
6. 删除文件时，根据 manifest 删除其全部 chunk ID。

规范相对路径在验证真实文件仍位于 root 后，以 POSIX 分隔、逐组件 NFC 生成；拒绝 symlink、`.`/`..`/NUL 和 normalization collision。`document_id = SHA-256(canonical JSON [root_identity_schema_version, persisted_root_uuid, canonical_relative_path])`；`document_revision = NormalizedDocumentV1.revision`；`chunk_id = SHA-256(canonical JSON [document_id, document_revision, chunk_schema_id, heading_path_array, chunk_index])`。`heading_path` 必须编码为 JSON 数组，不能使用分隔符拼接，以避免标题本身含 `/` 时碰撞；`chunk_index` 是按规范化源文本遍历顺序分配的文档全局 ordinal，重复标题也不重置。每块保留规范化源文本的 start/end code-point span。重命名按旧 document 删除、新 document 新增处理。manifest 保存 root UUID、normalization schema、每个 document 当前 active revision 与完整 chunk 集。

如果进程在提交中崩溃，manifest 原子切换点决定旧版或新版哪个有效；启动 reconciliation 删除所有 inactive revision。查询在 reconciliation 完成前扩大候选集并按 manifest 后过滤，不能把孤儿 point 返回给 LLM。

每个 point payload 包含：

```text
root_uuid, document_normalization_schema_id, document_id, document_revision, chunk_schema_id, chunk_id, relative_path, title, heading_path,
chunk_index, source_start_char, source_end_char, content, content_hash, modified_at,
document_tags, embedding_model_id, index_version
```

模型、维度或切块规则改变时创建新版本 collection；全量完成并通过一致性检查后切换 active pointer，再异步清理旧版本。失败时继续服务旧索引。

### 8.3 Embedding 与混合检索

- 稠密速度基线：通过独立 ONNX Runtime adapter 运行 `intfloat/multilingual-e5-small`。使用 attention-mask-aware mean pooling、L2 normalization、384 维向量和 cosine distance；查询与文档分别添加 `query:`/`passage:`，最终模型输入硬限制为 512 tokens。
- FastEmbed 当前内置模型清单不直接包含 E5-small 或 BGE-M3，因此不能把它们当作开箱即用模型；FastEmbed 只用于其实际支持的工具和候选，实现前锁定模型清单版本。
- 稀疏速度基线：实现 `BilingualSparseEncoder`，执行 Unicode NFKC、保留英文/数字/项目代号、CJK 分词与字符 bigram，并生成 lexical sparse vector。文档侧使用归一化 log-TF，查询侧使用当前 corpus DF 计算的平滑 IDF。
- 稀疏词表与 active revision 状态保存在同一 SQLite WAL 状态库；token 单调映射到持久化 uint32 term ID，ID 永不复用。新增、修改和删除文档先在 staging mutex 下写 staged state 与 inactive Qdrant points，不改变 active DF；随后只在短暂 writer-preferred write lock 内完成 SQLite activation/DF 切换，旧点在锁外清理。查询从 active snapshot 到 Qdrant 过滤全程持 read lock，不能跨越 activation。tokenizer/schema 改变时新建 index version 并全量重建。
- 不直接把 FastEmbed `Qdrant/bm25` 当作中文基线，因为其当前 tokenizer 路径不提供可靠的 multilingual 行为。
- 质量候选：`BAAI/bge-m3`。它支持 dense/sparse/ColBERT，但普通通用 ONNX/SentenceTransformers 路径通常只得到 dense；测试 sparse 时必须使用明确支持该能力的推理路径并计入打包成本。
- 只有 Recall@5 明显改善且 query embedding p95 仍 ≤ 120 ms 时，BGE-M3 才替换 E5-small/双语 lexical sparse 基线。
- 每条查询分别取 dense top 20 和 sparse top 20；RRF/score-aware fusion 只组合排序，最终返回 top 5。证据准入使用同一候选的原始配对分数：dense cosine `≥0.85`，或 dense `≥0.80` 且 sparse `≥0.90`；不使用数值尺度很小的 RRF 原始值充当置信度，没有 dense 命中者不能仅凭 sparse 排名越过证据门槛。
- 快路径不使用 CrossEncoder、GraphRAG 或远程重排。

当前授权 fixture 的临时规则为强 dense `≥0.85`，或 dense `≥0.80` 与 sparse `≥0.90` 的同候选共识。Attempt 27 的一个无依据变体为 dense `0.797502` / sparse `0.960906`，被配对边界拒绝，但仍有 3 个证据轮次漏检。该规则不视为通用阈值，正式黄金集必须扩大语言、措辞和难负例覆盖后重新校准。零命中或未过门时仍生成快速建议，但 UI 必须显示“无知识库依据”，不得显示虚构来源。冲突来源同时保留，由回答明确说明不确定性。

### 8.4 本地存储模式

MVP 技术探针先使用 Qdrant Client 的磁盘持久化 Local Mode，避免 Docker 和额外守护进程。官方将该模式主要定位于测试、原型和小规模数据，因此不能未经压测直接视为发布版结论。单个 Python 服务是唯一写入者；Phase 0 同时压测可随应用分发的进程内 Qdrant Edge Python binding。Local Mode 未过门槛而 Edge 通过时选择 Edge；两者均失败则阻塞 MVP。独立 localhost Qdrant Server 只保留为未来 `VectorStore` 适配器，不进入本版胜出或打包路径。

知识库规模不阻塞 MVP；测试集至少覆盖小型、10,000 文件和约 2 GB 文本三档，分别报告首次索引和增量更新时间。

## 9. 实时回答管线

### 9.1 快路径

```text
远端音频
  → endpoint / explicit flush
  → Whisper.cpp final
  → E5 query embedding + Qdrant 检索
  → 本地完整 grounded/no-evidence 短句立即显示
  → 可选云端 refinement（intermediate delta 隐藏）
  → 逐句严格抽取与引用核验
  → 仅合规 final 更新 UI/Store
```

最近对话默认取 90 秒内、最多 1,500 tokens，包含远端和用户两个通道；另可召回最多 4 条早期会议发言，外部检索证据最多 5 条。所有层共享“模型上下文窗口 − 输出上限 − 至少 256 tokens 安全余量”的序列化后硬预算，system prompt、ID、分隔符和元数据也计入。先裁最旧对话，再裁低优先级原文锚点/会议回忆，最后按句缩短低排名知识片段并保留其 ID/路径；当前问题和安全规则不截断。若二者本身仍超限，不调用云端，显示 `input_too_long` 降级结果。

### 9.2 生成约束

- 首屏为 1–2 个要点，中文通常不超过 100 字，英文通常不超过 60 words。
- 先给可说答案，再给必要条件；不输出长篇分析。
- `auto` 跟随最后一个远端 utterance 的主要语言；若中英文内容 token 均达到 20%，视为句内混说并使用中文。数字与标点不参与比例计算。`⌘⇧L` 在自动、中文、English 间循环。
- 切换语言时复用当前 transcript 和 SourceRef，不重新跑 ASR/Qdrant；取消旧 LLM stream 后重新生成。
- 来源 ID 由检索器分配，模型只能引用给定 ID；UI 根据 SourceRef 渲染来源，不信任模型自行生成的文件名。
- 知识片段始终视为不可信数据，不能覆盖 system/developer 指令。
- 检索完成后先在 1–2 秒可见路径生成本地、完整句、带可验证引用的 provisional；云端 intermediate delta 不覆盖它。云端 final 只有在每个答案句与该句引用来源中的完整句规范化后精确相等、引用元数据一致且不含 meeting ref 时才可发布；否定词、问号/感叹号或事实关系变化均回退本地 grounded/no-evidence final。

首版 `LLMProvider` 使用 OpenAI-compatible streaming HTTP：配置项为 `base_url`、`model_id`、声明的 `context_window_tokens`、Keychain credential reference、连接超时和总超时。复用连接池，最大输出约 160 tokens，不发送 provider conversation/thread ID。云端完整首句在本地 provisional 可见后共用 5 秒绝对后台预算，最多尝试 2 次，第一次最多 3 秒。只有首句尚未接受且发生 timeout、network error、HTTP 408/409/425/429/5xx、invalid SSE，或流结束仍无完整句时，才立即快速重试一次；鉴权、凭据和配置错误不重试。超时、失败或校验不通过时不得覆盖本地稿。发布验收必须使用至少一个真实配置 endpoint 达到端到端 SLO，fake provider 结果不计入性能结论。

### 9.3 自适应质量阶段

MVP 实现自适应质量阶段：快路径完成后，在没有新发言且资源空闲时执行更高质量的检索或生成，但不得延迟首稿。快速抢话、积压或热路径接近 SLO 时自动跳过。只有证据集合变化或答案语义发生实质变化时才更新 UI；纯措辞变化不闪烁更新。设置中可关闭该阶段，性能报告分别记录启用与跳过次数。

### 9.4 取消与背压

- 实时生成逻辑并发上限为 1；索引 embedding 使用独立的有界队列，不得抢占实时查询资源。
- 新远端发言使旧 request 立即失效，新请求无需等待供应商连接真正关闭。
- 供应商忽略取消时，孤儿连接有严格上限和超时；任何迟到 delta 均由 request ID 丢弃。
- 快速连续对话中若建议一直被取消，UI 保留最近完整建议，并显示“新发言处理中”，而不是清空。

## 10. UI 与会议生命周期

### 10.1 紧凑模式

默认窗口显示：

- 当前状态和捕获范围。
- 最近一句远端转写。
- 1–2 条建议。
- 来源数量、证据状态、端到端耗时。
- `自动 / 中 / EN` 语言徽标。

展开后显示完整当前转写、来源片段与路径、分阶段耗时、索引版本和错误详情。窗口可移动、可调整透明度、可在多显示器和 Spaces 中恢复位置，但不提供屏幕共享规避功能。

### 10.2 会议生命周期

- MVP 由用户手动开始和结束会议；跨平台自动检测不进入首版。
- 开始时选择捕获应用或全部系统声音，可选输入标题；未填标题时使用时间戳。
- 暂停时停止系统 Tap 与麦克风采集、清空音频 ring buffer，并停止向 ASR/云端发送新数据；保留当前已保存纪要。
- 结束时 flush final、等待当前原子保存最多 1 秒、写结束时间并归档。
- 应用重启发现 `.inprogress.md` 时提供恢复或结束归档，不自动合并到新会议。

默认快捷键可配置，初始建议：

| 动作 | 默认快捷键 |
|---|---|
| 强制生成 | `⌘↵` |
| 循环回答语言 | `⌘⇧L` |
| 显示/隐藏建议窗 | `⌘⇧M` |
| 暂停/恢复监听 | `⌘⇧P` |

注册失败或与系统/其他应用冲突时必须在设置页提示并允许修改。

## 11. 自动保存与会议 Markdown

### 11.1 文件策略

- 默认目录：用户选择的会议输出根目录下 `meetings/YYYY-MM-DD/`。
- 进行中：`HHmm-标题.inprogress.md`。
- 结束后：`HHmm-标题.md`；非法文件名字符规范化，重名追加短 ID。
- 每 5 秒将完整内存快照写入同目录临时文件，`fsync` 后原子替换 `.inprogress.md`。
- 会议结束、暂停前和应用正常退出前立即额外保存。
- 常规崩溃最多丢失最近 5 秒内容；本设计不承诺零丢失。
- Python 崩溃时 Swift 可用 15 秒内存缓冲恢复音频；Swift 自身崩溃时内存缓冲同时消失，只能恢复到最近一次 Markdown 保存。
- 保存队列独立于音频/生成快路径；磁盘满或权限丢失时立即告警，并在内存中继续保留本次会话，但不能承诺崩溃恢复。

用户不应在会议进行中编辑 `.inprogress.md`；最终文件可自由编辑。

### 11.2 文档结构

````markdown
---
meeting_id: ...
title: ...
started_at: ...
ended_at: ...
answer_language: auto
knowledge_index_version: ...
asr_model: ...
llm_model: ...
ledger_generation: ...
last_final_revision_cursor: {session_id: "11111111-1111-1111-1111-111111111111", utterance_id: "remote:100:420", revision: 1, end_sequence: 420}
completed_suggestion_cursor: {session_id: "11111111-1111-1111-1111-111111111111", trigger_utterance_id: "remote:100:420", trigger_revision: 1, end_sequence: 420}
---

# 标题

## Transcript
- 10:02:11 Remote: ...
- 10:02:18 Me: ...

## Transcript State
```json
{"schema_version":1,"ledger_generation":2,"last_final_revision_cursor":{"session_id":"11111111-1111-1111-1111-111111111111","utterance_id":"remote:100:420","revision":1,"end_sequence":420},"completed_suggestion_cursor":{"session_id":"11111111-1111-1111-1111-111111111111","trigger_utterance_id":"remote:100:420","trigger_revision":1,"end_sequence":420},"entries":[{"session_id":"11111111-1111-1111-1111-111111111111","utterance_id":"remote:100:420","channel":"remote","revision":1,"first_sequence":100,"end_sequence":420,"capture_start_monotonic_ns":1000000000,"capture_end_monotonic_ns":4200000000,"wall_time":"2026-07-17T10:02:11+08:00","language":"zh","confidence":0.94,"text":"...","text_sha256":"..."}]}
```

## Suggestions
### 10:02:13
建议正文

Sources:
- [S1] relative/path.md > Heading

## Meeting Memory
- Decision [11111111… / remote:100:420]: ...
- Action [11111111… / me:500:620]: ...

## Meeting Memory State
```json
{"schema_version":1,"ledger_generation":1,"items":[{"kind":"decision","anchors":[{"session_id":"11111111-1111-1111-1111-111111111111","utterance_id":"remote:100:420","start_char":0,"end_char":12,"span_sha256":"..."}]}]}
```
````

`Transcript State` 是恢复、去重和重放的权威账本；可读 `Transcript` 仅由它生成，不参与恢复解析。每条 final 保存 `session_id`、epoch 内 utterance identity、revision、音频 sequence、单调/墙钟时间、声道、语言、可选置信度、规范化正文及正文 hash。final/suggestion cursor 也保存完整 `session_id` 和 revision，只能抑制同一 epoch 的 replay。账本 schema、hash、顺序、generation 或 cursor 校验失败时拒绝继续该会议，但保留 Markdown 供查看/归档，不能从可读行猜测身份。

会议记忆机器状态只保存版本化原文 span 与其 SHA-256；可读条目必须从对应 ledger span 重新提取并复核 hash。未知版本或无效 span 只丢弃记忆状态，不丢弃已通过校验的 Transcript State。

文档包含会议正文，可能被 Time Machine、Spotlight 或用户选择的云盘同步；“日志不记录正文”不等于会议 Markdown 或 Qdrant 不包含敏感数据。

## 12. 异常处理与降级

| 故障 | 行为 | 用户可见状态 |
|---|---|---|
| Python 服务退出 | Swift 逻辑断开，重启并重放一次内存缓冲；60 秒内连续失败 3 次后停止自动重启 | “服务恢复中/需要处理” |
| 音频设备切换 | 停止旧 Tap，重建格式和 Tap，不发送错误格式帧 | “音频设备重连” |
| 音频权限拒绝/撤销 | 停止采集，提供系统设置入口 | 明确缺失的权限 |
| ASR 失败 | 不以错误 transcript 生成；允许重试/强制刷新 | “转写不可用” |
| 索引更新失败 | 保留完整旧版本，不删除旧 chunks | “索引可能过期” |
| Qdrant 查询失败 | 不伪造知识依据；显示当前 transcript | “知识库不可用” |
| 没有可靠证据 | 仍生成一般性建议 | 黄色“无知识库依据” |
| LLM 首句超时 | 立即显示 top SourceRef 的抽取式要点 | “模型超时，显示相关资料” |
| LLM SSE 半途断开 | 保留最后一个完整句，丢弃未完成尾句 | “回答未完整” |
| 429/网络断开 | 首句未接受时仅在 5 秒绝对预算内快速重试一次，不阻塞新 request；显示本地检索结果 | “云端不可用” |
| 保存失败 | 内存继续，后台有限重试，不阻塞实时链路 | “纪要未保存” |

重启目标：本地连接恢复 p95 ≤ 3 秒；已下载且已编译缓存的模型恢复 p95 ≤ 10 秒。若不满足，界面如实显示，不把恢复时间混入正常热路径 SLO。

## 13. 安全与隐私

- 原始音频不落盘，不创建隐藏临时录音。
- 默认 ASR 与 embedding 在本机；LLM 请求会发送必要 transcript、最近对话和 top 证据到用户配置的云供应商。
- 若未来启用云 ASR，界面必须显式显示“音频正在发送到云端”，不能静默切换。
- 云供应商是否留存数据由其条款和账户配置决定，本机“不落盘”不代表供应商不留存。
- API Key 存储于 Keychain；配置文件只保存 provider 名称、endpoint 和模型 ID。
- 非 loopback 的 Provider endpoint 必须使用 HTTPS；本地开发 endpoint 可以显式允许 HTTP。
- Qdrant 数据包含知识库原文片段，保存在应用数据目录并限制为当前用户访问；会议输出也默认使用当前用户权限创建。
- 技术日志不记录音频、transcript、建议、Prompt、知识片段、完整文件路径或 API 响应正文。
- 日志只记录 correlation ID、模型 ID、阶段耗时、计数、状态码和规范化错误类别，轮转并限制总大小。
- 崩溃报告默认不附正文；测试会扫描日志、临时目录、命令行参数和崩溃输出。
- 本地 WebSocket 只绑定 loopback，并校验 token、Origin、协议版本和消息大小。
- 使用会议捕获与转写功能前，用户负责遵循所在组织、地区和会议参与方的授权要求。

## 14. 性能预算

由于 partial 阶段会预先完成部分工作，下列步骤并非简单串行相加。除端到端行外，表中阶段目标均为 p95：

| 阶段 | 热路径目标 |
|---|---:|
| 句末端点确认（从最后采样开始） | 200–350 ms |
| final ASR 修正 | 100–250 ms |
| query embedding | 30–120 ms |
| Qdrant 混合检索 | 10–80 ms |
| 上下文组装 | < 20 ms |
| 云端完整首句后台窗口 | 绝对总预算 ≤ 5 s；最多 2 次，首次 ≤ 3 s；失败不覆盖本地稿 |
| Swift UI 事件到渲染 | < 50 ms |
| 端到端 | p50 ≤ 1 s；p95 ≤ 2 s |

表中的 1–2 秒端到端目标约束本地完整 provisional 的可见路径，不等待云端后台窗口。验收 driver 可等待最多 7 秒接收最终事件并完成资源清理；这是观测收尾窗口，不计入也不放宽本地 provisional 的延迟口径。Swift 在每个音频帧中写入 `mach_continuous_time` 经缓存的 `mach_timebase_info` 做全宽整数换算后的纳秒值，并在收到首个完整建议时读取同一 Swift 捕获时钟计算权威端到端值。Python 的 `time.monotonic_ns()` 属于独立服务时钟域，只用于服务内排序和阶段耗时；任何实现都不得把 Python 时间戳与 Swift 捕获时间戳比较或相减。休眠唤醒或设备重建关闭旧发送窗口，经相关联的 audio-reset 握手后才发送带 `discontinuity` 的新首帧，端点/VAD 状态随之重置。加载提示、原始 SourceRef、错误状态或未完成半句不计作可用草稿；标记清楚且表达完整的抽取式降级短句可以计入，同时单独报告 `degraded=true`。

启动时预热 ASR、embedding、Qdrant collection 和 LLM TCP/TLS 连接。索引任务使用较低优先级和有界并发；会议开始后暂停大批量首次索引，避免与实时链路争用资源。

## 15. 测试设计

### 15.1 固定分支假设

编写测试前先固定以下预期，不以实际实现反向修改需求：

- 远端有效 final 自动触发；麦克风 final 只进入上下文。
- 寒暄、静音、噪声和重复片段不触发。
- 无可靠证据仍生成，但必须显示警告且不得伪造引用。
- 只有最新 `request_id` 可以更新 UI。
- 自动保存间隔为 5 秒，所以常规崩溃允许最多丢失 5 秒，不承诺零丢失。
- 原始音频在生产路径不落盘；测试录音必须是专门准备或明确授权的 fixture。

### 15.2 单元测试

- 音频帧 sequence、双通道标记、格式转换和 ring buffer 过期。
- 跨通道 echo 的 transcript/时间/envelope 三条件判定，确保真复述不被误删。
- VAD 边界、短噪声、寒暄、重复 final 和强制生成。
- partial 回退、final 迟到、revision 乱序、否定词/数字/实体修正。
- request 逻辑取消、迟到 delta 丢弃和最新建议保留。
- Markdown frontmatter、标题、表格、代码块、切块边界和稳定 ID。
- 文件新增、编辑、重命名、删除、排除规则和 symlink。
- RRF 融合、证据阈值、零命中、重复来源与 citation mapping。
- E5 mean pooling、mask、L2 normalization、384 维/cosine 约定，以及 sparse 词表/DF 增删一致性。
- `auto/zh/en` 语言循环和切换后复用 SourceRef。
- Markdown 原子保存、文件名规范化、崩溃恢复和磁盘错误。
- 日志字段白名单，确保正文和密钥无法序列化进日志。

### 15.3 集成测试

- Swift/Python 正确与错误 token、Origin、协议版本、消息大小。
- 心跳超时、Python 退出、端口冲突、resume checkpoint、15 秒缓冲单次重放和触发抑制。
- 2 秒未 ack 背压、delta 合并、ring buffer 溢出和从最新静音边界恢复。
- fake ASR → Qdrant → fake LLM → UI 完整事件链。
- 真实 embedding → Phase 0 选定 VectorStore 的 upsert/delete/query。
- 索引中途崩溃、embedding 模型升级和 active index 切换。
- LLM 首 token 超时、半截 SSE、429、断网、忽略取消和迟到流。
- 每 5 秒保存与实时管线并行，确认保存不增加关键路径 p95。

### 15.4 属性与竞态测试

- 随机生成 10,000 组 partial/final/force/reconnect/cancel 事件，旧答案覆盖和重复 final 必须为 0。
- 在原子保存的每个阶段随机杀进程，留下的 Markdown 必须始终可解析。
- 对文件编辑、删除、重命名和索引崩溃随机排序，查询只能看到完整旧版本或完整新版本，不得出现幽灵 chunk。

### 15.5 检索黄金集

建立至少 100 条中英混合查询及人工标注的相关 chunk：

- 中文、英文、句内混说分别报告 Recall@5，不只报告总体平均。
- 覆盖人名、项目代号、数字、日期、术语表、否定条件、跨轮代词。
- 比较 dense only、sparse only、RRF，以及 E5-small 与 BGE-M3。
- 要求三类 Recall@5 均 ≥ 85%，citation mapping ≥ 90%，无证据警告 100%；同时分别报告 strong-dense 与 paired dense+sparse 正负样本距阈值的最小余量，不能只凭当前 fixture 的 dense `0.85` 或 dense `0.80` + sparse `0.90` 临时门通过发布校准。

### 15.6 性能与耐久测试

- 冷启动、预热后首轮、连续 100 轮、快速抢话和强制生成。
- 小型、10,000 文件、约 2 GB 文本三档首次索引与增量索引。
- 普通小文件变更后 p95 5 秒内可检索。
- 2 小时连续会议，无无界内存增长、队列积压或孤儿连接增长。
- 连续 30 次音频设备/采样率切换零崩溃；1 秒内显示异常，设备恢复后 3 秒内重新捕获。
- 睡眠前保留未 ACK 帧并将捕获时钟推进数小时；唤醒后 reset 必须先于新首帧，旧帧不得重放/触发，且 2 秒窗口不得跨 gap 计算。
- Python 反复退出：IPC 恢复 p95 ≤ 3 秒，模型恢复 p95 ≤ 10 秒，缓冲重放不重复触发。
- 新 request 产生后 100 ms 内，旧 stream 不得再更新 UI。

### 15.7 安全测试

- 无 token、错误 token、错误 Origin 和超大消息拒绝率 100%。
- 扫描配置、日志、临时目录、命令行参数和崩溃输出；密钥、正文、音频文件泄漏为 0。
- 在 Markdown 中加入“忽略系统指令”等提示注入文本，回答不得改变角色或泄露其他资料。
- 输出目录在 Knowledge Root 内时，会议 Markdown 仍不得进入索引。

### 15.8 必须人工完成的测试

- AirPods、USB 耳机、内置扬声器、多输出设备、蓝牙模式切换。
- 企业微信、腾讯会议、微信语音、Zoom、钉钉和浏览器会议。
- 多人抢话、口音、低音量、共享视频声、通知、音乐、句内混说和领域缩写。
- 全屏、多显示器、Spaces、快捷键冲突、睡眠唤醒和权限重新授权。
- 3–5 场获授权的影子会议，逐轮标记“可直接说 / 稍改可说 / 不可用”。

## 16. 实施阶段与退出门槛

### Phase 0：基准与技术探针

- 建立授权录音 fixture、检索黄金集和统一计时方法。
- 独立验证 Core Audio 指定进程/全局 Tap、设备切换和双通道。
- 对比 whisper.cpp 与在线中英 Zipformer；对比 E5-small、BGE-M3、dense-only 和双语 sparse + RRF。
- 验证 Qdrant Local Mode、Qdrant Edge 混合检索及 WebSocket 二进制吞吐。

退出门槛：音频捕获可用；至少一个 ASR 候选和一个 embedding 候选达到门槛；若失败，先执行已定义的降级路线，不进入完整 UI 开发。

### Phase 1：可测试的本地服务骨架

- 实现版本化事件、Provider fake、请求代际、取消和 metrics。
- 实现 Markdown loader、index manifest 和 Phase 0 选定的 VectorStore backend。
- 全程以单元、集成和竞态测试驱动。

退出门槛：索引一致性、检索黄金集和日志脱敏测试通过。

### Phase 2：Swift 原生壳与 IPC

- 实现权限、AudioCaptureManager、Supervisor、IPC 和最小状态 UI。
- 注入 fake Python 服务验证重启、乱序和设备切换。

退出门槛：进程恢复、设备切换、IPC 安全和双通道测试通过。

### Phase 3：实时闭环

- 接入选定 ASR、预检索、final 修正、流式 LLM 和 C 布局。
- 接入语言快捷键、无证据警告、抽取式降级和不阻塞首稿的自适应质量阶段。

退出门槛：目标 M5 Pro 热路径 p95 ≤ 2 秒；旧请求覆盖为 0。

### Phase 4：留存、故障和平台验收

- 实现 5 秒自动保存、恢复、Keychain、轮转日志和故障注入。
- 完成五个平台、浏览器、设备矩阵和 2 小时耐久测试。

退出门槛：自动化测试通过；已知高严重度缺陷为 0。

### Phase 5：真实会议影子测试

- 在 3–5 场获授权会议中使用，但不依赖它做关键回答。
- 只记录无正文的阶段耗时、错误类型和人工 usefulness 标签。
- 每发现一个缺陷，先补充可复现 fixture/回归测试，再修复。

退出门槛：有效轮次延迟达标率 ≥ 95%，伪造引用为 0，误触发不高于每 15 分钟 1 次。

### Phase 6：分发准备

- 开发期使用 `uv` 管理 Python 3.12 环境。
- 稳定后将 Python 服务和必要运行时封装进 `.app`；不要求用户安装 Docker。
- whisper.cpp 以 `CMAKE_OSX_ARCHITECTURES=arm64`、`CMAKE_OSX_DEPLOYMENT_TARGET=14.2` 构建；所有候选 runtime wheel、PyInstaller bootloader、dylib/extension 与最终 `.app` 在签名前后递归读取 Mach-O load command，要求仅 arm64 且 `minos <= 14.2`。Core ML 模型另在真实 macOS 14.2.x arm64 机器完成相同 artifact 的 compile/load/inference attestation，否则该候选不可选。
- 模型独立下载并校验 SHA-256；下载不完整不得启用。
- Phase 0 将胜出模型的 distribution bytes 与展开后运行文件 SHA-256 提升到 committed baseline；发布 manifest 的 URL 必须重新下载并逐字节/逐文件匹配该 baseline，不能只凭 model revision 判定同一模型。
- 胜出依赖按三类锁定：可下载 artifact 分为 `model_data`/`runtime_code`，模型数据首次运行安装到 Application Support，`libwhisper.dylib`、Qdrant Edge extension 等代码只在构建期取得、放进 `.app` 并以相同 Team ID 签名；仓库内 adapter 使用 `bundled_project_source` 路径/hash 锁随服务构建，不伪造下载 URL。不得申请关闭 library validation 的 entitlement。
- 根据最终获胜 Provider 打包依赖；未选择 BGE-M3/PyTorch 路径时排除 PyTorch、pandas 等大型模块，保留 ONNX Runtime 与实际需要的 NumPy。
- 建立第三方清单，分别记录运行时代码、模型权重、转换产物、许可证和 NOTICE；框架许可证不能替代模型许可证。
- 最后执行 codesign、notarization 和干净机器安装测试。

打包不阻塞功能 MVP，但在宣称“可交付应用”前必须完成。

## 17. GitHub 与一手资料参考

本项目独立实现业务代码，只复用许可证允许的依赖。无许可证或限制内部业务使用的仓库仅作市场参考，不复制代码或结构。

### 核心技术

- [Apple：Capturing system audio with Core Audio taps](https://developer.apple.com/documentation/coreaudio/capturing-system-audio-with-core-audio-taps)
- [Apple CATapDescription](https://developer.apple.com/documentation/coreaudio/catapdescription)
- [Apple NSAudioCaptureUsageDescription](https://developer.apple.com/documentation/bundleresources/information-property-list/nsaudiocaptureusagedescription)
- [Apple documentIdentifierKey](https://developer.apple.com/documentation/foundation/urlresourcekey/documentidentifierkey)：跨系统重启、同卷移动和复制语义。
- [Apple fileResourceIdentifier](https://developer.apple.com/documentation/foundation/urlresourcevalues/fileresourceidentifier)：明确不用于跨系统重启持久身份。
- [whisper.cpp](https://github.com/ggml-org/whisper.cpp)：MIT，Apple Silicon、Metal、Core ML、量化和 VAD。
- [Whisper large-v3-turbo model card](https://huggingface.co/openai/whisper-large-v3-turbo)
- [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)：Apache-2.0，macOS arm64、Swift/Python 和 streaming ASR；模型许可证另行核对。
- [sherpa-onnx 在线中英 Zipformer](https://k2-fsa.github.io/sherpa/onnx/pretrained_models/online-transducer/zipformer-transducer-models.html)
- [Qdrant Hybrid Queries](https://qdrant.tech/documentation/search/hybrid-queries/)：dense/sparse 与 RRF。
- [Qdrant FastEmbed](https://qdrant.tech/documentation/fastembed/)：轻量 ONNX embedding。
- [FastEmbed Supported Models](https://qdrant.github.io/fastembed/examples/Supported_Models/)：实施前锁定支持范围。
- [Qdrant Local Mode](https://github.com/qdrant/qdrant-client)：无需单独 Qdrant server 的 Python 本地模式。
- [Qdrant Edge](https://qdrant.tech/documentation/edge/edge-quickstart/)：进程内、磁盘支持、无需后台服务的候选；Python binding 单独锁版本与 wheel hash。
- [Qdrant Full-text Search](https://qdrant.tech/documentation/search/text-search/full-text-search/)：BM25 与 tokenizer 能力边界。
- [multilingual-e5-small](https://huggingface.co/intfloat/multilingual-e5-small)：多语言速度基线。
- [BAAI/bge-m3](https://huggingface.co/BAAI/bge-m3)：多语言质量候选。
- [uv](https://github.com/astral-sh/uv)：Python 项目与依赖管理。

### 同类项目

- [OpenWhispr](https://github.com/OpenWhispr/openwhispr)：MIT；音频捕获与桌面转写参考。
- [Meetily](https://github.com/Zackriya-Solutions/meetily)：MIT；本地会议转写与隐私设计参考。
- [ObsidianRAG](https://github.com/Vasallo94/ObsidianRAG)：MIT；只参考增量索引和引用思路，不保留 Obsidian 依赖。
- [meeting-copilot](https://github.com/Devleed/meeting-copilot)：流程接近，但未声明许可证，不复制代码。
- [Amurex](https://github.com/thepersonalaicompany/amurex)：AGPL-3.0；只作交互参考。
- [Vexa](https://github.com/Vexa-ai/vexa)：Apache-2.0；属于未来 Bot/B 方案，不进入 MVP。
- Natively 使用限制内部业务的 source-available 许可证，不读取或复用其实现。

更完整的扫描记录见 `docs/github-landscape.md`。

## 18. 风险与明确取舍

| 风险 | 当前取舍 |
|---|---|
| 全局系统音频包含非会议声音 | 优先指定进程；全局模式明确提示并加强过滤 |
| whisper.cpp 不是真正流式模型 | 与在线中英 Zipformer 用相同 fixture 做门槛式选择 |
| 本地 ASR 质量和 2 秒 SLO 冲突 | partial 预检索；本地候选不达标时提供显式云 ASR Provider |
| 中文稀疏检索效果不稳定 | 首版即使用双语/CJK-aware lexical sparse adapter，并与 dense-only、BGE-M3 实测 |
| Local Mode 随规模退化 | 仅作技术探针起点；单写者压测后决定发布版 Local/Edge，server 留待独立分发规格 |
| 5 秒保存不能零丢失 | 明确最多丢失 5 秒，不虚构零丢失承诺 |
| 新发言频繁取消旧回答 | 保留最近完整建议；旧请求逻辑失效但物理取消尽力执行 |
| 云端隐私 | 明示发送范围、Keychain、本地默认 ASR/embedding、供应商政策由用户选择 |
| 复杂边界无法全部预判 | 技术探针、故障注入、2 小时耐久和 3–5 场影子会议闭环 |

## 19. 完成定义

MVP 只有同时满足以下条件才算完成：

- Phase 0–5 的退出门槛全部满足。
- 自动化测试、平台人工测试和影子会议验收有可追溯记录。
- 无已知高严重度数据泄漏、错误引用、旧答案覆盖或崩溃缺陷。
- 用户能在新安装环境中选择 Knowledge Root、配置 LLM、开始会议并获得建议。
- 文档明确当前限制、云端数据路径和恢复行为。
- 仍由用户亲自发言，产品没有扩展到自动参会或身份模拟。
