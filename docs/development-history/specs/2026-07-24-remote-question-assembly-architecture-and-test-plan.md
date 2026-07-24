# Remote 连续问题组装：完整架构与开发后测试计划

- 状态：Implemented（本地 P0）
- 日期：2026-07-24
- 适用项目：AI Meeting Copilot
- 目标读者：产品、Python 服务端、Swift 客户端、测试与发布负责人
- 实施状态：核心链路、Swift UI 门禁、持久化与自动化测试已完成；跨版本协议协商、授权真人录音语料和生产灰度仍属于发布前硬化项
- 验证报告：`docs/reports/2026-07-24-remote-question-assembly-validation.md`

## 1. 摘要

当前 remote 语音在约 500 ms 静音处可能被 ASR 拆成多个 final transcript。系统会把每个 final 当成独立问题，导致：

1. 第一段提前触发检索和生成；
2. 第二段只用自身文本检索，完整问题中的关键词关系丢失；
3. 模型只能从 `recent_turns` 猜测两段是否相连；
4. 第一段旧回答可能暂留在界面；
5. 三段及以上问题没有统一处理机制；
6. 对话历史可能只记录最后一个碎片，而不是完整问题。

本方案新增 `RemoteQuestionAssembler`，先将 1～N 段 remote final 组装为带版本的 `AssembledQuestion`，再让检索、提示词、生成、UI 和持久化共同消费同一个问题版本。

核心原则：

- 先组装，再执行权威检索和生成；
- 使用确定性规则判断“同一轮面试官发言”，不把判断责任交给大模型；
- 第一段允许预取检索，但不能作为后续版本的权威上下文；
- 每次追加片段都会增加问题版本并取消旧版本任务；
- `ME` 侧确认的独立发言是硬边界；
- AI 旧回复不参与拼接、检索或提示词上下文；
- ASR 断句阈值只做小幅、数据驱动的调整，不能替代问题组装；
- 完整 UI 和历史记录能力通过 bundled Protocol v1 assembly extension 交付；原生 App 与内嵌 Python 服务必须原子升级。

### 1.1 实施结果

本次实际落地：

- `RemoteQuestionAssembler`：1～N 段组装、确定性边界、版本、封口与上限；
- 完整 `assembled_question` 同时进入知识库检索、meeting recall、提示词和语言判断；
- remote 音频活动在长片段尚未产生 partial/final 时保持问题开放；
- remote 音频活动不能越过 30 秒 `max_span`，持续噪声不会无限延长开放问题；
- 追加片段立即取消旧 request，旧 revision 不得发布或持久化；
- 独立 `ME` final 立即构成硬边界，回声 `ME` 仍由既有过滤层排除；
- Swift reducer 使用 request ID + assembly ID/revision 双门禁，assembly-aware
  `retrieval started` 原子更新门禁，旧 revision 不能先污染 request ID；
- Markdown suggestion state 和可读区保存完整问题；
- 音频主测试覆盖 300～2200 ms 停顿、三段问题、长片段无 partial、真实 `ME`、串音，以及本机 TTS + 真实 Whisper.cpp。

实施偏差：

- 未新增独立 `question_assembly` 消息；assembly 三元组作为
  `retrieval_status` / `suggestion_*` 的可选完整字段发送；
- 因 v1 解码器严格拒绝未知字段，旧 App 与新服务不能混跑。本地打包必须同时重编译两端；
- 未实现跨版本协商、shadow feature flag 和 `UNCERTAIN` 双检索；当前 P0 在无硬边界且窗口内时按同一面试官发言批次合并；
- 已加入两个公开授权真人来源作为诊断，但尚无覆盖多说话人、口音和设备的代表性面试 corpus。

## 2. 背景与现状

### 2.1 当前链路

```mermaid
flowchart LR
    A["remote 音频"] --> B["ASR endpoint<br/>约 500 ms 静音"]
    B --> C["final transcript"]
    C --> D["Coordinator"]
    D --> E["仅使用当前 final 检索"]
    D --> F["PromptAssembler<br/>current utterance + recent turns"]
    E --> F
    F --> G["生成回复"]
    G --> H["Swift UI"]
```

当前相关实现：

- `python-service/src/copilot_service/orchestration/coordinator.py`
  - 当前 final transcript 直接触发上下文准备和生成；
  - 检索输入使用当前 `event.text`；
  - 新 remote speech 会使活跃生成失效；
  - `ME` final 写入会议记忆，但不触发回答。
- `python-service/src/copilot_service/generation/prompt.py`
  - 提示词要求回答“当前问题”；
  - `recent_turns` 可提供上下文，但没有权威的完整组装问题；
  - 不包含历史 AI 回复。
- `python-service/src/copilot_service/runtime.py`
  - 历史实现的自动生成额外等待约 50 ms 已改为与 assembler 的 400 ms grace 共用同一配置值。
- 当前 ASR endpoint 静音阈值约 500 ms。
- `contracts/protocol-v1.md`
  - v1 严格拒绝未知消息类型和未知字段；
  - 已有 request ID 最新请求门禁，但没有问题组装事件或版本。

### 2.2 失败示例

面试官实际说：

> 你平时是怎么自己挖掘 Alpha 的？停顿后继续：从数据选择到最终判断能否提交，具体流程是什么？

ASR 可能产生：

```text
segment 1: 你平时是怎么自己挖掘 Alpha 的
segment 2: 从数据选择到最终判断能否提交，具体流程是什么
```

当前系统可能：

1. 用 segment 1 检索并开始回答；
2. 用 segment 2 单独重新检索；
3. 模型自行猜测 segment 2 是否延续 segment 1；
4. 第二次回答替换第一次回答；
5. RAG 未必召回“完整自制流程”知识。

提示词可以降低生成层误判，但无法修复第二次检索已经使用错误查询的问题。

## 3. 目标与非目标

### 3.1 目标

1. 正确处理 1～N 段 remote final 组成的同一轮问题。
2. 使用完整 `assembled_question` 同时驱动：
   - 知识库向量检索；
   - 会议记忆检索；
   - 提示词与语言判断；
   - UI 当前问题显示；
   - 最终会话历史持久化。
3. 新片段到达时，旧问题版本的检索、生成、UI 更新和持久化全部失效。
4. 不将真实候选人的 `ME` 发言、扬声器串音或 AI 历史回复错误拼入问题。
5. 兼顾低延迟：单段问题不应因防碎片机制产生明显额外等待。
6. 提供可复现、无真实等待的自动化测试和真人场景验收矩阵。

### 3.2 非目标

- 不在本次方案中重写 ASR 引擎或标点模型。
- 不引入云端 LLM 作为每个片段的边界分类器。
- 不把 AI 历史回复加入模型上下文。
- 不对 raw transcript 做破坏性合并；原始片段仍是审计依据。
- 不把相隔很久、已被候选人回答过的问题强行拼接。
- 不增加新的 v1 消息类型；assembly 字段以 App/服务原子升级的协议扩展交付。

## 4. 已讨论建议的最终决策

