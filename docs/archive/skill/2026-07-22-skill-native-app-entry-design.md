# Skill → Native App 单运行时设计

**状态：** 已批准（用户于 2026-07-22 确认“ok，就这样实现吧”）
**范围：** macOS 本地开发版；不增加语音克隆、虚拟形象或跨平台发布。

## 目标

用户既可以双击 `MeetingCopilot-Debug.app`，也可以对 Codex 说“启动会议助手”。两种入口必须落到同一个 Swift App、同一个 Python Service、同一份知识索引和同一份会议纪要，不产生第二套监听或 RAG 进程。

## 已选架构

```text
用户自然语言 / 双击 App
          │
          ├─ Skill（控制面：检查、启动、聚焦、排障）
          │       └─ bin/copilot
          │              └─ open MeetingCopilot-Debug.app
          │
          └───────────────────────┐
                                  ▼
                         macOS App（唯一入口进程）
                         ├─ 系统音频采集
                         ├─ 会议状态与 UI
                         └─ 启停唯一 Python Service
                                  │
                                  ▼
                         ASR → RAG → LLM → 自动纪要
```

### 控制面

- `SKILL.md` 把自然语言映射为安全的检查、启动和 UI 操作。
- `bin/copilot start` 只启动/聚焦原生 App；不会直接开始录音，也不会覆盖 App 包内的 runtime marker。
- `bin/copilot status` 返回 App、知识库、纪要目录和 Python runtime 的可诊断状态。
- `bin/copilot doctor` 给出缺失项与修复命令，不自动创建另一套运行时。
- `启动会议助手.command` 只委托给 `bin/copilot start`，不再 `killall`。

“启动会议助手”表示打开或聚焦 App；“开始会议/开始监听”才允许在 App 中触发 Start。Pause、End、Setup 仍走 App 的既有状态机，Skill 可在可用时使用 macOS UI 自动化操作它。

### 数据面

- Swift App 是音频和会话生命周期的唯一所有者。
- Python Service 仍通过本机 WebSocket 接收音频并运行 ASR、RAG、LLM、记忆和 5 秒自动保存。
- Qdrant embedded store 只由该 Service 进程打开，避免多进程锁冲突。
- Markdown 知识源继续位于 `我的知识库/`，索引与会议输出继续由既有 runtime 管理。

## 仓库布局

恢复已被构建、打包和 Swift source mode 共同使用的稳定布局：

```text
AI-Meeting-Copilot/
├─ MeetingCopilot-Debug.app        # 唯一可点击本地 App（构建产物）
├─ bin/copilot                     # Skill/终端控制入口
├─ native/                         # Swift App
├─ python-service/                 # 唯一 Python runtime
│  ├─ src/copilot_service/
│  ├─ tests/
│  ├─ pyproject.toml
│  └─ uv.lock
├─ 我的知识库/                      # Markdown 事实源，可含多个子库
└─ 会议纪要/                        # 自动保存输出
```

删除本次扁平化新增的 `listen/serve/ask` mini-orchestrator；它们重复了正式 runtime，且会造成音频阻塞、无证据不回答和 Qdrant 多进程锁冲突。

## 入口契约

| 命令 | 行为 | 不做什么 |
|---|---|---|
| `bin/copilot start` | 校验路径，按 App 自带 marker 打开或聚焦唯一 App | 不写持久 launchd 环境、不强杀、不直接录音、不启动独立 Python CLI |
| `bin/copilot status [--json]` | 只读报告 App/runtime/知识库/纪要状态 | 不改变状态 |
| `bin/copilot doctor [--json]` | 校验 App、Python、配置和数据目录 | 不下载模型、不修改凭据 |
| `bin/copilot paths [--json]` | 输出 canonical 路径 | 不扫描知识正文 |

退出或停止会议必须先走 App 的 End/保存流程；控制脚本不提供 `killall` 型停止命令。

## 错误处理

- App 缺失：命令非零退出，并显示唯一的本地打包命令。
- `python-service/.venv/bin/python` 缺失：doctor 报错；start 仍可打开 App 让 UI 显示 Setup，但不得偷偷创建根目录 `.venv`。
- 知识库或纪要目录缺失：doctor 报错并显示路径；不把空字符串解析成当前目录。
- App 已运行：`open` 只聚焦现有实例，不重启。
- App 状态无法读取：明确报告 `unknown`，不把“进程存在”等同于“会议正在录音”。

## 测试策略

1. Shell 入口契约：使用临时目录和 fake macOS commands，验证 start 不调用 `killall`、已运行时不创建第二进程、JSON 状态稳定。
2. Clean-checkout 门禁：`git archive` 后确认 `copilot_service.models` 可导入，Makefile/打包路径均存在。
3. Python：完整 pytest、Ruff、mypy、lock check。
4. Swift：`ServiceLaunchSpec` 和完整 Swift package tests。
5. 打包：生成仓库根目录唯一 `MeetingCopilot-Debug.app`，运行本地 smoke。
6. Skill：先记录旧 Skill 在三种场景下的误行为，再验证新 Skill 始终选择原生 App、拒绝第二套 CLI 与 `killall`。
7. 实机：双击 App 与 Skill 启动分别验证落到同一进程；Start/Pause/End 和自动纪要做一次 UI 冒烟。

## 非目标与后续风险

- 本次不新增 URL scheme、HTTP 控制端口或第二个后台 daemon。
- 本次不顺带拆分现有大型 Swift/Python 状态机。
- 既有审查中的取消竞态、HAL 清理和长会议 embedding 恢复问题单独保留为后续可靠性工作，不以入口改造掩盖。
