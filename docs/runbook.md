# AI Meeting Copilot runbook

Canonical architecture: the Swift macOS App owns meeting state and supervises exactly one Python
Service for ASR, RAG, LLM generation, and autosave. The Codex Skill, `bin/copilot`, Finder
double-click, and `启动会议助手.command` are control-plane entry points to the same App; none is an
independent meeting runtime or Python `listen`/`serve`/`ask` pipeline.

Immediate-use status: the supplied Debug App is usable on the current development Mac by opening it
directly from the repository root. It launches from a private Debug runtime copy under Application
Support so macOS does not need broad Desktop-folder access. This is a source-backed Debug workflow,
not a distributable Release. The existing
arm64-only minOS 14.2 archive remains ad-hoc signed, Gatekeeper rejects it, and its clean-machine
smoke stops at `bundled service missing`; no signed/notarized clean-machine release is claimed.

## Source development (Debug only)

Source launch is an explicit opt-in. A packaged local Debug App uses its signed Info.plist marker as
the authoritative staged-runtime root, so Finder and Skill launches cannot diverge because of a
stale launchd environment value. An unmarked Xcode Debug build may instead use
`AI_MEETING_COPILOT_REPOSITORY_ROOT=/absolute/path/to/repository` in its launch environment; the app
does not infer a source checkout from build paths. The service must be launched with the checked-in
Debug/source profile and must report `provisional_unvalidated`. Settings shows an orange
development-runtime banner while this profile is active.

The directly opened Debug App does not read executable code or model artifacts from the Desktop
checkout. `scripts/dev/stage-local-debug-runtime.py` copies the selected Python environment,
service source, Debug profile, artifact manifests, and only their declared runtime payloads into
`~/Library/Application Support/AI Meeting Copilot/DebugRuntime`. The App marker points to that copy.
Re-run the staging and local packaging scripts after changing service code, dependencies, the Debug
profile, or selected model artifacts. Do not edit the staged copy by hand.

```bash
backup_root="$(mktemp -d "/Users/spellbook/.Trash/AI-Meeting-Copilot-restage.XXXXXX")"
python-service/.venv/bin/python -I -B scripts/dev/stage-local-debug-runtime.py \
  --repository-root /Users/spellbook/Desktop/AI-Meeting-Copilot \
  --destination "/Users/spellbook/Library/Application Support/AI Meeting Copilot/DebugRuntime" \
  --backup-root "$backup_root"
python-service/.venv/bin/python -I -B scripts/dev/package-local-debug-app.py \
  --source-app /tmp/meeting-copilot-session-readiness/Build/Products/Debug/MeetingCopilot.app \
  --repository-root /Users/spellbook/Desktop/AI-Meeting-Copilot \
  --runtime-root "/Users/spellbook/Library/Application Support/AI Meeting Copilot/DebugRuntime" \
  --delivery-directory /Users/spellbook/Desktop/AI-Meeting-Copilot \
  --backup-root "$backup_root"
```

The Debug credential is plaintext at the fixed path
`~/Library/Application Support/AI-Meeting-Copilot/Credentials/deepseek.key`. The
`AI-Meeting-Copilot` container and `Credentials` directory must both be owned by the current
effective user with mode `0700`; the regular, non-symlink file must have the same owner and mode
`0600`. This protects it from other user accounts, but any process running as the same UID can read
it. Provision or replace it interactively from the repository root; the tool reads one value from
stdin and never accepts the key in argv or environment variables:

```bash
python-service/.venv/bin/python -I -B scripts/dev/store-diagnostic-credential.py
```

The key must never enter Git, argv, environment variables, UserDefaults, WebSocket messages, logs,
reports, or the delivery directory. `local_file` is allowed only in Debug/source-debug. Release
rejects it before credential read or service launch, remains Keychain-only, and requires a signed
App plus Data Protection Keychain before distribution. The project-specific custom Keychain has
been deleted; the user default Keychain and search list are login-only. Do not reset or alter the
login Keychain.

The checked-in Debug profile selects the unquantized Whisper.cpp `large-v3-turbo` on Metal with
five-way beam search and a bounded terminology prompt derived locally from Markdown filenames,
headings, and technical identifiers. It also selects the locked
`intfloat/multilingual-e5-small` ONNX artifact, and `qdrant-client-local`. Whisper buffers 20-ms
frames in memory and performs transcription once at endpoint or explicit flush; the selected
endpoint-silence setting is 500 ms. This is intended to avoid splitting the measured T10 fixture at
its roughly 455 ms clause pause; it adds endpoint delay and remains subject to real-audio rerun and
meeting calibration. The
runtime reports the exact ASR, embedding, vector-store, and
LLM provider IDs plus the ASR, embedding, and LLM model IDs. A missing stage or identity drift
between measured requests fails the real-endpoint report.

