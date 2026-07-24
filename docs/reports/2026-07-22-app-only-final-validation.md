# App-only final validation — 2026-07-22

Status: usable on the current Mac; answer quality accepted; 1–2 second latency is not claimed.

## Delivered behavior

- The native macOS App is the only active product entry. The Skill/CLI replacement remains paused.
- Idle and active-without-transcript states do not show a knowledge warning.
- A completed draft without external evidence shows one warning in expanded details only.
- The compact card no longer duplicates the no-evidence warning.
- A grounded draft still shows its source count.
- A real service failure still shows `DEGRADED`; no-evidence and service failure remain separate states.
- A background quality pass cannot replace a healthy DeepSeek answer with a local fallback.
- DeepSeek cold TLS connections have a 1,500 ms connect allowance instead of 500 ms.
- Whisper.cpp uses Flash Attention. Paired local benchmarks found no transcript change and a
  0.10–0.21 second ASR improvement on the selected English and Chinese fixtures.

## End-to-end method

The measured path used real macOS system playback, not transcript or IPC text injection:

```text
macOS `say` playback
  -> All system audio capture
  -> native audio IPC
  -> Whisper.cpp ASR
  -> local E5 + Qdrant retrieval
  -> DeepSeek generation
  -> native App card
  -> auto-saved Markdown minutes
```

This validates the generic system-audio path used by Zoom, Tencent Meeting, WeCom, WeChat voice,
and DingTalk on this Mac. It does not reproduce each product's codec or echo-cancellation behavior.

## Chinese results

| Case | Recognized text | Visible answer | Evidence | App latency | Result |
|---|---|---|---|---:|---|
| BRAIN knowledge | `在World Quant Brain里,Rank of X和TSRank of X over 252 days有什么区别?` | `rank(X)` compares stocks cross-sectionally on one day; `ts_rank(X, 252)` ranks one stock against its own 252-day history | 3 knowledge sources | 3,126 ms | Quality pass; latency above 2 s |
| General knowledge | `TCP和UDP的实际区别是什么?分别适合什么使用场景?` | TCP is reliable, ordered and connection-oriented; UDP is connectionless, lower-latency and suitable for streaming/gaming | no external source; no fabricated citation | 3,775 ms | Quality pass; latency above 2 s |
| Final packaged App UI check | `和UDP的实际区别是什么分别适合什么使用场景` while unrelated system audio overlapped | The App still inferred and correctly compared TCP and UDP | compact warning: 0; expanded warning: 1 | 3,133 ms | UI and answer pass; ASR dropped `TCP` |

The first two cases were spoken in a controlled playback window. The final packaged-App check ran
while other system audio was also audible; it is retained as a realistic overlap observation, not
reported as a clean ASR accuracy pass.

## UI state checks

| State | Expected | Actual |
|---|---|---|
| App idle | no knowledge warning | pass |
| Meeting active, no recognized speech | no knowledge warning | pass |
| Draft present, no external evidence, compact | no warning | pass |
| Same draft, details expanded | exactly one warning | pass |
| Degraded service fixture | `DEGRADED` and error code remain visible | pass |

## Automated regression

| Suite | Result |
|---|---|
| Python service, native project working directory | 1,440 passed, 7 skipped, 2 warnings |
| Swift package | 310 passed |
| Xcode App unit tests | 52 passed |
| Targeted warning-state UI tests | 2 passed |
| Debug runtime artifact/profile/stager tests | 93 passed |
| Whisper bootstrap contract | 10 passed |
| Code signing and designated requirement | pass |

The first Python invocation was mistakenly launched from the repository root. It produced 31
relative-path fixture failures (`1,377 passed, 8 skipped`) because contract scripts resolved under
`/Users/spellbook/Desktop/scripts`. The retry used the project's native `python-service` working
directory and passed `1,440` tests. First-run and retry results are intentionally reported
separately.

## Current files

- App: `/Users/spellbook/Desktop/AI-Meeting-Copilot/MeetingCopilot-Debug.app`
- Knowledge: `/Users/spellbook/Desktop/AI-Meeting-Copilot/我的知识库`
- Minutes: `/Users/spellbook/Desktop/AI-Meeting-Copilot/会议纪要`
- Final UI test minutes: `会议纪要/meetings/2026-07-22/0458-Meeting 12-58-18.md`
- Chinese/English controlled test minutes: `会议纪要/meetings/2026-07-22/0427-Meeting 12-27-22.md`

The final UI test meeting captured other system output that played while `All system audio` was
active. Raw audio was not saved, but recognized transcript and suggestions were auto-saved to that
Markdown file by design.

## Remaining gap

Chinese answer quality and the warning-state behavior pass. The current first-draft result remains
about 3.1–3.8 seconds, so the original 1–2 second target is not met. Further dual-ASR speculation was
not implemented; the current version is intentionally kept as the simpler, higher-accuracy path.
