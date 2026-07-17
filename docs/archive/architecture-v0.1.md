# AI Meeting Copilot 架构图 v0.1

状态：历史讨论稿；最终版本见 `docs/architecture.md` 和开发设计规格。

```mermaid
%%{init: {"theme":"base","themeVariables":{"background":"#050816","primaryTextColor":"#f8fafc","primaryBorderColor":"#94a3b8","lineColor":"#e2e8f0","clusterBkg":"#0f172a","clusterBorder":"#64748b","titleColor":"#f8fafc","edgeLabelBackground":"#0f172a"}}}%%
flowchart TB
    subgraph Update[后台更新链路：不占用会议响应时间]
        O[Markdown Knowledge Root\n唯一事实源] --> W[文件监听与增量索引]
        W --> P[解析 Markdown\n标题 / Frontmatter / 表格]
        P --> C[按标题切块]
        C --> E[本地 Embedding\n+ 稀疏关键词]
        E --> Q[(本地 Qdrant\n检索索引副本)]
        Q --> H[(会前热缓存\n当前项目与最近事实)]
    end

    subgraph Live[会议快路径：目标 1–2 秒出现草稿]
        A[会议系统音频] --> S[流式 ASR\npartial + final]
        S --> T[有效发言过滤与滚动上下文]
        T -->|讲话中预检索| R[并行检索]
        H --> R
        Q --> R
        R --> B[Top 3–5 片段\n带来源与更新时间]
        B --> L[低延迟 LLM API\n流式生成]
        L --> U[置顶建议窗\n先显示 1–2 句]
        U --> M[用户判断并亲自发言]
    end

    classDef source fill:#312e81,stroke:#c4b5fd,color:#ffffff,stroke-width:3px
    classDef process fill:#172554,stroke:#60a5fa,color:#ffffff,stroke-width:2px
    classDef index fill:#064e3b,stroke:#34d399,color:#ffffff,stroke-width:3px
    classDef input fill:#422006,stroke:#fbbf24,color:#ffffff,stroke-width:2px
    classDef output fill:#7c2d12,stroke:#fb923c,color:#ffffff,stroke-width:3px
    class O source
    class W,P,C,E,S,T,R,B,L process
    class Q,H index
    class A input
    class U,M output
```

## 两个核心概念

- **Markdown Knowledge Root 是事实源**：人直接编辑的 Markdown 是最终版本，可使用 VS Code 或任意编辑器维护。
- **Qdrant 是检索索引**：保存 Markdown 片段的可搜索副本、向量和元数据。它类似图书馆目录，不是另一本需要维护的笔记库。

Markdown 文件变化后，后台索引器按文件路径和内容哈希更新 Qdrant；会议期间应用只查询 Qdrant 和会前热缓存，因此不会临时扫描整个 Knowledge Root。

## 快路径预算

| 阶段 | 目标预算 |
|---|---:|
| ASR 终句稳定 | 100–250 ms |
| 查询向量与关键词 | 30–120 ms |
| 本地 Qdrant 检索 | 10–80 ms |
| 上下文组装 | <20 ms |
| LLM 首 token | 300–900 ms |
| 首句草稿 | 约 0.6–1.5 s |

预算需要在目标 Mac 和实际 API 上压测后确认。
