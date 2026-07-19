# Limitations

- Meeting capture starts manually. The app does not silently join or monitor meetings.
- Start can remain `Starting` for up to 60 seconds while the mandatory knowledge scan reconciles
  Markdown. Audio capture remains inactive until the service accepts the session; a timeout or
  non-transient rejection therefore cannot create a frontend-only active meeting.
- Suggestions are drafts only. A human must speak, edit, or send every response.
- System-audio capture can include notifications, shared video, or unrelated audio routed through
  the selected device. Process selection and user review remain necessary.
- Hard termination can lose up to the current five-second persistence window, though the last
  complete Markdown checkpoint remains recoverable.
- The first complete draft does not depend on the network LLM: it is a bounded local evidence
  excerpt or an explicit no-evidence prompt. Cloud-quality finals and adaptive refinements remain
  unavailable offline. Cloud streaming deltas are intentionally hidden, so a slow or rejected
  cloud answer leaves the conservative local draft visible.
- Cloud finals/refinements are accepted only when every complete cited sentence is a strict
  extractive match to trusted source text and citation metadata agrees. Correct paraphrases can be
  rejected; this is an intentional false-negative tradeoff against unsupported meeting answers.
- Chinese/English mixed speech is supported by design, but accents, overlap, low volume, Bluetooth
  mode changes, and device switching require the recorded platform/device acceptance matrix.
- The current source-debug ASR is Whisper.cpp `large-v3-turbo-q5_0` on Metal and transcribes the
  buffered utterance only at endpoint/flush. It does not provide a separately validated streaming
  partial-latency claim, and the real-endpoint gate's `zh`/`en`/`mixed` counts come from authorized
  fixture metadata rather than Whisper language classification.
- The hybrid evidence gate is calibrated only to the current private fixture: dense cosine
  `>=0.85`, or dense `>=0.80` together with sparse `>=0.90` for the same candidate. Attempt 27
  rejected one no-evidence variation at dense `0.797502` / sparse `0.960906`, but still missed
  three evidence turns. Broader documents and wording require a new calibration set; RRF itself is
  not evidence confidence, and sparse-only candidates remain ineligible.
- Platform status is not inferred from code or synthetic tests. Enterprise WeChat, Tencent
  Meeting, WeChat voice, Zoom, DingTalk, and browser-meeting results remain unverified until the
  authorized matrix is completed.
- The app has no hidden screen-share, camera, autonomous-speaking, message-sending, Accessibility,
  or Automation behavior.
- Avatar generation, voice cloning, autonomous speaking, and autonomous message sending are out of
  scope. The user must review and deliver every suggestion.
- The current Debug/source-debug credential is plaintext at the fixed path
  `~/Library/Application Support/AI-Meeting-Copilot/Credentials/deepseek.key`. Its container and
  parent directory are current-effective-user `0700`, and the regular file is current-effective-user
  `0600`, but any process running as the same UID can read it. This local-file backend is not a
  Release credential design. The project custom Keychain has been deleted and default/search-list
  state is login-only; Release still requires a signed App and Data Protection Keychain.
- Models are first-run downloads. A complete immutable set must pass license and hash checks before
  providers can start; runtime code is bundled and is never installed into Application Support.
- The directly double-clickable `MeetingCopilot-Debug.app` is a current-Mac debug convenience. It
  stores this repository's absolute path in its `Info.plist` and depends on the local source tree and
  `.venv`; it is not portable, notarized, or suitable to copy to another Mac as a Release build.
- A fallback Knowledge Root identity is path-bound: the same canonical path on the same volume
  reuses its complete UUID and proof, and the mandatory scan reconciles replacement content. Moving
  the directory or transferring it to another volume creates a new identity and rebuilds the index.
- Distribution requires a signed, notarized arm64 app plus a real macOS 14.2.x clean-machine run.
  The current archive is mechanically arm64-only at minOS 14.2 and passes strict local code-sign
  verification, but it is ad-hoc signed, has no TeamIdentifier, is rejected by Gatekeeper, and its
  clean-machine smoke stops at `bundled service missing`. `release-locks` is fail-closed because the
  final runtime profile and distribution map do not exist. These results do not constitute a
  distributable release.
- The fresh regression passes Python 1160 tests with 7 skipped and 2 warnings, Ruff, strict mypy over
  110 files, an unchanged 127-package uv lock, Swift 216 tests with zero failures, Xcode Debug
  `build-for-testing`, Xcode Release build, and `git diff --check`. The app-hosted UI run does not
  execute a test case: `MeetingCopilotUITests-Runner`
  starts, then exits 65 after 65.72 seconds with `Timed out while enabling automation mode`; xcresult
  records 0 passed and one runner initialization failure. This is an unresolved validation-environment
  gap, not an Xcode test pass or a product release result.
- The delivery launcher and App process/source-root environment smoke passed. Accessibility window
  observation was blocked because the Mac was locked; no visible-window or interactive UI success is
  claimed from that observation.
- The fresh local-file source-debug runtime smoke reached 100 of 100 complete, non-degraded responses
  within two seconds at `260.730958 ms` p50 and `841.292667 ms` p95. Initial LLM attempt/success
  coverage was 100%/98%; evidence misses, no-evidence false positives, fabricated citations, scanner
  findings, stale UI updates, and recorded protocol anomalies were zero. It remains
  `provisional_unvalidated` and `release_eligible=false`.
- The native report's duplicate/incomplete/late/orphan suggestion counters observe events after
  the WebSocket UI freshness filter. A zero count proves no anomaly reached the recorder; it is not
  a packet-level proof that the service never emitted an obsolete late event.
- No current-tree two-hour soak was run. The older corrected strict two-hour soak is historical only:
  it passed with 242/242 samples, 5/5 warmups, 240/240 workload
  turns, native/service RSS slopes `0.003770` / `0.040026 MiB/min`, zero queue growth, zero orphan
  connections, and attested service exit/cleanup. It used a fake deterministic workload and is not
  evidence of real-endpoint latency, platform capture behavior, or signed-bundle durability. It pins
  the native driver and records source-fixture/service process identity, but does not cryptographically
  bind the complete Python source tree, runtime profile, or schemas. A fresh two-hour soak is deferred
  stability/release-hardening work and is not an immediate Debug-use blocker.
- IPC has no separate initial-knowledge-index-ready event or detailed indexing progress. Session
  start uses an ordered start/heartbeat barrier. A transient `knowledge_index_not_ready` may appear
  only in content-free service metrics with no transcript, suggestion, Markdown, or other body text;
  it must not reach the suggestion UI or precede rejected audio frames. The real UI startup,
  latency, index-migration, stale-index move, and final packaging checks remain pending and are not
  claimed by this limitation statement.
