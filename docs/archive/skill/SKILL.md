---
name: ai-meeting-copilot
description: Use when a macOS meeting needs AI Meeting Copilot to be launched, operated, checked, or connected to a Markdown knowledge base; triggers include 会议助手、启动会议、开始监听、暂停、结束会议、知识库、RAG、copilot.
---

# AI Meeting Copilot

## Core contract

This Skill is the control entry for the existing macOS App. It is not a second meeting engine.

```text
Skill / double-click
        ↓
MeetingCopilot-Debug.app (single App)
        ↓ supervises
Python Service (single ASR → RAG → LLM → autosave runtime)
```

Both entry paths must reuse the same App, Python Service, Qdrant index, meeting ID, memory, and minutes.

## Repository

```bash
COPILOT_REPOSITORY="${AI_MEETING_COPILOT_REPOSITORY_ROOT:-/Users/spellbook/Desktop/AI-Meeting-Copilot}"
test -x "$COPILOT_REPOSITORY/bin/copilot"
```

If the check fails, report the missing path. Do not bootstrap another Python project.

## Intent workflow

| User intent | Required action |
|---|---|
| 启动/打开会议助手 | Run `"$COPILOT_REPOSITORY/bin/copilot" start`. This opens or focuses the App; it does not start recording. |
| 状态/为什么不能启动 | Run `status --json`, then `doctor --json` only if a gap needs diagnosis. |
| 开始会议/开始监听 | Open/focus the App, then use **REQUIRED SUB-SKILL:** `computer-use:computer-use` to press the visible Start control and verify the UI becomes active. |
| 暂停/继续/立即生成草稿/结束会议 | Use `computer-use:computer-use` on the existing App and verify the resulting UI state. End must use the App's End flow so autosave can finish. |
| 设置知识库/API/模型 | Open Setup in the App. Keep multiple Markdown sublibraries under the selected knowledge root; the supervised Service updates the one index. |
| 查看 canonical paths | Run `paths --json`. |

If `computer-use:computer-use` is unavailable, still open/focus the App and state which visible control remains for the user. Do not replace the missing UI action with process signals.

## Hard boundaries

- Never run `copilot listen`, `copilot serve`, `copilot ask`, `python -m copilot_service.cli`, or `sounddevice` for a real meeting.
- Never start a separate Qdrant, watcher, ASR, or LLM meeting process.
- Never use `killall MeetingCopilot`, broad `pkill`, or kill/relaunch as Start/Stop.
- Never read, print, copy, export, or inject a credential file. Credentials are entered in App Setup and managed by its credential flow/Keychain.
- Never claim a meeting is recording merely because the App process exists. `status` reports process readiness, not the Start/Pause/End state.
- Never index `会议纪要/`, Qdrant data, artifacts, generated indexes, or repository internals as knowledge sources.

## Commands

```bash
"$COPILOT_REPOSITORY/bin/copilot" start
"$COPILOT_REPOSITORY/bin/copilot" status --json
"$COPILOT_REPOSITORY/bin/copilot" doctor --json
"$COPILOT_REPOSITORY/bin/copilot" paths --json
```

Interpretation:

- `app_installed=false`: build/package the repository's one Debug App; do not use the removed CLI as fallback.
- `app_running=true`: focus the existing instance; do not restart it.
- `python_runtime_available=false`: repair `python-service/.venv`; do not create a root `.venv`.
- Missing knowledge/output directory: report the exact path or fix it only when the user requested setup.

## Knowledge-base rules

`我的知识库/` is the Markdown fact source. Each immediate child directory may be a separate sublibrary, for example:

```text
我的知识库/
├─ WorldQuant-BRAIN/
├─ Localization/
└─ Product/
```

The App selects the knowledge root. The supervised Service scans supported Markdown, chunks and embeds it, and updates its local Qdrant index. Meeting queries only search that index; they do not rescan the source tree on the hot path.

## Verification

After an operation, verify the corresponding boundary:

- Launch: `status --json` shows the same canonical App path and `app_running=true`.
- Start/Pause/End: inspect the App's visible controls/status through computer use.
- Setup: inspect the App's configured paths; do not infer them from the current shell directory.
- End: wait for the App's End transition; do not force-quit during save/finalize.

## Common mistakes

| Mistake | Correct action |
|---|---|
| “CLI is faster to start.” | It loses the canonical meeting state and duplicates Qdrant/runtime ownership; open the App. |
| “Restart guarantees a clean state.” | It can discard an accepted or saving meeting; focus the existing App. |
| “No evidence means no answer.” | The canonical runtime still asks the LLM and labels weak/no evidence; do not bypass it. |
| “Process is running, so meeting is active.” | Confirm the App's actual UI state. |
