# Remote 连续问题组装：开发与验证报告

- 日期：2026-07-24
- 结论：本机 Debug 版本已完成开发、全量回归、重新编译与封装，可用于下一轮本地真实面试测试
- 生产结论：尚不可作为签名、公证、可分发的 Release
- 架构：`docs/development-history/specs/2026-07-24-remote-question-assembly-architecture-and-test-plan.md`

## 1. 已交付

1. `RemoteQuestionAssembler`
   - 支持 1～4 段 remote final；
   - 默认阈值为 400 / 700 / 1800 ms；
   - 最大 30 秒、256 tokens；
   - 重放幂等，冲突重放拒绝；
   - 独立 `ME`、session、超时、片段数、跨度和 token 上限均可封口。
2. 完整问题链路
   - 最新 `assembled_question` 同时进入 embedding、外部 RAG、meeting recall、提示词与语言判断；
   - 当前 assembly 的所有原始片段从 `recent_turns` 去重；
   - AI 旧回复不进入 assembly、检索或提示词。
3. 音频与长片段
   - remote 音频活动可在 ASR 尚无 partial/final 时延长 continuation timer；
   - 绝对 `max_span` 为 30 秒，持续噪声不能永久阻止封口；
   - 服务关闭后的迟到 activity 被安全忽略。
4. 取消、UI 与持久化
   - 新 revision 取消旧检索、生成和持久化资格；
   - Swift 使用 request ID + assembly ID/revision 双门禁；
   - assembly-aware `retrieval started` 原子更新门禁，旧 revision 不能污染当前 request ID；
   - 同一 assembly 的旧答案和旧历史在新 revision 到达时移除；
   - 只有最新 sealed revision 写入 Markdown，且保存完整问题。
5. 协议
   - `retrieval_status`、`suggestion_delta`、`suggestion_final` 支持 all-or-none
     `assembly_id`、`assembly_revision`、`assembled_question`；
   - Python 与 Swift 均严格拒绝部分 provenance 和未知字段；
   - 当前仍是 bundled Protocol v1 扩展，App 与 Python 服务必须同版部署。

## 2. 音频验证

主要命令：

```text
pytest -q \
  tests/unit/orchestration/test_question_assembly_coordinator.py \
  tests/integration/speech/test_real_interview_audio.py \
  tests/integration/speech/test_local_tts_real_asr.py
```

结果：`16 passed in 5.90s`。

覆盖结果：

| 场景 | ASR final | assembly | 结果 |
|---|---:|---:|---|
| 同一问题停顿 300 ms | 1 | 1 | 通过 |
| 同一问题停顿 600 ms | 2 | 1 | 通过 |
| 同一问题停顿 900 ms | 2 | 1 | 通过 |
| 同一问题停顿 1500 ms | 2 | 1 | 通过 |
| 同一问题停顿 1800 ms | 2 | 1 | 通过 |
| 新问题停顿 2200 ms | 2 | 2 | 通过 |
| 三段问题 | 3 | 1 | 完整 query、最终 revision 3、只持久化一次 |
| 第二段连续说 3 秒且无 partial | 2 | 1 | activity 保持开放，完整 query 通过 |
| 真实候选人 `ME` 回答后追问 | remote 2 + ME 1 | 2 | `ME` 构成硬边界 |
| 扬声器回声进入 `ME` | remote 1 | 1 | 回声未形成候选人边界 |
| 持续 remote activity | 1 | 1 | 到绝对上限以 `MAX_SPAN` 封口 |

真实 ASR 链路另使用：

- macOS `say`，语音 `Tingting`；
- `ffmpeg` 转为 16 kHz 单声道 PCM；
- 已安装的 Whisper.cpp `large-v3-turbo` Metal runtime；
- 500 ms endpoint；
- 两段中文，中间 600 ms 停顿。

真实 Whisper 产生至少两个 final，最终 retrieval、generation 和 persistence 使用同一个
完整拼接问题，只保存一个 suggestion。该结果证明了本机真实 ASR 执行链路，但语音仍是
合成语音。公开授权真人语音的独立增量验证见下节。

### 2.1 公开授权真人音频增量验证

使用两个许可明确的真人来源：

1. Wikimedia Commons `AudioEditExample-interview.ogg`，CC BY-SA 4.0，9.599 秒英文真人录音；
2. Wikimedia Commons 上的 VOA 普通话真人访谈，`PD-USGov-VOA`，从正式主持人提问处截取。

原始文件、来源页面、VOA 权利说明、SHA-256 和派生片段均保存在被 Git 忽略的本地目录：

```text
benchmarks/fixtures/private/question-assembly-human-20260724
```

只在原录音已有停顿边界延长静音，未合成、改写或识别说话者身份。音频统一转换为
16 kHz、单声道、16-bit PCM，并经过当前 Whisper.cpp Metal、SpeechPipeline、
Coordinator、retrieval、generation 和 persistence 链路。

增量测试结果：

