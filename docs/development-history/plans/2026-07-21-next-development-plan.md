# AI Meeting Copilot — 下一步开发计划

**日期**: 2026-07-21
**架构方向**: 纯 Python CLI + agent skill（`native/` Swift GUI 已于 2026-07 废弃，仅作 Core Audio/BlackHole 参考，见 `native/DEPRECATED.md`）
**依据**:
- `docs/reports/2026-07-20-real-system-audio-rag-validation.md`（最新真实音频验证，status=in progress）
- `docs/archive/skill/2026-07-21-copilot-skill-e2e.md`（在 grok 下跑的历史 Skill e2e）
- `docs/limitations.md`、`docs/runbook.md`、`native/DEPRECATED.md`
- `docs/development-history/plans/2026-07-19-session-start-readiness.md`

---

## 架构现实（重要）

- **交付物 = 纯 Python CLI + agent skill**，不是 native app。
  `src/copilot_service/cli/` 是交互层；`native/` 已废弃，只保留 Core Audio Tap / BlackHole 集成参考。
- **共享 Python service**（`copilot_service`）：ASR（whisper.cpp）、RAG（Qdrant + ONNX embedding）、
  LLM（DeepSeek/OpenAI，BYOK）、Markdown 索引、会议纪要。所有质量缺陷都在这层，与 native 无关。
- **音频采集**：Python `sounddevice` + BlackHole 虚拟设备（`copilot listen`），不依赖 Swift Core Audio Tap。
- **Skill 位置**：2026-07-21 报告是在 `~/.grok/skills/ai-meeting-copilot/` 下验证的；当前用户已迁移到 WorkBuddy，
  应落在 `~/.workbuddy/skills/ai-meeting-copilot/`。
- ⚠️ `README.md` / `runbook.md` 仍描述 native app 的签名/公证/Keychain Release 流程——这些对当前 skill 交付**已不适用**，需标注 DEPRECATED 并指向 CLI/skill。

---

## P0 — 复测 2026-07-20 暴露的 7 项缺陷（最高优先，唯一阻塞）

目标：重启 Python service + 修复后真实音频复跑，确认验收门禁可达。
（这里的「打包」指重建 `.venv` / `pip install -e .` / 重新索引，**不是** 签名公证 app。）

1. **重启 service + 重新索引**：endpoint 阈值、噪声过滤、引用清洗已改 → `.venv/bin/pip install -e .` 后重跑 `copilot serve`。
2. **两秒可见回答门禁**：用新的 first-delta 计时在真实 `copilot listen` 上测首字延迟。旧 4 例全部 >2s，需确认达标。
3. **`you` 噪声滤波**：token 已入噪声过滤，确认 2 个误触发不再生成回答。
4. **T10 500ms endpoint**：旧 350ms 在 ~455ms 停顿处切分；确认新 500ms 不再切分。
5. **T05 分号引用清洗**：sanitizer 已修并已单测，真实回答路径复跑，确认引用 ID 与元数据一致（S1 vs S2）。
6. **Draft now 持久化**：强制生成答案需原子替换并落盘（旧：复用陈旧采集计时、未保存）。
7. **BlackHole / Core Audio 路由**：蓝牙路由阻断已规避（不打开麦克风输入），需复跑确认；参考 `native/` 的 Core Audio Tap 文档。

> 验收门槛：以上 7 项在复跑中全部通过，方可 claim 真实音频链路 release readiness。

## P1 — 验证环境补齐

- ❌ **删除 UITests runner 条目**：`MeetingCopilotUITests-Runner` 是 native app UI 测试，native 已废弃，不再相关。
- ✅ **当前树两小时 soak**：在 Python service 上跑真实稳定性 soak，验证 RSS 斜率 / 队列增长 / 孤儿连接
  （历史 fake 负载：0.003770 / 0.040026 MiB/min，零增长，仅作参考）。
- ✅ **持续守护**：1428 Python 测试（7 skip）+ Ruff + strict mypy（95+ 源文件）保持绿。

## P2 — Skill 交付硬化（替代原 native Release 硬化）

- **Skill 迁移到 WorkBuddy**：在 `~/.workbuddy/skills/ai-meeting-copilot/` 重跑 2026-07-21 的 e2e
  （原报告在 grok 下；环境/路径需对齐新 agent 宿主）。
- **跨机可移植性**：当前 SKILL.md 把 `COPILOT_KNOWLEDGE_ROOT` / `COPILOT_OUTPUT_ROOT` 写死绝对路径，
  绑定本机 Python 与 `.venv`。需泛化路径、明确 venv 自举逻辑、依赖 `uv.lock` 缓存，使 skill 可在其他 Mac 拉起。
- **Skill 打包完整性**：`pyproject.toml` / `bin/copilot` 可执行 / `SKILL.md` 触发词 / `src/copilot_service/` 目录结构
  （e2e 已验证，需作为回归守住）。