Hybrid retrieval uses score-aware RRF to order candidates. External evidence is admitted when the
same candidate has raw E5 dense cosine `>=0.85`, or dense `>=0.80` together with sparse score
`>=0.90`; sparse-only candidates never become evidence. Attempt 27 observed one no-evidence
variation at dense `0.797502` / sparse `0.960906`, which the `0.80` paired boundary rejects. Treat
these values as private-fixture provisional calibration, not a general production threshold.

Release accepts only a bundled `final_validated` runtime. It rejects source/source-fixture launch
modes and `--debug-source-profile`. Debug startup and real-model smokes establish execution only;
they do not establish formal ASR quality, retrieval quality, or a real 1-2 second response SLA.

## Immediate use on the current development Mac

1. In the repository root, either double-click `MeetingCopilot-Debug.app`, run
   `bin/copilot start`, run `启动会议助手.command`, or ask Codex to “start the meeting copilot.” Each
   method opens or focuses that same App. The launchers do not kill a running instance or begin
   recording. Its `Info.plist` points to the current Mac's private Debug runtime copy in Application
   Support, so Finder launch can start the local service without Desktop-folder permission.
2. In Settings, select one Markdown Knowledge Root. The repository's `我的知识库` directory can hold
   multiple topic/project subdirectories; the single supervised Service watches and incrementally
   indexes all Markdown below that root into the root's local index.
3. Select a separate meeting-output directory, such as the repository's `会议纪要`; do not place output
   under the Knowledge Root.
4. Manually allow microphone and system-audio recording permissions when macOS asks.
5. Start the meeting from the App. The control may remain `Starting` for up to 60 seconds while the
   mandatory knowledge scan reconciles the selected Markdown. Audio capture remains inactive until
   the service accepts the session; the App does not expose active meeting controls during this
   wait. The App suggests text only; the user remains the speaker and sender.

The current App is
`/Users/spellbook/Desktop/AI-Meeting-Copilot/MeetingCopilot-Debug.app`.

### Knowledge identity and startup

When Foundation cannot provide a stable document identifier, the local fallback identity is bound
to the Knowledge Root's canonical path and volume. Reopening the same canonical path on the same
volume reuses the complete UUID and identity proof. Replacing content at that path keeps the
identity, but the mandatory scan reconciles changed, added, and deleted Markdown before a meeting
is accepted. Moving the root to another path or transferring it to another volume creates a new
identity and rebuilds its index.

During `Starting`, transient `knowledge_index_not_ready` events may be written only to the
content-free service metrics. These records contain no transcript, suggestion, Markdown, or other
body text. The transient code must not reach the suggestion UI and must not precede rejected audio
frames, because capture remains inactive until acceptance.

## Future Release first launch

1. Install the notarized app under `/Applications` and let Gatekeeper assess it.
2. Grant microphone and approved system-audio recording permissions when macOS asks. The app does
   not request Accessibility, Automation, broad file access, or disabled library validation.
3. Select a Knowledge Root containing Markdown files. Select a separate meeting-output directory;
   generated meeting notes are excluded from knowledge indexing.
4. Review every displayed model license ID, license-text SHA-256, and canonical link. Accept each
   separately. The bundled service downloads at most two artifacts concurrently, verifies the
   immutable manifest, and activates the complete set atomically.
5. Enter the LLM API credential in the signed App's future Data Protection Keychain flow. The native
   app sends it through the dedicated stdin envelope; it is held only in service memory and is never
   written to logs.

## Meetings

- “Start the meeting copilot” opens or focuses the App. Recording begins only after the App's
  **Start** action; pause, resume, and end continue through the App's existing state machine.
- Start capture manually after confirming the meeting is authorized.
- Use pause/resume when the meeting context should stop or continue.
- Use the language shortcut to cycle Auto, Chinese, and English output.
- The meeting overlay has no visible `Regenerate` button. The `⌘↵` shortcut may retry the latest
  completed remote utterance; the selected Whisper.cpp profile still creates its first answer
  automatically at endpoint/flush.