| 真人场景 | ASR / assembly | 结果 |
|---|---|---|
| 英文自然约 1.8 秒静音 | 1 final / 1 assembly | Whisper endpoint 未切段；完整 query 与单次持久化通过 |
| 普通话同一问题，600 + 900 ms，三段 | 3 finals / 1 assembly | 完整拼接后再检索和生成，通过 |
| 普通话两段，2200 ms | ≥2 finals / 2 assemblies | 正确拆为两个问题，通过 |
| 普通话约 26 秒同一问题，600 + 900 ms，三段 | 3 finals / 1 assembly | 30 秒 `max_span` 下完整拼接、一次检索和一次持久化，通过 |

修复后的真人音频测试最终结果为 `4 passed`，不再保留 `xfail`。

## 3. 全量验证

| 验证 | 最终结果 |
|---|---|
| Python 全量 | `1513 passed, 7 skipped, 2 warnings in 157.88s` |
| Ruff | `All checks passed` |
| mypy | `Success: no issues found in 98 source files` |
| uv lock | `Resolved 127 packages` |
| Swift package 全量 | `325 tests, 0 failures` |
| Xcode App 单测 | `57 tests, 0 failures`，`TEST SUCCEEDED` |
| Xcode UI 自动化 | `10 tests, 0 failures`，本机 `Sign to Run Locally` |
| Xcode Debug build | `BUILD SUCCEEDED` |
| diff whitespace | `git diff --check` 通过 |
| 本地 launcher doctor | `ok=true` |

两条 Python warning 均为既有依赖行为：

- `websockets` 的 `ConnectionClosed.code` deprecation；
- local Qdrant 的 payload index 无效果提示。

### 3.1 规则性能

10 万次混合 `STARTED/APPENDED` 规则判定：

```text
p50 = 0.004167 ms
p95 = 0.007083 ms
p99 = 0.012875 ms
max = 41.450833 ms
```

验收看 p95，远低于 5 ms 门槛。单次 max 是本机调度/GC 离群值，不改变 p95 结论。

### 3.2 随机竞态

固定 seed 的两层测试均已进入 Python 全量回归：

| 测试 | 规模 | 结果 |
|---|---:|---|
| assembler 结构属性 | 1000 组，1～6 remote final、0～3 `ME` 边界、随机 gap/session/replay | `1 passed in 0.27s` |
| coordinator 完成竞态 | 1000 组，随机 retrieval/generator 顺序及 continue/pause/reset/close | `1 passed in 1.26s` |

不变量结果：

- segment 多 assembly、sealed 后增长、revision 回退、跨 session 合并：0；
- stale UI publish、stale persistence、最终历史多写：0；
- raw transcript 改写、AI 回复进入 query、残留 timer：0；
- 重复重放保持幂等，冲突重放均拒绝；
- 失败信息只包含 seed 和合成事件标识，不包含生产文本。

### 3.3 UI 与缩短长稳

本机 UI runner 使用 Xcode 的 `Sign to Run Locally` 后可正常建立 automation session。
最终 10/10 通过，覆盖长中英文换行、固定滚动区、完整多段回答、活跃控件、无证据、
degraded、recovery/permission、starting 和 setup 状态。

产品界面保持**没有可见 `Regenerate` 按钮**；测试明确断言按钮不存在。`⌘↵` 快捷键能力
仍保留，runbook 已同步，不再用过期文档要求恢复按钮。

按用户要求将持续测试限制在 30 分钟内，最终执行 15 分钟原生 persistent smoke：

```text
benchmarks/reports/20260724-1130-question-assembly-fast/soak
```

| 指标 | 结果 |
|---|---:|
| 状态 | `passed_smoke` |
| sampled / wall clock | `900.171969 / 900.621375 s` |
| 样本 | `32 / 32` |
| warmup | `5 / 5` |
| workload | `30 / 30` |
| native / service RSS slope | `0.014951 / 0.061340 MiB/min` |
| queue growth / max orphan | `0 / 0` |
| service starts / generations | `1 / 1` |
| driver invocation / hash pin | `1 / enforced` |
| service exit | attested，正常退出后无残留进程 |

driver SHA-256：

```text
baab8a578954bfb85918afb0a05eba00eb7be816c22b473bf041fe6fc0b5c189
```

该结果是短长稳诊断，`release_soak_eligible=false`，不替代两小时门禁。
该 15 分钟 smoke 早于本次 `max_span` 12 秒改 30 秒；30 秒版本完成了 1513 项 Python
全量回归、36 项定向音频/竞态回归和 App 启动退出冒烟，但没有把旧 smoke 冒充为新版本长稳。

## 4. 首测与复测记录

1. 较早的 Python 全量首测有两个 terminology contract 失败：
   - 测试仍期待旧英文前缀；
   - 实现上限为 640，而安全 contract 为 512。
   保留中英双语前缀，将实现恢复为 512 字符上限后，最终全量通过。
