# Limitations

- Meeting capture starts manually. The app does not silently join or monitor meetings.
- Suggestions are drafts only. A human must speak, edit, or send every response.
- System-audio capture can include notifications, shared video, or unrelated audio routed through
  the selected device. Process selection and user review remain necessary.
- Hard termination can lose up to the current five-second persistence window, though the last
  complete Markdown checkpoint remains recoverable.
- Draft generation depends on the configured network LLM. Local ASR and retrieval can continue,
  and an extractive fallback may appear, but cloud-quality generation is unavailable offline.
- Chinese/English mixed speech is supported by design, but accents, overlap, low volume, Bluetooth
  mode changes, and device switching require the recorded platform/device acceptance matrix.
- Platform status is not inferred from code or synthetic tests. Enterprise WeChat, Tencent
  Meeting, WeChat voice, Zoom, DingTalk, and browser-meeting results remain unverified until the
  authorized matrix is completed.
- The app has no hidden screen-share, camera, autonomous-speaking, message-sending, Accessibility,
  or Automation behavior.
- Models are first-run downloads. A complete immutable set must pass license and hash checks before
  providers can start; runtime code is bundled and is never installed into Application Support.
- Distribution requires a signed, notarized arm64 app plus a real macOS 14.2.x clean-machine run.
  Current repository placeholders do not constitute a distributable release.
- IPC has no separate initial-knowledge-index-ready event. Session start is guarded by runtime
  readiness, and validation uses an ordered start/heartbeat barrier plus per-turn SourceRef audits;
  this attests readiness without a fixed delay, but it does not expose detailed indexing progress.
