# AI Meeting Copilot

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)
[![macOS](https://img.shields.io/badge/macOS-14.2%2B-silver.svg)](https://www.apple.com/macos/)
[![Python](https://img.shields.io/badge/Python-3.12-blue.svg)](https://www.python.org/)
[![Swift](https://img.shields.io/badge/Swift-6-orange.svg)](https://swift.org/)

[English](README.md) | 中文

**macOS 本地会议副驾驶。** 监听授权的会议音频，从 Markdown 知识库检索证据，在悬浮窗中实时显示回答建议——快速、私密、音视频不上传。当前版本不会自动发言或发送消息。

## 为什么选它

其他会议工具会把你的音频上传到云端。AI Meeting Copilot 不会。ASR 通过 whisper.cpp 本地运行，Embedding 通过 ONNX 本地运行。只有 LLM 调用会离开本机——而且你自带 API Key（DeepSeek / OpenAI 兼容接口均可）。原始音频从不落盘。

## 立即使用

1. 双击 `MeetingCopilot-Debug.app`、运行 `启动会议助手.command`，或对 Codex 说“启动会议助手”。
2. 把 `.md` 知识资料放进 `我的知识库/`；每个子文件夹可以作为一个主题或项目子库。
3. 在 App 内点击 **Start**——纪要自动保存到 `会议纪要/`。

App、知识库和纪要目录必须保持同级。当前 App 是绑定本机源码和 Python 环境的 Debug 版本，不适合复制到其他 Mac。

三种启动方式都只会打开或聚焦同一个 `MeetingCopilot-Debug.app`。Skill 和 `bin/copilot` 只是控制面的启动、检查与排障入口；它们不会另起 `listen`、`serve`、`ask`、Qdrant 或音频链路，也不会绕过 App 的 **Start** 操作自行录音。

## 目录速览

| 目录 | 用途 |
|---|---|
| `MeetingCopilot-Debug.app` | 当前可直接打开的 macOS App |
| `bin/copilot` | Skill/终端共用的安全启动与只读诊断入口 |
| `启动会议助手.command` | Finder 启动入口，只委托给 `bin/copilot start` |
| `我的知识库/` | 用户导入的 Markdown 事实源，可包含多个子库 |
| `会议纪要/` | 自动保存的会议 Markdown |
| `native/` | Swift/macOS 界面、音频采集与 App 测试 |
| `python-service/` | 转写、检索、Qdrant、LLM 和纪要服务 |
| `artifacts/` | 本地 ASR 与 embedding 模型，运行必需 |
| `config/` | Debug 运行配置和配置 schema |
| `contracts/` | Swift 与 Python 之间的 IPC 协议 |
| `scripts/` | 构建、模型下载、验证和开发脚本 |
| `benchmarks/` | CI 基准测试配置、fixture 与 schema |
| `packaging/` | 发布打包 manifest 和模型锁文件 |
| `docs/` | 架构、运行手册、限制、设计历史和验证证据 |

完整目录说明及知识库导入方法见 [`docs/目录说明与知识库导入.md`](docs/目录说明与知识库导入.md)。

## 架构

```
Codex Skill / 双击 App / 启动会议助手.command
└─ 控制面：校验、启动、聚焦、排障
        ↓ 打开同一个 App
macOS App（SwiftUI，会话唯一所有者）
├─ Core Audio Tap → 系统音频
├─ 麦克风近端语音（过滤静音幻觉与对方串音，仅做上下文）
├─ 全局快捷键 + 悬浮建议窗
└─ 监督唯一的本地 Python Service
        ↕ 127.0.0.1 WebSocket（随机令牌）
Python Service（唯一数据面运行时）
├─ ASR（whisper.cpp large-v3-turbo，Metal/CoreML 加速）
├─ 一个 Markdown 监控器统一增量索引所有子库
├─ Embedding（multilingual-e5-small，ONNX）
├─ Qdrant（本地持久化，混合稠密 + 稀疏检索）
├─ LLM（DeepSeek / OpenAI-compatible，流式输出）
└─ 会议纪要自动保存（5 秒原子写入）
```

建议草稿延迟目标：一句话结束后 p95 ≤ 2 秒。

## 开发入口

```bash
cd python-service
uv sync --frozen --group dev
uv run pytest                    # Python 全量测试
```

Swift Package 测试：

```bash
swift test --package-path native/Packages/MeetingCopilotKit
```

详细运行说明： [`docs/runbook.md`](docs/runbook.md)。已知限制： [`docs/limitations.md`](docs/limitations.md)。

## 隐私

- 原始音频：永不落盘
- ASR + Embedding：全部本地（whisper.cpp / ONNX）
- LLM：BYOK——你的 DeepSeek/OpenAI Key，你的账单
- 会议纪要：本地自动保存，你完全控制
- 凭据：Release 模式存 macOS Keychain

## 当前状态

Debug 构建。仅支持 macOS 14.2+ Apple Silicon。持续开发中。

## 许可证

GNU AGPL v3 — 详见 [LICENSE](LICENSE)。
