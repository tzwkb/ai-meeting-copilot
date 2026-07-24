# AI Meeting Copilot 架构图

状态：与 `docs/superpowers/specs/2026-07-17-ai-meeting-copilot-design.md` 同步。
范围：人工参会、实时建议；不包含虚拟形象、声音克隆或自动发言。

```mermaid
%%{init: {"theme":"base","themeVariables":{"background":"#ffffff","primaryTextColor":"#111827","primaryBorderColor":"#334155","lineColor":"#334155","clusterBkg":"#f8fafc","clusterBorder":"#64748b","edgeLabelBackground":"#ffffff"}}}%%
flowchart TB
    subgraph Native[macOS 原生端 · SwiftUI]
        AT[Core Audio Process Tap\n系统声音]
        MIC[AVAudioEngine\n用户麦克风]
        RB[(15 秒内存音频缓冲)]
        SUP[服务监管\n权限 / 心跳 / 重启]
        KC[Keychain\nAPI credential]
        HK[全局快捷键]
        UI[紧凑可展开建议窗]
        AT --> RB
        MIC --> RB
    end

    subgraph Service[本地智能服务 · Python asyncio]
        IPC[WebSocket Gateway\n令牌 / 协议版本]
        ASR[Whisper.cpp 本地 ASR\nlarge-v3-turbo q5_0 / Metal\nendpoint / flush 转写]
        ORCH[实时协调器\n预检索 / 修正 / 取消]
        MM[本地会议记忆\n最近窗口 / 旧发言检索 / 抽取锚点]
        RET[混合检索\nscore-aware RRF 排序\n强 dense 或 dense+sparse 共识门]
        FAST[本地完整 provisional\n1–2 秒可见\n证据摘录 / 无证据提示]
        LLM[无状态 DeepSeek\n5 秒绝对预算 / 最多 2 次\n首次最多 3 秒]
        GUARD[发布门\n完整句 + 严格抽取支持\nfinal / refinement]
        STORE[会议 Markdown\n每 5 秒原子保存]
        IDX[Markdown 增量索引]
        EMB[本地 E5 ONNX\nmultilingual-e5-small]
        IPC --> ASR --> ORCH
        ORCH <--> MM
        ORCH --> RET
        RET --> FAST
        RET --> LLM --> GUARD
        ORCH --> STORE
        GUARD --> STORE
    end

    KR[普通 Markdown Knowledge Root\nVS Code / 任意编辑器] --> IDX --> EMB --> Q[(qdrant-client-local\n本地派生检索索引)]
    Q --> RET
    RB -->|二进制音频帧| IPC
    KC -->|一次性 stdin envelope| SUP
    HK -->|控制消息| IPC
    FAST -->|首个可说的完整句| UI
    GUARD -->|通过校验的最终稿 / 修订| UI
    SUP -.监管.-> IPC

    classDef native fill:#172554,stroke:#2563eb,color:#ffffff,stroke-width:2px
    classDef service fill:#064e3b,stroke:#059669,color:#ffffff,stroke-width:2px
    classDef source fill:#581c87,stroke:#9333ea,color:#ffffff,stroke-width:2px
    classDef index fill:#7c2d12,stroke:#ea580c,color:#ffffff,stroke-width:2px
    class AT,MIC,RB,SUP,KC,HK,UI native
    class IPC,ASR,ORCH,MM,RET,FAST,LLM,GUARD,STORE,IDX,EMB service
    class KR source
    class Q index
```

## 两条链路

### 后台索引链路

Markdown 是人工维护的唯一事实源。索引器只处理发生变化的文件，用 E5 ONNX 生成稠密表示，并生成双语词法稀疏表示后更新 `qdrant-client-local`。模型或切块规则变化时构建完整新索引，再原子切换。RRF 融合分只决定候选顺序，不代表证据可信度。当前临时证据门为：原始 E5 dense cosine `≥0.85` 可单独通过，或 dense `≥0.80` 且同一候选的 sparse 分数 `≥0.90` 时通过；sparse-only 候选不能成为证据。查询诊断使用单次进程内随机密钥 HMAC，只记录不可逆查询指纹、索引快照指纹和同一候选的配对分数。

### 会议实时链路

当前 source-debug ASR 是未量化的 Whisper.cpp `large-v3-turbo` Metal：采用五路 beam search，并在启动时从知识库 Markdown 的文件名、标题和技术标识符生成有界本地术语提示；20 ms 音频帧先在内存中累积，只在 endpoint 或 flush 时执行一次转写。麦克风使用更严格的近端语音门限；低信息短句、静音幻觉及与系统音频相关的跨轨回声在发布前丢弃，不进入 UI、纪要或会议上下文。协调器检索完成后在 1–2 秒可见路径发布本地完整 provisional：有证据时给出带 `S` 引用的有界摘录，无证据时明确提示先核对问题范围。云端完整首句共用 5 秒绝对后台预算，最多尝试 2 次，第一次最多 3 秒；只有在首句尚未接受且发生 timeout、network error、HTTP 408/409/425/429/5xx、invalid SSE，或流结束仍无完整句时，才立即快速重试一次，鉴权、凭据和配置错误不重试。流式 delta 不覆盖本地稿；只有完整句、引用元数据一致，且每句能在命中原文中严格抽取匹配的云端 final/refinement 才能发布。云端超时、失败或校验不通过时继续保留本地稿。验收 driver 可等待最多 7 秒接收最终事件并完成清理，但该收尾窗口不放宽本地 provisional 的 1–2 秒可见性口径。系统声音触发建议，麦克风只补充上下文。

云端 LLM 不保存会话状态。Python 每次重新组装“当前问题 + 最近 90 秒 + 命中的早期发言 + 本地验证过的原文锚点 + Qdrant 外部知识”。旧发言索引只在内存中，Python 重启后从最近一次 `.inprogress.md` 内版本化 `Transcript State` 权威账本重建；可读 Transcript 只是派生视图，模型建议不自动成为事实记忆。`S1…` 只代表外部知识，`M1…` 只代表本次会议早期发言。

## 关键边界

- Swift：音频、权限、快捷键、UI、Python 生命周期。
- Python：ASR、索引、检索、LLM、Markdown 自动保存。
- Qdrant：当前选用 `qdrant-client-local` 作为可重建的外部知识检索副本，不保存会议记忆。
- 云端：首版只有 LLM 必需；启用云 ASR 时必须显式提示。
- 留存：原始音频不落盘；会议正文每 5 秒保存为 Markdown。
- 密钥：Swift 从 Keychain 读取，以一次性子进程 stdin envelope 注入 Python 内存，不进入 WebSocket 配置、命令行或日志。
