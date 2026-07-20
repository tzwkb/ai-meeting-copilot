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

1. Double-click `MeetingCopilot-Debug.app`.
2. Drop your Markdown knowledge files into `我的知识库/`.
3. Start a meeting — minutes auto-save to `会议纪要/`.

The app, knowledge base, and minutes directories must stay at the same level. The current Debug build is tied to your local source tree and Python environment; it is not portable to other Macs.

## Directory Map

| Directory | Purpose |
|---|---|
| `MeetingCopilot-Debug.app` | Runnable macOS app (Debug build) |
| `我的知识库/` | User-supplied Markdown knowledge sources |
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
macOS App (SwiftUI)
├─ Core Audio Tap → system audio
├─ Microphone capture (context only)
├─ Global hotkey + overlay window
└─ Local process manager
        ↕ 127.0.0.1 WebSocket (random token)
Python Service
├─ ASR (whisper.cpp large-v3-turbo, Metal/CoreML)
├─ Markdown watcher + incremental indexing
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
uv run pytest                    # 1428 tests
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