2. 最终全量命令第一次从仓库根运行：
   - `1442 passed, 8 skipped, 33 failed`；
   - 33 项均为旧协议测试按相对路径找不到 `contracts/fixtures`；
   - 按项目原生命令在 `python-service/` 目录复跑后为
     `1507 passed, 7 skipped, 0 failed`；加入真人音频和 30 秒边界回归后的最新结果为
     `1513 passed, 7 skipped, 0 failed`。
   这是测试命令工作目录约束，不是产品功能失败。
3. Swift 较早运行中，既有 Supervisor 子进程清理时序断言出现过波动；最终无并发干扰的
   全量结果为 `325/325`。该时序测试仍应视为已知 flaky 风险，不能表述为已修复。
4. UI automation 首轮使用 `CODE_SIGNING_ALLOWED=NO` 时 runner 无法建立连接；改用本机
   `Sign to Run Locally` 后实际执行 10 项，首轮为 6 项通过、4 个 test case 失败
   （7 个断言）。修复回答 accessibility label、`no-evidence` fixture，并将过期的
   `Regenerate` 按钮期望改回“按钮不存在”后，最终 10/10 通过。
5. 随机属性测试首跑把 NFKC 后的中文半角逗号与 raw transcript 全角逗号直接比较而失败。
   组装文本断言改用公开规范化函数；raw transcript 未修改仍由独立断言验证，复跑通过。
6. 原计划两小时 soak 在用户要求“30 分钟内完成”后中止，不计为通过。向内层 runner
   发送 SIGINT 后曾留下一个 fixture service，已对精确 PID 使用 TERM 正常清理，未使用
   KILL。随后 15 分钟 smoke 正常退出并自行完成 service/process-group 清理。中断清理
   路径仍作为 harness 缺口保留。
7. 英文真人录音的自然约 1.8 秒静音首测仍被 Whisper 输出为一个 final，而不是测试最初
   假设的两个 final。断言改为验证“不误拆且完整进入 query”；这是 ASR endpoint 的真实
   输出，不把错误的测试假设定义为产品失败。
8. 普通话约 26 秒真人长问题首测产生三个 final 和三个 suggestion。原因是第二、第三段
   分别触发旧的 12 秒 `max_span`。将硬上限改为 30 秒后，首轮修复测试已产生一个
   assembly 和一个 suggestion；当时唯一失败是 raw 全角逗号与 NFKC 半角逗号的断言差异。
   断言改用公开规范化函数后，真人测试 4/4 通过。

## 5. App 重新编译与封装

已执行：

1. 重新构建 Native Debug App；
2. 重新暂存 Python venv、源码、Debug profile 和已声明模型；
3. 将新 App 封装到仓库根目录；
4. 校验 App marker 指向暂存运行时；
5. 校验暂存的 assembler/coordinator 与源码 SHA-256 一致；
6. 使用暂存 Python 解释器成功导入 `QuestionAssemblyConfig`，默认值为
   `400/700/1800 ms, 4 segments, 30 s, 256 tokens`。

当前交付：

```text
/Users/spellbook/Desktop/AI-Meeting-Copilot/MeetingCopilot-Debug.app
/Users/spellbook/Library/Application Support/AI Meeting Copilot/DebugRuntime
```

App 是本机 ad-hoc 签名 Debug 包。旧运行时和旧 App 已放入：

```text
/Users/spellbook/.Trash/AI-Meeting-Copilot-restage.nwgcR9
/Users/spellbook/.Trash/AI-Meeting-Copilot-ui-fix.Lfnrpm
/Users/spellbook/.Trash/AI-Meeting-Copilot-max-span-30.r0QJnn
```

因此本地回滚仍可恢复。

## 6. 未完成的生产硬化

以下缺口没有用合成测试结果代替：

1. 已有两个公开授权真人来源，但仍没有专门录制、覆盖多说话人和口音的真人模拟面试 corpus；
2. 尚未完成耳机、扬声器、办公室噪声、抢答和长重叠的真人设备矩阵；
3. 1000 组随机竞态已完成；30 秒 `max_span` 版本尚未完成两小时 soak，修改前版本的
   15 分钟 smoke 不作为当前版本长稳；
4. 尚未对 500 / 650 / 700 ms endpoint 做同 corpus 对比，当前继续保持 500 ms；
5. 尚无 shadow mode、feature flag、false-split/false-merge 生产基线；
6. 尚无正式 Protocol v2 negotiation，禁止旧 App 与新服务混跑；
7. soak runner 的非标准 SIGINT 中断路径仍需补自动回收子 service 的回归；
8. 尚未做 Release 签名、公证和 clean-machine 验证。

## 7. 准备状态

- 本机下一轮手工/真实面试测试：准备就绪；约 26 秒、三段真人问题已通过。
- 当前 Mac 上的 Debug 日常使用：准备就绪；超过 30 秒仍会按安全上限封口。
- 对外分发或生产 Release：未准备就绪，必须先补齐第 6 节。
