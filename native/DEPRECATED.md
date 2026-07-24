# Canonical Runtime — Swift macOS App

`native/` 中的 Swift macOS App 是当前唯一的会议会话入口与运行时所有者，并未废弃。

App 负责系统音频采集、会议状态、悬浮 UI，并监督 `python-service/` 中唯一的 Python Service。
该 Service 负责 ASR、RAG、LLM、会议记忆与自动保存。

Codex Skill、`bin/copilot`、`启动会议助手.command` 和直接双击都只会打开或聚焦同一个
`MeetingCopilot-Debug.app`，不会创建第二套 Python `listen`、`serve`、`ask` 运行时。

本文件保留原名仅为兼容历史文档链接；文件名不代表当前架构状态。
