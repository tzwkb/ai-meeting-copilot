# AI Meeting Copilot runbook

Release status: an arm64-only minOS 14.2 archive can be produced and passes strict local ad-hoc
code-sign verification, but the final runtime profile and bundled service are absent. Gatekeeper
rejects the ad-hoc archive and clean-machine smoke stops at `bundled service missing`; no
signed/notarized clean-machine release is claimed.

## Source development (Debug only)

Source launch is an explicit opt-in. Set
`AI_MEETING_COPILOT_REPOSITORY_ROOT=/absolute/path/to/repository` in the app's Debug launch
environment; the app does not infer a source checkout from build paths. The service must be launched
with the checked-in Debug/source profile and must report `provisional_unvalidated`. Settings shows an
orange development-runtime banner while this profile is active.

The checked-in Debug profile selects Whisper.cpp `large-v3-turbo-q5_0` on Metal, the locked
`intfloat/multilingual-e5-small` ONNX artifact, and `qdrant-client-local`. Whisper buffers 20-ms
frames in memory and performs transcription once at endpoint or explicit flush; the selected
endpoint-silence setting is 275 ms. The runtime reports the exact ASR, embedding, vector-store, and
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

## First launch

1. Install the notarized app under `/Applications` and let Gatekeeper assess it.
2. Grant microphone and approved system-audio capture permissions when macOS asks. The app does
   not request Accessibility, Automation, broad file access, or disabled library validation.
3. Select a Knowledge Root containing Markdown files. Select a separate meeting-output directory;
   generated meeting notes are excluded from knowledge indexing.
4. Review every displayed model license ID, license-text SHA-256, and canonical link. Accept each
   separately. The bundled service downloads at most two artifacts concurrently, verifies the
   immutable manifest, and activates the complete set atomically.
5. Enter the LLM API credential in the native credential flow. The native app sends it through the
   dedicated stdin envelope; it is held only in service memory and is never written to logs.

For an authorized source-debug real-endpoint diagnostic, create an isolated temporary Keychain,
make it the search/default Keychain only for credential insertion, and grant the fixed native driver
access to that one generic-password item. Before launching the runner, restore the login Keychain as
default. An exit/interrupt trap must restore the login-only search list and delete the temporary
Keychain. Verify both the search list and temporary-Keychain absence after the run. Never put the
credential in source files, command-line arguments, shell history, fixtures, reports, or logs.

## Meetings

- Start capture manually after confirming the meeting is authorized.
- Use pause/resume when the meeting context should stop or continue.
- Use the language shortcut to cycle Auto, Chinese, and English output.
- Use force-generate from the current stable or final transcript. A stable partial is available only with an ASR adapter that actually emits streaming partials; the selected Whisper.cpp profile generates at endpoint/flush.
- The first visible response is a local complete sentence derived from retrieved evidence, or an
  explicit no-evidence prompt. Cloud streaming deltas remain hidden. A cloud final or adaptive
  refinement is published only when it is a complete sentence with consistent citations and every
  cited sentence strictly matches trusted source text; otherwise the local result remains visible.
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
| `storage_write_failed` | Check the selected meeting-output directory and available space. |
| `llm_timeout` | Keep the extractive fallback; verify network/provider availability. |

## Current source-debug evidence

Authorized Attempt 27 completed 100 measured turns with `97.0%` non-degraded completion,
`285.521209 ms` p50, and `853.623209 ms` p95 to the first complete speakable suggestion. Initial
LLM attempt and success coverage were both `100.0%`; all ten no-evidence turns rejected external
evidence, and fabricated citations, scanner findings, stale UI updates, and recorded protocol
anomalies were zero. Three evidence turns missed the provisional retrieval gate. The report is
`passed_provisional_real_endpoint`, `runtime_validation_status=provisional_unvalidated`, and
`release_eligible=false`. It is diagnostic evidence only. The corrected strict two-hour soak passed:
7200.234 sampled seconds, 242/242 samples, 5/5 warmups, 240/240 workload turns, native/service RSS
slopes `0.003770` / `0.040026 MiB/min`, zero queue growth, and zero orphan connections, with service
exit and cleanup attested. This fake workload is release-soak eligible but not release-latency
eligible. Signed/notarized clean-machine evidence remains a separate gate.

## Uninstall

Removing the `.app` does not silently delete user Markdown or Application Support data. Disclose
and remove those locations separately only when the user requests it. Model sets can be removed
after the app is closed; meeting Markdown remains owned by the user.