| 建议 | 决策 | 原因 |
|---|---|---|
| 只修改提示词，提醒模型问题可能被截断 | 保留，但仅作为生成层防线 | 无法修复错误的 RAG 查询 |
| 将第一段和第二段拼接后再检索、生成 | 采用 | 检索与模型必须看到同一个权威问题 |
| 无条件拼接最近两段 remote | 拒绝 | 会污染真正独立的新问题 |
| 用规则判断是否属于同一问题 | 采用 | 可解释、低延迟、可测试 |
| 用 LLM 判断每次边界 | P0 不采用 | 增加延迟、成本、隐私风险和不确定性 |
| 支持三段及以上 | 采用 | 使用 1～N 片段状态机，不写死为两段 |
| 将静音阈值从 500 ms 大幅提高 | 拒绝 | 会普遍增加单段问题延迟，且不能解决所有碎片 |
| 在真实录音验证后小幅提高至 650～700 ms | 条件采用 | 仅当数据显示可明显降低假切分且延迟可接受 |
| 把 AI 上一条回复带入下一次请求 | 拒绝 | 容易自我强化幻觉；问题完整性应由组装层保证 |
| 保留真实 `ME` 发言作为后续上下文 | 采用 | 真实面试中追问常依赖候选人的上一轮回答 |
| 新片段到达后继续展示旧答案 | 修改 | 同一问题修订时旧答案应标记过期或隐藏 |
| 第一段检索结果可直接复用 | 仅允许预取 | 最终权威检索必须以最新完整文本重跑 |
| 只改 Python，不改 UI/协议 | 不作为完整交付 | 会继续显示最后碎片，历史也可能不一致 |

## 5. 总体架构

```mermaid
flowchart TB
    ASR["SpeechPipeline<br/>raw partial/final"] --> FILTER["现有语义、噪声与回声过滤"]
    FILTER --> ASM["RemoteQuestionAssembler<br/>1..N 片段、状态、版本"]
    ASM --> PRE["可取消的第一段检索预取"]
    ASM --> CTX["Authoritative Context Builder<br/>完整 assembled_question"]
    CTX --> RAG["知识库检索"]
    CTX --> MEM["会议记忆检索"]
    RAG --> GEN["PromptAssembler + Generator"]
    MEM --> GEN
    ASM --> GEN
    GEN --> GATE["Latest Assembly Revision Gate"]
    GATE --> IPC["Protocol v1 assembly extension"]
    IPC --> UI["Swift Reducer / Overlay"]
    GATE --> STORE["封口后的持久化"]
```

### 5.1 组件职责

#### SpeechPipeline

- 继续负责音频、ASR partial/final、endpoint、基础噪声和回声判断。
- 对通过能量阈值的 remote 音频帧发出内容无关的 activity 信号，使长片段在 final 到达前不会被计时器错误封口。
- 不负责判断多个 final 是否构成同一轮问题。

#### RemoteQuestionAssembler

- 只消费通过上游过滤的 remote final；
- 保存当前开放问题的 1～N 个片段；
- 根据确定性规则返回 `STARTED`、`APPENDED` 或 `DUPLICATE`，并用 reason code 解释边界；
- 管理 grace timer、late-continuation window、封口原因和问题版本；
- 不执行知识库检索，不调用 LLM。

#### Coordinator

- 以 `(assembly_id, assembly_revision, request_id)` 调度检索和生成；
- 每次追加片段时取消旧版本任务；
- 只允许最新版本发布 UI 事件和持久化；
- 在 `ME` 独立发言、会话重置、暂停或结束时封口或取消。

#### Context Builder

- 使用完整 `assembled_question.text`：
  - 生成 embedding；
  - 查询外部知识库；
  - 查询 meeting memory；
  - 构造最终 `GenerationRequest`。
- 从 `recent_turns` 中排除所有组成问题的原始 segment，防止重复。

#### Swift 客户端

- 显示完整组装问题；
- 根据 `assembly_id + revision` 处理 provisional、superseded 和 sealed 状态；
- 丢弃旧问题版本事件；
- 对同一问题的旧回答明确标记为过期，不作为有效答案继续展示。

## 6. 领域模型

已新增：

`python-service/src/copilot_service/orchestration/question_assembly.py`

### 6.1 Question segment

实现直接保存不可变的 `TranscriptEvent`，没有复制出第二套 segment DTO。

要求：

- `text` 保留经过现有过滤后的 final 文本；
- 时间来自 capture monotonic clock；
- 同一个 `utterance_id + transcript_revision` 重放必须幂等；
- 冲突重放不得覆盖已经接受的片段。

### 6.2 AssembledQuestion

```python
@dataclass(frozen=True)
class AssembledQuestion:
    assembly_id: str
    revision: int
    session_id: UUID
    segments: tuple[TranscriptEvent, ...]
    text: str
    state: AssemblyState
    opened_service_monotonic_ns: int
    last_observed_service_monotonic_ns: int
    seal_reason: SealReason | None
```

约束：

- 内部 `revision`（在线上字段映射为 `assembly_revision`）从 1 开始，每追加一个片段递增；
- `text` 按 segment 顺序拼接；
- 仅归一化片段间空白，不臆造问号或新语义；
- `segments` 不可为空；
- `SEALED` 后不可追加。

### 6.3 AssemblyDecision

```python
class AssemblyAction(Enum):
    STARTED = "started"
    APPENDED = "appended"
    DUPLICATE = "duplicate"

@dataclass(frozen=True)
class AssemblyUpdate:
    action: AssemblyAction
    reason_code: str
    question: AssembledQuestion
    sealed_previous: AssembledQuestion | None
```

日志和指标只记录 reason code、时间桶、片段数和状态，不记录真实转写文本。

### 6.4 GenerationRequest 扩展

```python
@dataclass(frozen=True)
class GenerationRequest:
    assembled_question: str
    assembly_id: str
    assembly_revision: int
    current_utterance: str
    recent_turns: tuple[...]
    recalls: tuple[...]
    sources: tuple[...]
```

其中：

- `assembled_question` 是回答和语言判断的权威输入；
- `current_utterance` 仅用于追踪最后触发片段，不可替代完整问题；
- 不增加 AI 历史回复字段。

## 7. 状态机

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> COLLECTING: remote final / 创建 revision 1
    COLLECTING --> COLLECTING: continuation / revision + 1
    COLLECTING --> GENERATING: grace 到期
    GENERATING --> GENERATING: continuation / 取消旧版本并 revision + 1
    COLLECTING --> SEALED: ME、超时、上限、强制封口
    GENERATING --> SEALED: ME、late window 到期、会话结束
    SEALED --> COLLECTING: 新 remote final
    COLLECTING --> IDLE: reset / cancel
    GENERATING --> IDLE: reset / cancel