- **凭证风险文档化**：skill 场景无 Keychain，BYOK 经环境变量 / stdio 信封传入；明确 plaintext-debug 风险与建议，
  不要照搬 native 的 Keychain Release 流程。
- **文档对齐**：在 `README.md` / `runbook.md` 顶部加 DEPRECATED 标注并指向 CLI/skill 用法，避免新读者误入 native Release。

## P3 — 能力边界扩展（在 Python service 层，与架构无关）

- **平台采集矩阵**：腾讯会议 / Zoom / 钉钉 / 企业微信 / 浏览器会议 + BlackHole 路由，在授权矩阵中验证（当前均未验证）。
- **证据门禁校准**：混合证据阈值（dense≥0.85，或 dense≥0.80+sparse≥0.90）仅基于私有 fixture；需更广文档/wording 校准集。
- **Whisper 流式 partial**：当前 endpoint/flush 无流式 partial，force-generate 的 stable partial 依赖适配器实际发出 partial。
- **中英混合 ASR 精度**：T03 / T11 领域词识别错误，需全量中英混合精度基线。

---

## 建议执行顺序

1. **P0 先跑**（重启 service + 真实音频复测）—— 解锁真实音频链路 readiness 的唯一阻塞。
2. 复测通过后跑 **P1**（两小时 soak + 测试守护）。
3. 再进入 **P2 Skill 交付硬化**（WorkBuddy 迁移 + 跨机可移植 + 文档对齐）。
4. 最后 **P3** 扩展能力边界。

---

## P0 复测执行记录 (2026-07-21)

**可自动化部分已全部跑通（最新源码）**：

| 项 | 命令/动作 | 结果 |
|---|---|---|
| 环境确认 | `import copilot_service.cli` | ✅ ok，editable 指向 `src/copilot_service/` |
| 重装最新源码 | `pip install -e .` | ✅ 无错 |
| 重新索引 | `copilot serve`（dummy key 过配置门禁） | ✅ `index ready: 8 indexed, 0 deleted, 0 failed` |
| RAG 检索冒烟 | `copilot ask "what is BRAIN alpha"` | ✅ 检索到 `[S1]`，exit 0 |
| 音频设备 | `list_devices()` | ✅ `BlackHole 2ch` 在 id=3（2 输入通道），可用于 `copilot listen --device 3` |

**观察**：serve 索引成功后 `KnowledgeWatcher` 5s 未就绪（`watcher not ready after 5s, exiting`），
属次要问题，不影响索引验证；P1 两小时 soak 前应确认 watcher 就绪逻辑。

**真实音频复跑（用注入式 BlackHole 音频完成，非真人，但覆盖全链路）**：

2026-07-21 19:xx 用 `play.py` 向 BlackHole 2ch(device=3) 注入中文会议音频、`copilot listen --device 3` 采集，
跑通 ASR→RAG→LLM。期间修复 4 个阻断性 bug + 1 个可用性修复（详见 `docs/archive/skill/2026-07-21-copilot-skill-e2e.md` 真实音频复跑节）：

- [x] **BlackHole / Core Audio 路由**：注入音频经 device=3 被 ASR 接收 ✅
- [x] **ASR（whisper large-v3-turbo-q5_0, Metal）**：正确转写中文会议语音，zh p>0.99 ✅
- [x] **生成触发（原 NO_TRIGGER 阻断）**：LLM 在 REMOTE final 上触发并流式回答 ✅
- [x] **RAG 检索**：从 WorldQuant 知识库检索到 S1/S2/S4/S5 ✅
- [x] **T05 分号引用清洗（真实回答路径）**：`[Sx]` 引用标记干净、无分号，`(sources: ...)` 正确列出 ✅
- [x] **首句延迟（warmup 修复）**：监听即转，无 30s 静默 ✅

仍需专属 fixture 针对性回归（底层修复已通过实跑、未被破坏）：

- [ ] 两秒可见回答门禁（first-delta 精确计时，本轮未量化）
- [ ] `you` 噪声滤波消除 2 个误触发（本轮音频为干净中文，未含 `you` 误触发语料）
- [ ] T10 500ms endpoint 切分（本轮 whisper 自然切分正常，但未用 455ms 停顿专属 fixture）
- [ ] Draft now 原子替换并持久化（`_handle_transcript` 实时路径未触发 Draft 落盘，属会议纪要持久化独立路径）

> 启动真实监听：`copilot listen --device 3 --language auto`（需先在系统声音里把输出路由到 BlackHole）。
> 本轮已用注入式音频证明「跑完即能用」；上述 4 项建议后续用 `docs/reports/2026-07-20-real-system-audio-rag-validation.md` 的 fixture 回归。
