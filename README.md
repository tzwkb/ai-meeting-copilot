# AI Meeting Copilot

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)
[![macOS](https://img.shields.io/badge/macOS-14.2%2B-silver.svg)](https://www.apple.com/macos/)
[![Python](https://img.shields.io/badge/Python-3.12-blue.svg)](https://www.python.org/)
[![Swift](https://img.shields.io/badge/Swift-6-orange.svg)](https://swift.org/)

English | [中文](README_ZH.md)

**macOS-native meeting copilot.** Listens to authorized meeting audio, retrieves evidence from your local Markdown knowledge base, and displays suggestion drafts in an overlay — fast, private, and fully offline-capable. The current version does not auto-speak or send messages.

## Why

Every meeting tool uploads your audio to the cloud. AI Meeting Copilot doesn't. ASR runs locally via whisper.cpp. Embeddings run locally via ONNX. Only the LLM call leaves your machine — and you bring your own API key (DeepSeek, OpenAI-compatible). Raw audio never touches disk.

## Quick Start

1. Double-click `MeetingCopilot-Debug.app`, run `启动会议助手.command`, or ask Codex to “start the meeting copilot.”
2. Organize your Markdown knowledge files under `我的知识库/`; each subdirectory may represent a separate subject or project library.
3. Click **Start** in the app — minutes auto-save to `会议纪要/`.

The app, knowledge base, and minutes directories must stay at the same level. The current Debug build is tied to your local source tree and Python environment; it is not portable to other Macs.

All three launch paths open or focus the same `MeetingCopilot-Debug.app`. The Skill and `bin/copilot` are control-plane launch and diagnostic helpers; they do not run a separate `listen`, `serve`, `ask`, Qdrant, or audio pipeline, and they never start recording without the app's **Start** action.

## Directory Map

| Directory | Purpose |
|---|---|
| `MeetingCopilot-Debug.app` | Runnable macOS app (Debug build) |
| `bin/copilot` | Safe Skill/terminal launcher and read-only diagnostics |
| `启动会议助手.command` | Finder launcher that delegates to `bin/copilot start` |
| `我的知识库/` | User-supplied Markdown knowledge sources, including multiple sublibraries |
| `会议纪要/` | Auto-saved meeting minutes |
| `native/` | Swift/macOS UI, audio capture, app tests |
| `python-service/` | ASR, retrieval, Qdrant, LLM, and minutes |
| `artifacts/` | Local ASR & embedding models (required at runtime) |
| `config/` | Debug runtime profiles and schema |
| `contracts/` | Swift ↔ Python IPC protocol spec |
| `scripts/` | Build, model fetch, validation, and dev tooling |
| `benchmarks/` | CI benchmark configs, fixtures, schemas |
| `packaging/` | Release manifests and model lockfiles |
| `docs/` | Architecture, runbook, limitations, design history, reports |

Full directory guide and knowledge base setup: [`docs/目录说明与知识库导入.md`](docs/目录说明与知识库导入.md).

## Architecture

```
Codex Skill / double-click / 启动会议助手.command
└─ Control plane: validate, launch, focus, diagnose
        ↓ opens the same app
macOS App (SwiftUI, sole session owner)
├─ Core Audio Tap → system audio
├─ Near-end microphone speech (silence hallucinations and remote bleed filtered; context only)
├─ Global hotkey + overlay window
└─ Supervises one local Python Service
        ↕ 127.0.0.1 WebSocket (random token)
Python Service (sole data-plane runtime)
├─ ASR (whisper.cpp large-v3-turbo, Metal/CoreML)
├─ One Markdown watcher + incremental indexing for all sublibraries
├─ Embedding (multilingual-e5-small, ONNX)
├─ Qdrant (local, hybrid dense + sparse)
├─ LLM (DeepSeek / OpenAI-compatible, streaming)
└─ Auto-save meeting Markdown (5s atomic writes)
```

p95 suggestion latency target: ≤ 2 seconds from sentence end.

## Dev Quickstart

```bash
cd python-service
uv sync --frozen --group dev
uv run pytest                    # full Python suite
```

Swift Package tests:

```bash
swift test --package-path native/Packages/MeetingCopilotKit
```

Full runbook: [`docs/runbook.md`](docs/runbook.md). Known limitations: [`docs/limitations.md`](docs/limitations.md).

## Privacy

- Raw audio: never saved to disk
- ASR + embeddings: fully local (whisper.cpp, ONNX)
- LLM: BYOK — your DeepSeek/OpenAI key, your billing
- Meeting minutes: auto-saved locally, under your control
- Credentials: macOS Keychain (release mode)

## Status

Debug build. macOS 14.2+ Apple Silicon only. Under active development.

## License

GNU AGPL v3 — see [LICENSE](LICENSE).