```

### 7.1 IDLE

- 没有开放的 remote 问题。
- 新 remote final 创建新的 `assembly_id` 和 revision 1。

### 7.2 COLLECTING

- 等待短暂 grace，允许后续片段合并；
- 可以启动第一段检索预取；
- 不允许将 provisional 回答持久化为最终问答。

### 7.3 GENERATING

- 已对当前 revision 开始权威检索或生成；
- 在 late-continuation window 内仍可追加新片段；
- 追加时旧任务立即失效，使用新 revision 重跑完整检索与生成。

### 7.4 SEALED

- 当前问题不再接受片段；
- 最新有效回答才可作为最终记录持久化；
- 下一段 remote final 创建新 assembly。

## 8. 同一问题判定规则

判断目标不是语言学意义上的“同一句”，而是“候选人尚未回答前，同一轮面试官希望一起得到回答的发言批次”。

### 8.1 默认参数

| 参数 | 初始值 | 可配置范围 | 语义 |
|---|---:|---:|---|
| `assembly_initial_grace_ms` | 400 | 200～800 | 第一段 final 后开始权威生成前的短等待 |
| `assembly_strong_merge_gap_ms` | 700 | 400～1000 | 无硬边界时，高置信合并的片段间隔 |
| `assembly_continuation_window_ms` | 1800 | 1000～2500 | 允许 late continuation 修订旧答案的最长间隔 |
| `assembly_max_segments` | 4 | 2～8 | 单个问题允许的最大片段数 |
| `assembly_max_span_ms` | 30000 | 1800～30000 | 从第一段开始到最后一段结束的硬上限 |
| `assembly_max_question_tokens` | 256 | 128～512 | 防止错误累积和上下文滥用 |

边界语义：

- `gap <= threshold` 属于阈值内；
- `gap > threshold` 属于阈值外；
- overlap 导致负 gap 时按 0 处理；
- 时间判断仅使用 capture monotonic 值，不混用 Python 服务时钟或 wall clock。

### 8.2 决策顺序

规则必须按以下顺序执行，先命中的规则立即返回。

#### A. 硬新边界：必须 START_NEW

1. `session_id` 改变；
2. 已确认的独立 `ME` 发言出现在两段 remote 之间；
3. gap 大于 `assembly_continuation_window_ms`；
4. 追加后超过最大 segment 数、最大总跨度或最大 token 数；
5. 会话 pause、stop、reset、capture discontinuity；
6. 当前 assembly 已封口。

注意：

- 原始麦克风 partial 不能直接作为硬边界；
- 扬声器外放可能被麦克风收录，必须先经过现有回声/串音判断；
- 只有“确认不是 remote 回声的独立 ME 发言”才封口。

#### B. 强 continuation：APPEND

在不存在硬边界时，满足任一条件：

1. `gap <= assembly_strong_merge_gap_ms`；
2. 前一段具有明显未完成结构；
3. 当前段以明显延续词开头；
4. 当前段是对前一段条件、范围或步骤的补充。

中文延续词示例：

```text
以及、还有、然后、另外、具体来说、比如、也就是说、从……到……、
那如果、那么、其中、包括、为什么、怎么判断、最后
```

英文延续词示例：

```text
and, also, then, specifically, for example, in that case,
what about, how do you, why, including, finally
```

延续词只是正向信号，不能覆盖硬边界。

#### C. 同一发言批次：APPEND

即使前一段语法完整，只要：

- 没有独立 ME 发言；
- 仍在 continuation window 内；
- 两段构成面试官连续提出的多问；

则可以合并。例如：

```text
你为什么选择这个数据集？
你又是怎么控制换手率的？
```

这不是污染，而是同一轮多子问题；模型应一次回答所有具体子问题。

#### D. 不确定：P0 默认 APPEND

不满足硬边界，也没有强 continuation 信号时：

- 候选人尚未说话：轻微偏向 APPEND，以免丢失完整问题；
- 已出现独立 ME 发言：必须 START_NEW；
- P0 使用 `same_interviewer_batch` reason code 并 APPEND；
- 可选双检索留作后续 shadow 数据显示 false-merge 明显时再启用；
- 最终提示词只能收到一个权威 assembled question。

### 8.3 标点策略

- ASR 自动问号、句号仅为弱信号；
- 问号不能强制封口；
- 没有问号也不能强制合并；
- 不在组装时补写标点。

### 8.4 规则判定伪代码

```python
def decide(open_question, next_segment, independent_me_seen):
    if hard_boundary(open_question, next_segment, independent_me_seen):
        return START_NEW

    gap_ms = capture_gap_ms(open_question.last_segment, next_segment)

    if gap_ms <= strong_merge_gap_ms:
        return APPEND

    if looks_incomplete(open_question.text):
        return APPEND

    if starts_with_continuation_marker(next_segment.text):
        return APPEND

    if same_interviewer_batch(open_question, next_segment):
        return APPEND

    return APPEND  # P0: same_interviewer_batch
```

`looks_incomplete`、`starts_with_continuation_marker` 和 `same_interviewer_batch` 必须是本地、确定性、可测试函数。P0 不调用 LLM，也不执行双检索分类。

## 9. 端到端时序

### 9.1 单段问题

1. remote final 到达；
2. 创建 assembly revision 1；
3. 立即启动可取消的检索预取；
4. 等待最多 400 ms grace；
5. 没有新片段，使用完整文本进行权威检索和生成；
6. 1800 ms late window 到期且期间没有 remote speech activity，或出现硬边界后封口；
7. 最新回答持久化。

显式增加的等待上限为 400 ms，而不是原来的 50 ms。检索预取与等待并行，降低体感损失。

### 9.2 两段或多段问题

1. segment 1 创建 revision 1；
2. segment 2 的语音在窗口内开始；即使该段很长且 ASR 没有 partial，remote activity 也会延后封口；
3. segment 2 final 到达后按 capture gap 判定；
4. assembler 返回 APPEND，创建 revision 2；
5. 取消 revision 1 的上下文、生成和持久化资格；
6. 以 `segment 1 + segment 2` 重跑权威检索和生成；
7. segment 3 到达时重复相同过程；
8. 达到封口条件后只保存最终 revision。

remote activity 只延长 continuation timer，不放宽 `assembly_max_span_ms`。如果持续语音或
噪声到达绝对上限，当前问题以 `MAX_SPAN` 封口，防止永久开放。

### 9.3 第一段已经生成出部分答案

- 同一 assembly 的新 revision 到达：
  - UI 将旧答案标记为 superseded 或暂时隐藏；
  - 旧 stream 后续 delta 全部丢弃；
  - 旧回答不得进入最终历史；
  - 新版本显示“问题仍在继续，正在更新回答”一类非内容状态。
- 新 assembly 到达：
  - 上一问题已封口的最终回答可以保留；
  - 新问题进入正常 processing。

### 9.4 候选人开始回答

确认的独立 ME 发言到达时：

1. 当前 assembly 立即封口；
2. 已有完整可见建议则冻结该版本，不再被后台 quality pass 改写；
3. 尚无有效建议则取消未完成生成，避免候选人说话时 UI 继续跳动；
4. ME final 写入 meeting memory，供下一轮追问使用；
5. ME 发言本身不触发回答。

这是测试者只说 remote、用户麦克风全程静音与真实面试的主要区别：真实场景存在明确的回答边界、上下文和潜在回声，需要纳入组装状态机。

## 10. 检索设计

### 10.1 权威查询

`Coordinator._context_for_final` 应改为接收 `AssembledQuestion`，上下文缓存键至少包含：

```text
(assembly_id, assembly_revision, normalized_assembled_text)
```

以下输入必须完全一致：

- embedding query；
- 外部知识库 query；
- meeting memory recall query；
- `GenerationRequest.assembled_question`。

### 10.2 第一段预取

- revision 1 可立即预取，隐藏 400 ms grace 的部分延迟；
- 若没有追加片段，预取结果可升级为权威结果；
- 若发生追加，旧预取结果只能被取消或丢弃；
- 禁止把旧结果与新结果未经版本校验直接混合。

### 10.3 后续可选：不确定边界双检索

P0 未实现本节。若 shadow 标注数据显示默认合并产生明显 false merge，可仅对不确定边界启用：

```text
query A = 最新当前片段
query B = 候选完整 assembled text
```

随后使用现有 score-aware RRF 融合，并记录：

- 是否触发双检索；
- 最终采用的 assembly decision；
- 额外延迟；
- 不记录原始文本。

### 10.4 recent_turns 去重

组装问题中的每个 `utterance_id + transcript_revision` 都必须从 `recent_turns` 排除。只排除最后一段会造成：

```text
recent_turns: 第一段
assembled_question: 第一段 + 第二段
```

从而重复加权第一段。

保留：

- 不属于当前 assembly 的真实 remote 历史；
- 真实 ME 历史；
- 必要的会话摘要。

排除：

- 当前 assembly 的全部组成片段；
- AI 旧回复；
- 已标记为噪声或回声的内容。

## 11. 提示词设计

### 11.1 系统指令新增语义

提示词应明确：

1. `<assembled_question>` 是需要回答的权威当前问题；
2. 它可能由 1～N 个 ASR 片段组成；
3. 应回答其中全部具体子问题；
4. 不要从无关 recent turns 中臆造缺失问题；
5. ASR 可能缺标点，但不得因此虚构事实；
6. 知识库内容不足时应诚实、简洁，不编造“个人流程”。

### 11.2 用户消息结构

```xml
<assembled_question assembly_id="..." revision="...">
  完整组装后的问题
