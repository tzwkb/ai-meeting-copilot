# AI Meeting Copilot

macOS 本地会议问答助手：监听授权的会议音频，从本地 Markdown 知识库检索证据，并在界面中快速显示建议草稿。当前版本不会自动发言或发送消息。

## 立即使用

1. 双击 `MeetingCopilot-Debug.app`。
2. 把知识资料放进 `我的知识库`，格式为 `.md`。
3. 开始会议；纪要会自动保存到 `会议纪要`。

App、知识库和纪要目录必须保持同级。当前 App 是绑定本机源码和 Python 环境的 Debug 版本，不适合复制到其他 Mac。

## 根目录速览

| 项目 | 用途 |
|---|---|
| `MeetingCopilot-Debug.app` | 当前可直接打开的 macOS App |
| `我的知识库/` | 用户导入的 Markdown 事实源 |
| `会议纪要/` | 自动保存的会议 Markdown |
| `native/` | Swift/macOS 界面、音频采集与 App 测试 |
| `python-service/` | 转写、检索、Qdrant、LLM 和纪要服务 |
| `artifacts/` | 本地 ASR 与 embedding 模型，运行必需 |
| `config/` | 当前 Debug 运行配置和配置 schema |
| `contracts/` | Swift 与 Python 之间的 IPC 协议 |
| `scripts/` | 构建、模型、验证和开发脚本 |
| `benchmarks/` | 测试配置、fixture、schema 与基准工具 |
| `packaging/` | 打包、模型和运行时锁定信息 |
| `docs/` | 架构、运行手册、限制、计划和验证证据 |

完整目录说明及知识库导入方法见 [`docs/目录说明与知识库导入.md`](docs/目录说明与知识库导入.md)。

## 开发入口

```bash
cd python-service
uv sync --frozen --group dev
uv run pytest
```

Swift Package 测试：

```bash
swift test --package-path native/Packages/MeetingCopilotKit
```

详细运行和发布状态见 [`docs/runbook.md`](docs/runbook.md) 与 [`docs/limitations.md`](docs/limitations.md)。
