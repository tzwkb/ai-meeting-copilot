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
        HK[全局快捷键]
        UI[紧凑可展开建议窗]
        AT --> RB
        MIC --> RB
    end

    subgraph Service[本地智能服务 · Python asyncio]
        IPC[WebSocket Gateway\n令牌 / 协议版本]
        ASR[本地 ASR\npartial / final / VAD]
        ORCH[实时协调器\n预检索 / 修正 / 取消]
        RET[Qdrant 混合检索]
        LLM[云端 LLM\n流式快速回答]
        STORE[会议 Markdown\n每 5 秒原子保存]
        IDX[Markdown 增量索引]
        EMB[本地 Embedding]
        IPC --> ASR --> ORCH
        ORCH --> RET --> LLM
        ORCH --> STORE
        LLM --> STORE
    end

    KR[普通 Markdown Knowledge Root\nVS Code / 任意编辑器] --> IDX --> EMB --> Q[(本地 Qdrant\n派生检索索引)]
    Q --> RET
    RB -->|二进制音频帧| IPC
    HK -->|控制消息| IPC
    LLM -->|回答 / 来源 / 延迟| UI
    SUP -.监管.-> IPC

    classDef native fill:#172554,stroke:#2563eb,color:#ffffff,stroke-width:2px
    classDef service fill:#064e3b,stroke:#059669,color:#ffffff,stroke-width:2px
    classDef source fill:#581c87,stroke:#9333ea,color:#ffffff,stroke-width:2px
    classDef index fill:#7c2d12,stroke:#ea580c,color:#ffffff,stroke-width:2px
    class AT,MIC,RB,SUP,HK,UI native
    class IPC,ASR,ORCH,RET,LLM,STORE,IDX,EMB service
    class KR source
    class Q index
```

## 两条链路

### 后台索引链路

Markdown 是人工维护的唯一事实源。索引器只处理发生变化的文件，生成稠密与稀疏表示后更新 Qdrant。模型或切块规则变化时构建完整新索引，再原子切换。

### 会议实时链路

ASR 在讲话期间产生 partial，协调器提前检索；final 到达后只在文本发生重要变化时修正检索。LLM 首个完整短句立即显示，不等待全文。系统声音触发建议，麦克风只补充上下文。

## 关键边界

- Swift：音频、权限、快捷键、UI、Python 生命周期。
- Python：ASR、索引、检索、LLM、Markdown 自动保存。
- Qdrant：可重建的本地检索副本，不是人工编辑的数据源。
- 云端：首版只有 LLM 必需；启用云 ASR 时必须显式提示。
- 留存：原始音频不落盘；会议正文每 5 秒保存为 Markdown。