</assembled_question>

<question_segments_untrusted>
  仅用于追踪的原始片段，可选
</question_segments_untrusted>

<recent_turns>
  不含本问题片段，不含 AI 回复
</recent_turns>

<retrieved_knowledge>
  与完整问题匹配的知识
</retrieved_knowledge>
```

原始 segment 区域如无生成价值可完全不发送，避免重复。若发送，必须标记为不可信数据，防止 prompt injection。

### 11.3 上下文预算

裁剪优先级：

1. `assembled_question`：不可裁剪；
2. 高分知识库召回；
3. 最近真实 ME/remote 上下文；
4. 较老 meeting memory；
5. 低分召回。

语言选择应依据完整 assembled question，而不是最后一个碎片。

## 12. 并发、取消与幂等

### 12.1 任务主键

所有异步任务必须绑定：

```text
assembly_id
assembly_revision
request_id
session_id
```

发布前同时校验四者仍为 active。

### 12.2 失效条件

以下事件使旧任务失效：

- assembly 追加新 segment；
- 创建新 assembly；
- 独立 ME 发言；
- pause、stop、reset、session 切换；
- 用户显式重新生成；
- 服务关闭。

失效范围：

- embedding；
- 外部 RAG；
- meeting recall；
- generation stream；
- adaptive quality pass；
- UI delta；
- suggestion persistence。

### 12.3 幂等

- 相同 final 重放：不增加 segment，不增加 revision；
- 相同 IPC 事件重放：Swift reducer 状态不变；
- 相同最终 revision 重复完成：最多持久化一次；
- 冲突重放：记录结构化错误并丢弃，不覆盖已接受内容。

### 12.4 Timer 生命周期

grace timer 和 late-window timer 在以下情况必须取消：

- assembly 被替换；
- pause/stop/reset；
- `Coordinator.aclose()`；
- session 断开；
- 测试 teardown。

测试必须使用 fake monotonic clock，不使用真实 `sleep`。

## 13. 持久化与历史

### 13.1 双层数据

保留两个层次：

1. 原始 transcript ledger
   - 每个 ASR final 独立保存；
   - 不修改原始 `utterance_id`、revision 和 capture time。
2. 逻辑问答历史
   - 一个 sealed assembly 对应一个完整问题；
   - 只关联最终有效建议。

### 13.2 Provisional 策略

推荐：

- UI 可以显示 provisional 回答；
- late-continuation window 未结束前不做最终 suggestion commit；
- 若问题追加，新 revision 直接淘汰旧 provisional；
- sealed 后才写入最终问答历史。

若现有存储必须提前写入，则记录必须包含：

```text
assembly_id
assembly_revision
status = provisional | final | superseded
```

且查询历史时默认排除 `superseded`。首选仍是延迟最终提交，减少垃圾记录。

### 13.3 恢复语义

- 崩溃后 raw transcript 可恢复；
- 未 sealed 的 provisional answer 不恢复为最终答案；
- sealed assembly 与最终 suggestion 必须原子关联或可幂等重建；
- 恢复过程不得把两个 session 的片段合并。

## 14. IPC Protocol v1 assembly extension

### 14.1 已实施线格式

没有增加独立消息类型。以下三个既有事件可携带完整的 assembly 三元组：

```text
assembly_id
assembly_revision
assembled_question
```

适用事件：

- `retrieval_status`
- `suggestion_delta`
- `suggestion_final`

三个字段必须同时出现或同时缺失：

- `assembly_id`：1～128 字符；
- `assembly_revision`：正整数；
- `assembled_question`：1～4096 字符。

既有无 assembly 字段的 canonical fixture 仍然合法；部分字段、未知字段、零或负 revision 仍严格拒绝。

### 14.2 消费门禁

`retrieval_status(status="started")` 同时建立：

```text
active request_id
active assembly_id
active assembly_revision
active assembled_question
```

客户端必须把这四项作为一次 reducer action 处理；禁止先无条件更新 request ID，再单独
校验 assembly revision，否则迟到的旧 `started` 可能污染当前 request gate。

Swift reducer 仅接受 request ID 与 assembly ID/revision 均匹配的 suggestion。相同 assembly 的更高 revision 会：

1. 立即使旧 request 和旧答案失效；
2. 从当前 conversation history 删除旧 revision；
3. 用新的完整问题驱动后续 final；
4. 丢弃迟到的旧 revision delta/final。

### 14.3 兼容与部署约束

v1 解码器严格拒绝未知字段，因此旧 App 会拒绝带 assembly 字段的新事件。本次采用 bundled lockstep 发布：

- Native App 和内嵌 Python 服务必须同时重新编译、打包和替换；
- 禁止新旧二进制混跑；
- 当前没有运行时协议协商或自动回退；
- 如果未来要支持独立升级两端，应新增真正的 Protocol v2/subprotocol negotiation，本次不伪装成已完成。

### 14.4 严格验证

- assembly 三元组 all-or-none；
- revision 必须为正整数；
- ID 与文本有长度上限；
- Python 与 Swift 均拒绝部分 provenance 和未知字段；
- 原始 transcript 仍逐段发送，assembly 字段不覆盖审计记录。

## 15. Swift UI 行为

### 15.1 状态模型

建议 reducer 使用：

```swift
struct ActiveQuestion {
    let assemblyID: String
    let revision: Int
    let text: String
    let state: AssemblyState
    let requestID: String?
}
```

### 15.2 展示规则

| 场景 | UI 行为 |
|---|---|
| 第一段 collecting | 显示问题文字和 processing |
| 同一问题追加片段 | 原位更新为完整问题 |
| 旧答案已出现后又追加 | 旧答案淡出/标记过期，显示 updating |
| 旧 revision delta 晚到 | 静默丢弃 |
| 新 assembly 开始 | 上一 sealed 答案可保留，新问题进入 processing |
| ME 开始回答 | 冻结有效答案，停止后台改写 |
| assembly sealed | 写入一次完整问答历史 |

### 15.3 可访问性

- 不应让 VoiceOver 把每个 token delta 都重复朗读；
- question revision 更新应作为一次合并后的状态通知；
- “答案已更新”状态不应冒充答案正文；
- 不用颜色作为过期状态的唯一提示。

## 16. 静音阈值与延迟策略

### 16.1 初始发布

- ASR endpoint 保持 500 ms；
- 自动生成 grace 从约 50 ms 调整为可配置的 400 ms；
- 同时启动检索预取；
- 使用 1800 ms late continuation window 支持生成开始后的修订。

### 16.2 何时调整 endpoint

仅在真实、已同意使用的录音回放数据证明以下条件同时成立时，把 endpoint 调到 650～700 ms：

1. 假切分率显著下降；
2. 单段问题首个 final 延迟仍通过发布门槛；
3. 没有明显增加长问题尾部等待；
4. 500、650、700 ms 经过同一组离线 fixture 对比。

不建议直接升到 1000 ms 以上。

### 16.3 延迟预算

新增规则层本身：

- 单事件 CPU p95 小于 5 ms；
- 不包含网络检索时间；
- 显式 grace 增量 p95 不超过 500 ms；
- 不放宽现有首个可见建议和完整建议发布门槛。

## 17. 配置

P0 已通过不可变 `QuestionAssemblyConfig` 集中默认值和范围校验，并允许测试注入：

```text
assembly_initial_grace_ms
assembly_strong_merge_gap_ms
assembly_continuation_window_ms
assembly_max_segments
assembly_max_span_ms
assembly_max_question_tokens
```

当前没有暴露用户可编辑的 profile 字段或 feature flag；生产打包使用版本固定默认值。后续若要灰度，应再加入：

```text
question_assembly_enabled
assembly_uncertain_dual_retrieval_enabled
```

现有实现已经满足无效值 fail fast、fake clock 可注入和生产默认值随版本固定。

## 18. 可观测性与隐私

### 18.1 指标

P0 已使用内容无关的 `MetricRecord` 记录：

```text
stage=question_assembly, status=<reason_code>, item_count=<revision>
stage=question_assembly_seal, status=<seal_reason>, item_count=<revision>
```

聚合计数、gap bucket、stale-drop 计数和 shadow 对比面板属于后续生产遥测工作。

### 18.2 日志

允许：

- session 的非敏感关联 ID；
- assembly ID、revision、request ID；
- segment 数；
- gap bucket；
- decision reason；
- 取消阶段和耗时。

禁止：

- 原始问题全文；
- 候选人发言全文；
- AI 回复全文；
- 知识库正文；
- 凭据、Authorization、Cookie。

### 18.3 诊断样本

只有明确同意的测试 fixture 可以保存文本，并与生产遥测隔离。人工标注至少包含：

```text
expected_assembly_id
expected_segment_grouping
independent_me_boundaries
language
pause_duration
speaker_output_mode
```

## 19. 故障与降级

| 故障 | 降级行为 |
|---|---|
| assembler 内部异常 | 当前 final 单独成题；不得把任意历史拼入 |
| 超过 segment/span/token 上限 | 封口旧 assembly，当前片段创建新 assembly |
| 第一段预取失败 | 完整问题继续执行正常权威检索 |
| 权威 RAG 失败 | 使用完整问题和可用 meeting context 生成，并保持现有错误提示策略 |
| generation 取消不及时 | latest revision gate 丢弃所有迟到结果 |
| App/服务 assembly contract 不一致 | 阻止混合打包；本次不支持跨版本回退 |
| UI 重连 | 以服务端最新 active/sealed assembly snapshot 恢复 |
| 持久化失败 | UI 可继续，但不把未写成功状态伪装为已保存 |

## 20. 开发拆分

### Phase A：领域模型与规则

新增：

- `python-service/src/copilot_service/orchestration/question_assembly.py`
- fake clock 友好的 timer abstraction 或注入式 scheduler。

修改：

- orchestration model exports；
- runtime config。

交付：

- 纯单元测试覆盖状态机和所有边界。

### Phase B：Coordinator、检索与生成

修改：

- `coordinator.py`
- generation request/model；
- `prompt.py`
- meeting memory 调用；
- suggestion persistence。

交付：

- 完整 assembled text 驱动检索和生成；
- revision cancellation；
- 所有 constituent segment 从 recent turns 去重。

### Phase C：Protocol extension 与 Swift UI

修改：

- protocol contract 和 schema；
- Python IPC 编解码；
- Swift IPC 模型；
- suggestion reducer；
- conversation history mapping。

交付：

- full question 原位更新；
- superseded answer 不再作为有效答案；
- assembly provenance 的 Python/Swift 严格编解码与 latest-revision 测试；
- 打包时强制 App/服务同版；跨版本协商留作后续。

### Phase D：遥测、灰度与阈值校准

- shadow mode 只计算 assembly decision，不改变回答；
- 对标注 fixture 统计 false split / false merge；
- 开启 feature flag；
- 完成真人场景和长稳测试；
- 数据支持时再评估 650～700 ms endpoint。

## 21. 开发后测试前提

以下假设必须在写测试前固定；若实现改变，先更新本文，不能把预期改成迁就实现。

1. ASR 标点不可靠，问号不是硬边界。
2. remote 通道没有可靠的面试官 diarization。
3. 两段 remote 的 gap 使用同一 capture monotonic clock 计算。
4. 不比较 Swift capture clock 与 Python service monotonic/wall clock。
5. 独立 ME 发言是硬边界；被判定为 remote 回声的 ME 音频不是。
6. 默认参数为 400 / 700 / 1800 ms，最大 4 段、30 秒、256 tokens。
7. 阈值使用 `<=` 包含边界，`>` 才超界。
8. raw transcript ledger 保持逐段，不被组装结果覆盖。
9. AI 回复永远不进入 assembly、RAG query、recent turns 或 meeting recall query。
10. existing request ID stale-event gate 继续有效，并叠加 assembly revision gate。
11. 所有 timer 测试使用 fake clock，不使用 wall-clock sleep。
12. 完整功能使用 bundled v1 assembly extension；无 assembly 字段的旧 fixture 保持有效，带字段时双方必须同版。

## 22. 自动化测试文件规划

测试投入按以下优先级分配：

1. 真实面试风格音频输入和端到端回放；
2. 音频经过 ASR、回声判断、组装、检索、生成和 UI 的跨层集成；
3. 随机竞态、长稳和设备差异；
4. 纯规则单元测试。

单元测试用于准确定位阈值和状态机错误，但不能替代音频验收。功能发布结论必须以音频经过真实生产链路后的结果为主，不能只向 Coordinator 注入人工 transcript 就宣称通过。

### 新增

- `python-service/tests/unit/orchestration/test_question_assembly.py`
- `python-service/tests/unit/orchestration/test_question_assembly_coordinator.py`
- `python-service/tests/integration/speech/test_real_interview_audio.py`
- `python-service/tests/integration/speech/test_local_tts_real_asr.py`
- `python-service/tests/integration/speech/test_public_human_real_asr.py`

PCM fixture 在测试中确定性生成；本机真实 ASR fixture 包括 macOS `say` 临时合成语音，
以及保存在 Git 忽略目录、带来源/许可/哈希记录的公开授权真人诊断音频。

### 修改

- `python-service/tests/unit/generation/test_prompt.py`
- `python-service/tests/unit/ipc/test_messages.py`
- `python-service/tests/unit/storage/test_meeting_store.py`
- `python-service/tests/integration/speech/test_pipeline.py`
- `native/Packages/MeetingCopilotKit/Tests/CopilotFeatureTests/SuggestionReducerTests.swift`
- `native/Packages/MeetingCopilotKit/Tests/CopilotIPCTests/ControlMessageContractTests.swift`
- 在现有 v1 contract 测试中增加 assembly provenance 的严格编解码测试。

## 23. 单元测试：RemoteQuestionAssembler

| ID | 场景 | 操作 | 预期 |
|---|---|---|---|
| QA-U001 | 单段问题 | 输入一个 remote final，推进 fake clock | revision 1；完整文本不变；最终 sealed |
| QA-U002 | 两段短停顿 | 第二段在 700 ms 内到达 | APPEND；revision 2；顺序正确 |
| QA-U003 | 三段问题 | 三段均在窗口内 | 同一 assembly；revision 3 |
| QA-U004 | 四段上限 | 输入四段合法片段 | 同一 assembly；revision 4 |
| QA-U005 | 第五段 | 已有四段后输入第五段 | 旧 assembly 封口；第五段创建新 assembly |
| QA-U006 | span 精确边界 | 总跨度恰为 30000 ms | 允许合并 |
| QA-U007 | span 超界 | 总跨度为 30001 ms | 旧 assembly 封口；新建 |
| QA-U008 | token 精确边界 | 合并后恰为 256 tokens | 允许合并 |
| QA-U009 | token 超界 | 合并后超过 256 tokens | 不污染旧问题；当前段新建 |
| QA-U010 | 独立 ME 边界 | 两段间插入确认的 ME final | 两个 assembly |
| QA-U011 | 回声 ME | 两段间出现 echo-classified ME | 不作为硬边界 |
| QA-U012 | session 改变 | 下一段 session ID 不同 | 必须新建 |
| QA-U013 | reset | collecting 时 reset | timer 取消；回到 IDLE |
| QA-U014 | capture discontinuity | 断点后继续输入 | 旧 assembly 封口 |
| QA-U015 | gap 700 ms | 精确到边界 | 强 APPEND |
| QA-U016 | gap 701 ms | 无其他 continuation 信号 | 进入后续规则，不误当强合并 |
| QA-U017 | gap 1800 ms | 有 continuation 信号 | 允许 APPEND |
| QA-U018 | gap 1801 ms | 任意文本 | START_NEW |
| QA-U019 | 问号弱信号 | 第一段以 `?` 结束，第二段 300 ms 后到达 | 仍可 APPEND |
| QA-U020 | 无问号 | 完整问题后 2200 ms 才来下一段 | 两个 assembly |
| QA-U021 | 两个完整子问题 | 无 ME、窗口内连续发问 | 同一发言批次 |
| QA-U022 | 中文延续词 | 第二段以“具体来说”开始 | APPEND |
| QA-U023 | 英文延续词 | 第二段以 “and how” 开始 | APPEND |
| QA-U024 | 中英混合 | 两段分别中英文且连续 | 不因语言切换强制分割 |
| QA-U025 | 上游 filler | filler/noise 已被过滤 | assembler 不观察到该事件 |
| QA-U026 | 重复 final | 同一 utterance/revision 重放 | 幂等，无 revision 增长 |
| QA-U027 | 冲突重放 | 同一键但文本不同 | 丢弃并记录错误，不覆盖 |
| QA-U028 | final 后 revision | RevisionPolicy 收到同 utterance 新 revision | 上游拒绝，不进入 assembler |
| QA-U029 | grace 取消 | 追加片段后旧 grace timer 触发 | 不启动旧 revision 生成 |
| QA-U030 | pause/close | 活跃 timer 时关闭 | 无泄漏、无后续回调 |
| QA-U031 | force seal | 显式生成/封口 | 最新 revision sealed |
| QA-U032 | 内部异常 | rule function 抛错 | fail-safe：当前 final 单独成题 |
| QA-U033 | 遥测隐私 | 执行各种决策 | metric/log 不含原始文本 |

## 24. 单元测试：PromptAssembler

| ID | 场景 | 预期 |
|---|---|---|
| QP-U001 | 单段 assembled question | 存在权威 `<assembled_question>` |
| QP-U002 | 2、3、4 段 | 文本顺序和空白归一化准确 |
| QP-U003 | constituent 去重 | 所有本问题片段不出现在 `recent_turns` |
| QP-U004 | 无关历史 | 非本问题的真实 ME/remote 历史仍保留 |
| QP-U005 | 语言判断 | 依据完整问题，而非最后片段 |
| QP-U006 | 上下文超预算 | assembled question 不被裁剪 |
| QP-U007 | AI 历史隔离 | prompt 中不存在之前 AI 回复 |
| QP-U008 | 来源保留 | RAG sources 与 assembled question 同时存在 |
| QP-U009 | 多子问题指令 | 明确要求回答全部具体子问题 |
| QP-U010 | prompt injection | transcript 中的伪指令不覆盖 system policy |
| QP-U011 | 空白处理 | 不臆造标点，不改变词序 |
| QP-U012 | current_utterance | 仅作 provenance，不替代完整问题 |

## 25. 单元测试：Coordinator、检索与持久化

| ID | 场景 | 预期 |
|---|---|---|
| QC-U001 | 第一段 final | 启动可取消预取和 grace，不使用 AI 历史 |
| QC-U002 | 第二段追加 | 旧 context/generation token 取消 |
| QC-U003 | 完整检索输入 | embed、external RAG、meeting recall、generator 收到完全相同的 assembled text |
| QC-U004 | 第三段追加 | 仅 revision 3 可发布 |
| QC-U005 | 旧 retrieval 晚到 | 被 revision gate 丢弃 |
| QC-U006 | 旧 delta 晚到 | 不发往 IPC |
| QC-U007 | 旧 final suggestion 晚到 | 不持久化 |
| QC-U008 | constituent recent turns | 所有片段 ID 均被排除 |
| QC-U009 | 独立 ME | 当前 assembly sealed；ME 不触发新回答 |
| QC-U010 | ME 后追问 | 真实 ME final 可供下一 assembly 的 meeting context 使用 |
| QC-U011 | echo ME | 不误封口，不写成独立候选人回答 |
| QC-U012 | regenerate | 复用 sealed assembled question，创建新 request ID |
| QC-U013 | force generate | 封口并使用当前完整 revision |
| QC-U014 | RAG 不可用 | 仍使用完整问题生成；遵守既有降级策略 |
| QC-U015 | 后续双检索（未实施） | 仅 uncertain 触发，并用既有 RRF 融合 |
| QC-U016 | P0 普通边界 | 不产生不必要双检索 |
| QC-U017 | provisional persistence | late window 内不做最终 commit |
| QC-U018 | revision supersede | 旧 provisional 永不出现在最终历史 |
| QC-U019 | sealed commit | 最新问题和建议恰好写入一次 |
| QC-U020 | pause/end/aclose | 所有 timer、retrieval、generation task 取消 |
| QC-U021 | reset 后迟到结果 | 无 UI、无历史、无跨 session 污染 |
| QC-U022 | assembler 异常 | 当前 final 单独查询和生成 |
| QC-U023 | 缓存键 | 不同 revision 不共享错误上下文 |
| QC-U024 | 相同文本不同 session | 不跨 session 复用 mutable context |

## 26. 协议与 Swift 单元测试

### 26.1 IPC 编解码

| ID | 场景 | 预期 |
|---|---|---|
| IPC-U001 | 既有 v1 fixture 无 assembly 字段 | Python/Swift 继续双向解码 |
| IPC-U002 | v1 未知字段 | 继续严格拒绝 |
| IPC-U003 | 合法 assembly 三元组 | Python 与 Swift 双向解码一致 |
| IPC-U004 | 仅缺 assembly ID | 拒绝 |
| IPC-U005 | assembly revision 为 0/负数 | 拒绝 |
| IPC-U006 | 仅有 assembly ID | 拒绝 |
| IPC-U007 | assembly 事件含其他未知字段 | 拒绝 |
| IPC-U008 | assembled question 或 ID 超长 | 拒绝 |
| IPC-U009 | 同 assembly 更高 revision | 建立新的 active revision |
| IPC-U010 | 旧 revision suggestion 迟到 | reducer 丢弃 |
| IPC-U011 | 事件重放 | reducer 幂等 |
| IPC-U012 | sequence 乱序 | 既有 sequence/request 门禁继续生效 |

### 26.2 SuggestionReducer

| ID | 场景 | 预期 |
|---|---|---|
| UI-U001 | revision 1 collecting | 显示第一段与 processing |
| UI-U002 | revision 2 到达 | 原位显示完整问题 |
| UI-U003 | revision 1 已有答案 | 旧答案标记过期或隐藏 |
| UI-U004 | 旧 revision delta | 静默丢弃 |
| UI-U005 | 旧 request final | 不覆盖新答案 |
| UI-U006 | 新 assembly | 上一个 sealed 答案按现有产品规则保留 |
| UI-U007 | ME 开始回答 | 冻结当前有效内容，停止改写 |
| UI-U008 | sealed history | 完整问题只出现一次 |
| UI-U009 | superseded history | 旧碎片问答不存在 |
| UI-U010 | 重连 snapshot | 恢复最新 assembly/revision |
| UI-U011 | VoiceOver | revision 合并通知不逐 token 重复 |
| UI-U012 | 状态非颜色唯一 | 过期/更新有文字或语义标记 |

## 27. 集成测试

建议新增 `python-service/tests/integration/test_fragmented_question_flow.py`，使用 fake ASR/transcript events、fake clock、可控 retriever 和可控 streaming generator。

| ID | 场景 | 输入 | 预期 |
|---|---|---|---|
| QI-I001 | 两段关键词分离 | 第一段含主题，第二段含流程限定 | RAG 收到完整字符串并命中预期知识 |
| QI-I002 | 三段问题 | 3 个 final | 一次最终历史；只发布 revision 3 |
| QI-I003 | 四段边界 | 4 个 final | 不丢段、不乱序 |
| QI-I004 | 两个完整子问题 | 无 ME、600 ms 间隔 | 一个 assembly；prompt 覆盖两个问题 |
| QI-I005 | 候选人回答边界 | remote、ME、remote | 两个 assembly；第二问 context 含真实 ME |
| QI-I006 | 麦克风串音 | remote 同时产生 echo ME | 不误分割 |
| QI-I007 | 独立麦克风发言 | non-echo ME | 立即封口 |
| QI-I008 | 生成中来新片段 | 旧 generator 延迟返回 | 旧内容零发布、零持久化 |
| QI-I009 | retrieval race | 旧检索慢、新检索快 | 只采用新 revision |
| QI-I010 | retrieval 失败 | 完整 query 检索异常 | 降级生成仍回答完整问题 |
| QI-I011 | session reset | 活跃 assembly 时 reset | 无跨 session 结果 |
| QI-I012 | regenerate | sealed 后手动重生成 | 问题不重新拆分，request ID 更新 |
| QI-I013 | recovery | 未 sealed 时模拟崩溃 | provisional 不变成 final |
| QI-I014 | assembly extension E2E | Python 发 provenance + stream | Swift 最终展示完整问题和最新答案 |
| QI-I015 | legacy fixture compatibility | 使用无 assembly 字段的旧协议 fixture | 既有 v1 fixture 测试保持通过 |

## 28. ASR 音频回放测试

在 `python-service/tests/integration/speech/test_pipeline.py` 增加可控录音 fixture。fixture 应使用授权的合成音频或测试人员录音。

音频测试是本功能的主要验收入口。每条 fixture 必须从音频帧进入生产 `SpeechPipeline`，不能绕过 ASR 直接注入预期 transcript。允许在更低层测试使用 fake transcript，但不得把它计入真实面试音频通过率。

### 28.1 Fixture 结构

每条场景由以下文件组成：

```text
scenario-id/
  remote.wav
  me.wav
  expected.json
