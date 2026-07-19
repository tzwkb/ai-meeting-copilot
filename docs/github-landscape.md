# GitHub 同类项目扫描

扫描日期：2026-07-17

当前目标：会议期间捕获系统音频，实时转写，从个人知识库检索上下文，并在对方说完后 1–2 秒内显示简短答复草稿。暂不包含虚拟形象、OBS、声音克隆或自动发言。

## 结论

没有发现同时满足“低延迟实时建议、Markdown 事实源、可安全用于工作场景、许可证友好”的现成项目。建议独立实现轻量主链路，只参考或复用许可证允许的基础模块。

## 候选项目

| 项目 | 可借鉴部分 | 不直接采用的原因 | 许可证 |
|---|---|---|---|
| [OpenWhispr](https://github.com/OpenWhispr/openwhispr) | 跨平台音频捕获、实时转写、会议检测、桌面 UI | 产品范围较大，需抽出会议音频层 | MIT |
| [Meetily](https://github.com/Zackriya-Solutions/meetily) | 本地实时转写、Rust 后端、隐私设计 | 重点是会后记录与总结，不是实时答复 | MIT |
| [ObsidianRAG](https://github.com/Vasallo94/ObsidianRAG) | Obsidian 增量索引、来源引用、FastAPI 接口 | 默认 CrossEncoder 重排和 GraphRAG 不适合 1–2 秒快路径；默认使用 ChromaDB | MIT |
| [meeting-copilot](https://github.com/Devleed/meeting-copilot) | 系统音频→VAD→Whisper→RAG→流式建议的最接近原型 | 默认静音等待 4 秒、再次 flush 4 秒；仓库无明确许可证，不能复制代码 | 未声明 |
| [Amurex](https://github.com/thepersonalaicompany/amurex) | Google Meet/Teams 中的实时建议交互 | 多仓库结构；AGPL 合规成本 | AGPL-3.0 |
| [Natively](https://github.com/Natively-AI-assistant/natively-cluely-ai-assistant) | 双通道音频、滚动上下文、本地 RAG、悬浮窗 | 现行许可证明确禁止内部业务使用，不能用于本项目 | Source-available，非开源 |
| [Vexa](https://github.com/Vexa-ai/vexa) | 未来 B 方案的会议 bot 与实时 transcript API | bot 自动入会，超出当前人工参会的 A 方案 | Apache-2.0 |

## 架构影响

1. 音频层优先参考 MIT 项目 OpenWhispr/Meetily，不基于无许可证的 meeting-copilot 复制代码。
2. 知识库可参考 ObsidianRAG 的增量索引与来源引用，但快路径关闭 CrossEncoder 和 GraphRAG。
3. 普通 Markdown 文件夹是事实源；会议时查询预构建的本地索引，不直接扫描 Knowledge Root。
4. 当前 Whisper.cpp profile 在 endpoint/flush 时产出 final；final 到达后执行 E5/Qdrant 检索并先显示本地完整 grounded/no-evidence 草稿。partial 预检索只保留为未来支持 streaming partial 的 ASR adapter 优化，不是当前链路。
5. Natively 仅作为市场与功能参考，不读取或复用其实现。

## 推荐基线

- 桌面端：先做 macOS 版本。
- 音频：系统声音和麦克风分通道捕获；系统通道触发建议，麦克风只补充上下文。
- ASR：流式接口，支持 partial/final transcript 与端点检测。
- 知识源：普通 Markdown Knowledge Root，可用任意编辑器维护。
- 索引：本地 Qdrant，稠密向量 + 稀疏关键词 + metadata filter。
- 生成：低延迟 LLM API，流式输出，首屏限制为 1–2 句。
- UI：普通的置顶建议窗；不实现隐藏、伪装或规避屏幕共享检测。
