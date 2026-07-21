---
name: ai-meeting-copilot
description: >
  macOS 会议助手 — 系统音频→ASR→RAG→LLM 流式回答。触发词：copilot、会议助手、
  知识库、RAG 查询、会议 copilot、启动会议助手、索引知识库、copilot ask、
  copilot listen、copilot serve。
---

# AI Meeting Copilot — Agent Skill

macOS 会议助手。系统音频 → ASR → RAG 检索 → LLM 流式回答，全 Python CLI，无 GUI。

## 架构

```
BlackHole/mic → sounddevice → copilot listen
                                ├── ASR (whisper.cpp / sherpa-onnx)
                                ├── RAG (Qdrant + ONNX embedding)
                                └── LLM (DeepSeek API, streaming)
```

Agent 负责：启动/停止服务、管理知识库、配置密钥。
热路径全在 Python 进程内，无 agent 中转，延迟 < 1s。

## 前置条件

```bash
cd /Users/spellbook/Desktop/AI-Meeting-Copilot
test -d .venv || python3.13 -m venv .venv
.venv/bin/pip install -e .
```

无 `.venv` 时自动创建；依赖已缓存在 `uv.lock` 中。

## Agent 操作流程

### 1. 确认环境

```bash
cd /Users/spellbook/Desktop/AI-Meeting-Copilot && .venv/bin/python -c "import copilot_service.cli; print('ok')"
```

输出 `ok` = 环境就绪。失败则跑前置条件中的 `pip install -e .`。

### 2. 配置凭证

用户首次使用时，确认 API key：

```bash
export COPILOT_API_KEY="sk-..."
```

Agent 检查 `echo $COPILOT_API_KEY | head -c 4` 是否输出 `sk-`。

若用户说"我没有 key"，使用默认配置：
- provider: deepseek
- base_url: https://api.deepseek.com/v1
- model: deepseek-v4-flash

用户提供其他 provider（如 OpenAI）时，同步设置：
```bash
export COPILOT_LLM_PROVIDER="openai"
export COPILOT_LLM_BASE_URL="https://api.openai.com/v1"
export COPILOT_LLM_MODEL="gpt-4o"
```

### 3. 启动知识索引

```bash
cd /Users/spellbook/Desktop/AI-Meeting-Copilot
export COPILOT_KNOWLEDGE_ROOT="/Users/spellbook/Desktop/AI-Meeting-Copilot/我的知识库/WorldQuant-BRAIN-个人知识库"
export COPILOT_OUTPUT_ROOT="/Users/spellbook/Desktop/AI-Meeting-Copilot/会议纪要"

.venv/bin/python -m copilot_service.cli serve \
  --knowledge-root "$COPILOT_KNOWLEDGE_ROOT" \
  --output-root "$COPILOT_OUTPUT_ROOT"
```

成功标志：stdout 出现 `index ready: X indexed, Y deleted, Z failed`，X ≥ 0 且 Z = 0。
首次索引耗时 5–30 秒（取决于 .md 文件数量和 embedding 模型加载）。

serve 进程为前台阻塞模式。Agent 启动时用后台任务跑，或用户自行 Ctrl+C 停止。

### 4. 一次性 RAG 查询

```bash
cd /Users/spellbook/Desktop/AI-Meeting-Copilot
.venv/bin/python -m copilot_service.cli ask "什么是 BRAIN alpha？"
```

成功标志：
- stdout 输出 LLM 回答文本
- 若知识库无相关内容：输出 `(no relevant knowledge found)`
- 若 API key 缺失：stderr 含 `credential_unavailable`（exit code ≠ 0）

### 5. 实时音频监听

```bash
cd /Users/spellbook/Desktop/AI-Meeting-Copilot
.venv/bin/python -m copilot_service.cli listen
```

成功标志：stderr 输出 `listening (Ctrl+C to stop) ...`。
需 BlackHole 虚拟音频设备（免费下载：https://existential.audio/blackhole/）。
无 BlackHole 时，使用 `--device DEVICE_ID` 指定替代设备。
列出可用设备：`.venv/bin/python -c "from copilot_service.audio.capture import list_devices; import asyncio; print(asyncio.run(list_devices()))"`

## 命令速查

| 命令 | 用途 | agent 触发词 |
|------|------|-------------|
| `copilot ask "..."` | 一次性 RAG 查询 | ask、查、问、RAG 查询 |
| `copilot listen` | 实时音频捕获 + ASR + 回答 | listen、听、开始监听、会议 |
| `copilot serve --knowledge-root PATH --output-root PATH` | 启动知识索引守护 | serve、索引、启动、知识库 |

## 配置（环境变量）

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `COPILOT_API_KEY` | (必填) | LLM API key |
| `COPILOT_KNOWLEDGE_ROOT` | — | Markdown 知识库路径 |
| `COPILOT_OUTPUT_ROOT` | — | 会议输出/索引数据目录 |
| `COPILOT_LLM_PROVIDER` | `deepseek` | LLM provider ID |
| `COPILOT_LLM_BASE_URL` | `https://api.deepseek.com/v1` | LLM API 地址 |
| `COPILOT_LLM_MODEL` | `deepseek-v4-flash` | 模型 ID |

## 排障

| 症状 | 原因 | 修复 |
|------|------|------|
| `ModuleNotFoundError: copilot_service` | 未安装 | `.venv/bin/pip install -e .` |
| `knowledge_root_not_found` | `COPILOT_KNOWLEDGE_ROOT` 路径不存在 | `ls "$COPILOT_KNOWLEDGE_ROOT"` 确认 |
| `credential_unavailable` | 未设置 API key | `export COPILOT_API_KEY="sk-..."` |
| `index ready: … Z failed` (Z > 0) | 索引有失败文件 | 检查 stderr 中的 error code |
| `no audio input device` | BlackHole 未安装 | 安装 https://existential.audio/blackhole/ |
| `runtime_profile_unsupported` | 模型 artifacts 不匹配 | `ls artifacts/` 确认模型文件存在 |
| serve 不检测新文件 | `watchfiles` 版本问题 | `.venv/bin/pip install "watchfiles>=1,<2"` |

## 项目路径

- 开发目录：`/Users/spellbook/Desktop/AI-Meeting-Copilot/`
- Skill 安装目录：`~/.workbuddy/skills/ai-meeting-copilot/`
- 默认知识库：`/Users/spellbook/Desktop/AI-Meeting-Copilot/我的知识库/WorldQuant-BRAIN-个人知识库/`
- 默认输出：`/Users/spellbook/Desktop/AI-Meeting-Copilot/会议纪要/`
- venv：`.venv/`（Python 3.13）