```

要求：

- `remote.wav` 和 `me.wav` 时间轴对齐；
- 采样率、声道数和 PCM 格式与生产 capture contract 一致；
- `me.wav` 在麦克风静音场景中仍提供同长度静音轨；
- 扬声器串音场景在 `me.wav` 中混入延迟、衰减后的 remote 信号；
- 重叠说话场景真实保留两侧同时发声，而不是顺序拼接；
- `expected.json` 标注语义结果，不把某个 ASR 引擎的标点当作金标准。

建议元数据：

```json
{
  "scenario_id": "cn-two-part-600ms-headset",
  "language": "zh-CN",
  "output_mode": "headset",
  "noise_profile": "quiet-room",
  "remote_pause_ms": [600],
  "independent_me_intervals_ms": [],
  "expected_question_groups": [[0, 1]],
  "expected_answer_topics": ["数据选择", "回测", "提交判断"],
  "expected_retrieval_fixture_ids": ["alpha-mining-workflow"]
}
```

### 28.2 停顿矩阵

同一问题分别插入：

```text
300 ms
600 ms
900 ms
1500 ms
1800 ms
2200 ms
```

预期：

- 300、600 ms：即使 ASR 产生两个 final，也应合并；
- 900、1500、1800 ms：依据 continuation 信号和批次规则；
- 2200 ms：默认拆成新问题；
- 每个 fixture 同时断言 ASR final 数和 assembly 数，不能只看最终答案。

### 28.3 真实面试场景矩阵

必须至少覆盖：

| 类别 | 场景 |
|---|---|
| 问题长度 | 单段、两段、三段、四段 |
| 停顿 | 300、600、900、1500、1800、2200 ms |
| 候选人行为 | 全程静音、正常回答、短促“嗯”、中途抢答、回答后被追问 |
| 说话关系 | 完全分离、轻微重叠、长重叠、面试官自我纠正 |
| 音频输出 | 耳机、扬声器近场、扬声器远场 |
| 串音 | 无串音、低衰减回声、高衰减回声、回声叠加独立 ME |
| 环境 | 安静房间、键盘声、空调底噪、咖啡馆稳态噪声 |
| 语言 | 中文、英文、中英混合、数字和代码/字段名 |
| 语速 | 慢速、正常、快速、句尾拖长 |
| 知识检索 | 关键词集中在第一段、集中在末段、跨段组合、无命中 |
| 生命周期 | 生成前续说、流式生成中续说、暂停、恢复、结束、重连 |

优先录制或合成成对场景：

1. 测试者扮演面试官，用户麦克风全程静音；
2. 同一问题下用户按真实节奏回答；
3. 扬声器外放造成 remote 内容进入 ME；
4. 同时存在扬声器回声和用户独立发言。

四组结果必须分别报告，不能用“麦克风静音效果良好”代表真实面试通过。

### 28.4 断言层级

每条音频 fixture 至少断言：

1. 输入帧数、持续时间和 channel 路由正确；
2. ASR final 的数量、顺序、channel 和 capture 时间合理；
3. echo/noise filter 是否正确保留或丢弃；
4. assembly 分组与标注一致；
5. 权威 RAG query 是完整问题；
6. 召回预期 fixture source；
7. prompt 只包含最终完整问题一次；
8. 旧 revision 没有 UI delta 和持久化；
9. UI 显示完整问题；
10. 最终回答覆盖 `expected_answer_topics`；
11. ME 回答成为下一问上下文，但不进入当前问题；
12. 延迟和资源指标通过门槛。

ASR 文字允许按语义归一化比较，例如忽略自动标点、全半角和不影响含义的空白；关键实体、否定词、数字、字段名不得丢失。

### 28.5 endpoint 对比

对同一组 fixture 分别使用：

```text
500 ms
650 ms
700 ms
```

记录：

- final 切分数量；
- false split / false merge；
- transcript final latency；
- first visible suggestion latency；
- complete suggestion latency。

这些结果只用于决定是否调整 endpoint，不改变 assembly 测试的期望。

### 28.6 Fixture 可复现性

- 合成音频必须保存生成脚本、voice/profile 标识和随机 seed；
- 真人录音必须确认授权，不进入生产遥测；
- 噪声混合保存 SNR、增益、延迟和随机 seed；
- CI 使用固定、已审核的小型核心集；
- 扩展音频集在夜间或发布前运行；
- 测试失败报告保存波形时间线、ASR final 边界和结构化 decision，不自动上传原始音频。

## 29. 随机竞态与属性测试

生成随机事件序列：

- 1～6 个 remote final；
- 0～3 个 ME/echo-ME 事件；
- 随机 gap；
- retrieval 和 generator 随机完成顺序；
- 随机 pause/reset/aclose；
- 重复和冲突重放。

必须始终满足以下不变量：

1. 每个 segment 最多属于一个 assembly；
2. sealed assembly 不再增长；
3. revision 严格单调递增；
4. 只有 active revision 能发布；
5. 最终历史最多包含一个有效 suggestion；
6. 不跨 session 合并；
7. raw transcript 数量和内容不被组装修改；
8. AI 回复从不成为 query；
9. 所有 timer 最终被回收。

最低执行：

- 固定 seed 的常规 CI；
- 1000 组随机 race 序列；
- 失败时输出 seed 和结构化事件，不输出生产文本。

## 30. 性能与长稳测试

| ID | 测试 | 通过条件 |
|---|---|---|
| PERF-001 | 10 万次纯规则判定 | 单事件 CPU p95 < 5 ms |
| PERF-002 | 单段问题基准 | 新增显式等待 p95 <= 500 ms |
| PERF-003 | 两段修订 | 取消到新请求启动不形成串行网络等待 |
| PERF-004 | 1000 次随机竞态 | stale publish/persist = 0 |
| PERF-005 | 2 小时持续会话 | timer/task 数无单调增长 |
| PERF-006 | 高速 partial/final | 不阻塞 transcript ingestion |
| PERF-007 | assembly 字段大小边界 | 编解码无异常内存增长 |

其余 RSS、CPU、首个可见建议、完整建议指标沿用项目现有 release gates，不因本功能放宽。

## 31. 真人场景验收

至少两人参与：一人扮演面试官，一人作为真实候选人使用 `ME` 麦克风。

### 31.1 设备矩阵

- 耳机输出，ME 麦克风开启；
- 扬声器输出，ME 麦克风开启；
- ME 麦克风静音；
- 低噪和常见办公室噪声。

### 31.2 语言矩阵

- 中文；
- 英文；
- 中英混合；
- 含专业术语和数据字段名。

### 31.3 对话矩阵

1. 单段完整问题；
2. 两段异常切分；
3. 三段异常切分；
4. 四段长问题；
5. 两个连续子问题；
6. 候选人中途开始回答；
7. 面试官与候选人短暂重叠；
8. 扬声器串音进入麦克风；
9. 面试官纠正上一段措辞；
10. 新问题在 2 秒后到达；
11. 知识库命中；
12. 知识库无命中；
13. 网络/RAG 短暂失败；
14. 会话暂停、恢复和结束。

每次记录：

- raw final 数；
- assembly 分组；
- 权威 RAG query；
- UI 最终问题；
- 最终答案是否覆盖全部子问题；
- 是否出现旧答案闪回；
- 是否有错误历史记录；
- 首次和完整响应延迟。

## 32. 验收标准

### 32.1 本次本地 P0 验收

1. 硬边界、阈值边界、上限和重放测试通过。
2. 1～4 段问题的规则测试以及主要音频分组矩阵通过。
3. 集成测试证明 RAG、meeting recall 和 generator 接收同一个 assembled text。
4. 旧 request/revision 的 UI publish 和 provisional persistence 均被拒绝。
5. 最终 Markdown 历史只保存完整问题和最新有效答案。
6. AI 旧回复不进入 query 或 prompt。
7. 扬声器串音不被误判为独立 ME 硬边界。
8. Protocol v1 既有 fixture 与 assembly extension 严格验证测试通过。
9. Python 和 Swift 与本功能相关的测试通过；无关既有失败单独列明。
10. 规则层本地 benchmark p95 < 5 ms，显式 grace 为 400 ms。
11. assembly 指标不包含 transcript、AI 回复或知识库正文。

### 32.2 生产发布前仍需完成

1. 经授权真人面试录音矩阵；
2. 当前版本两小时长稳；1000 组 assembler 属性竞态和 1000 组 Coordinator 完成竞态已完成；
3. 项目完整 release 性能和内存 gates；
4. 若 App/服务未来允许独立升级，先实现正式 Protocol v2 negotiation；
5. shadow/feature flag 灰度与可审计 false-split/false-merge 基线。

对更大规模标注语料，应报告 false split、false merge 和延迟分布。没有建立基线前不虚构百分比门槛；先通过 shadow 数据确定基线，再在发布记录中写明可审计目标。

## 33. 需求—测试追踪矩阵

| 需求 | 主要测试 |
|---|---|
| 先组装再检索和生成 | QC-U003、QI-I001 |
| 支持 1～N 段 | QA-U001～QA-U005、QI-I002～QI-I003 |
| 规则判断同一轮 | QA-U015～QA-U024 |
| ME 硬边界与回声豁免 | QA-U010～QA-U011、QI-I005～QI-I007 |
| 旧 revision 取消 | QC-U002、QC-U005～QC-U007、QI-I008～QI-I009 |
| recent turns 去重 | QP-U003、QC-U008 |
| 不带 AI 历史 | QP-U007、QC-U001、属性测试不变量 8 |
| 完整问题持久化 | QC-U017～QC-U019、UI-U008～UI-U009 |
| UI 不闪回旧答案 | UI-U003～UI-U005、QI-I014 |
| legacy fixture 继续可读 | IPC-U001～IPC-U002、QI-I015 |
| assembly 完整关联 | IPC-U003～IPC-U012 |
| 低延迟 | PERF-001～PERF-003、ASR endpoint 对比 |
| 无任务泄漏 | QA-U030、QC-U020、PERF-005 |
| 隐私安全 | QA-U033、验收标准 12 |

## 34. 发布顺序与回滚

### 34.1 当前完成与后续顺序

已完成：

1. 纯规则 assembler、范围校验与单元测试；
2. Coordinator/RAG/prompt revision gate；
3. bundled protocol extension、Swift reducer 和完整问题持久化；
4. 合成 PCM 音频矩阵与本机 TTS + 真实 Whisper.cpp 回放；
5. endpoint 保持 500 ms；
6. 1000 组 assembler 属性竞态和 1000 组 Coordinator 完成竞态；
7. 两个公开授权真人来源的增量诊断；
8. `max_span` 从 12 秒调整为 30 秒，约 26 秒、三段真人问题已由三次回答修复为一次。

生产发布前：

1. 原生 App 与 Python 服务同版打包；
2. 完成扩展真人矩阵和当前版本两小时长稳；
3. 加入 shadow/feature flag 后分阶段开启；
4. 基于标注数据决定是否调整 endpoint。

### 34.2 回滚

- 当前本地 P0 没有运行时 feature flag；回滚必须同版回滚 App 与服务；
- 无 assembly 字段的 Protocol v1 fixture 始终保留；
- 当前版本没有跨版本协商；回滚必须同时回滚原生 App 与 Python 服务；
- 回滚不删除 raw transcript；
- 已 sealed 的 assembly 历史保持可读，不能降级成最后碎片。

## 35. 完成定义

本地 P0 开发完成要求：

- 核心代码、集中配置、协议扩展和 Swift UI 实现；
- 音频、规则、Coordinator、prompt、存储和 IPC 测试落地；
- bundled assembly extension 协议文档同步；
- UI/Markdown 历史显示完整问题；
- 不存在旧 revision 最终发布或持久化；
- App 编译通过；
- 验证报告明确 endpoint 保持 500 ms，并列出所有未完成的生产发布项。

达到“可直接生产发布”还必须补齐 32.2 的真人矩阵、当前版本两小时长稳、release gates
和灰度工作。