- The first visible response may be a bounded cloud-streaming prefix ending in `…`. It carries no
  citations and is replaced by the first complete answer. Half numbers, unfinished English words,
  Markdown markers, and incomplete citation tokens are not shown. If the stream fails after a
  prefix, the degraded final keeps that same text rather than switching to a contradictory answer.
- Complete cloud answers may synthesize or paraphrase retrieved knowledge. Only exact permitted
  citation IDs are retained; cited sources appear only when the answer event actually references
  them. With insufficient evidence, the model still answers from general knowledge while the UI
  keeps the no-knowledge warning.
- End the meeting explicitly. The app writes Markdown checkpoints approximately every five
  seconds and finalizes the note on a normal end.
- The app only suggests text. The user remains the speaker and sender.

## Recovery

On restart, the app lists unfinished `.inprogress.md` meetings by server-issued meeting ID. Resume
the intended meeting or archive it. Recovery never interprets a client value as a filesystem path.
The last complete Markdown checkpoint is authoritative; up to the latest five-second window may be
missing after a hard crash.

## Content locations

| Data | Location |
|---|---|
| Verified model sets | `~/Library/Application Support/AI Meeting Copilot/models/<profile-hash>/` |
| Native preferences/bookmarks | Current user's Application Support/preferences stores |
| Meeting Markdown | User-selected meeting-output directory |
| Knowledge index | Current user's app data for the selected Knowledge Root |
| Content-free service metrics | `~/Library/Logs/AI Meeting Copilot/service-metrics.jsonl` |

Raw audio is never written. Transcript/suggestion text is not written to logs. Meeting text is
stored only in the selected Markdown output after autosave.

## Normalized failures

| Code | Operator action |
|---|---|
| `models_missing_or_invalid` | Reopen model installation; verify disk space and licenses. |
| `model_license_acceptance_incomplete` | Accept every distinct listed license or cancel. |
| `model_install_in_progress` | Wait for the existing bundled installer process to finish. |
| `model_install_no_space` | Free space; the prior verified set remains active. |
| `blocked_artifact_distribution` | Release engineering must provide exact immutable bytes. |
| `runtime_profile_hash_mismatch` | Do not mix manifests, profiles, or app builds. |
| `knowledge_root_unavailable` | Re-select the Knowledge Root and refresh its bookmark. |
| `knowledge_index_start_timeout` | The mandatory scan did not become ready within 60 seconds; keep capture stopped, inspect content-free metrics, and retry Start. |
| `storage_write_failed` | Check the selected meeting-output directory and available space. |
| `llm_timeout` | Keep the extractive fallback; verify network/provider availability. |

## Historical source-debug evidence (not current verification)

The figures below were captured before the 2026-07-22 single-entry architecture restoration and
are retained only as a baseline. They do not certify the current tree; the full verification gates
must be rerun after implementation changes.

The fresh local-file real-endpoint runtime smoke completed 100/100 measured turns with complete,
non-degraded suggestions within two seconds, `260.730958 ms` p50, and `841.292667 ms` p95. Initial
LLM attempt coverage was `100.0%` and initial success coverage was `98.0%`. Evidence misses,
no-evidence false positives, fabricated citations, scanner findings, stale UI updates, and recorded
protocol anomalies were all zero. The report is `passed_provisional_real_endpoint`, `fake=false`,
`launch_mode=source_debug`, `runtime_validation_status=provisional_unvalidated`, and
`release_eligible=false`. This approximately seven-minute run is runtime-smoke evidence only.

An earlier baseline recorded Python `1264 passed / 7 skipped / 2 warnings`, Ruff clean, strict mypy
over 95 source files, a valid uv lock with 127 packages, Swift `283 passed / 0 failed`, Xcode Debug
`build-for-testing`, an Xcode Release build, and `git diff --check`. Those gates were not rerun for
this documentation update.

No current-tree two-hour soak was run because immediate Debug use was prioritized. The older strict
two-hour fake-workload soak remains historical evidence only: 7200.234 sampled seconds, 242/242
samples, 5/5 warmups, 240/240 workload turns, native/service RSS slopes `0.003770` / `0.040026
MiB/min`, zero queue growth, and zero orphan connections, with service exit and cleanup attested. A
new current-tree soak is deferred stability/release-hardening work, not an immediate-use blocker.
Signed/notarized clean-machine evidence remains a separate Release gate.

## Uninstall

Removing the `.app` does not silently delete user Markdown or Application Support data. Disclose
and remove those locations separately only when the user requests it. Model sets can be removed
after the app is closed; meeting Markdown remains owned by the user.
