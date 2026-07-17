# AI Meeting Copilot runbook

Release status: packaging implementation exists, but no signed/notarized clean-machine release is
currently claimed.

## Source development (Debug only)

Source launch is an explicit opt-in. Set
`AI_MEETING_COPILOT_REPOSITORY_ROOT=/absolute/path/to/repository` in the app's Debug launch
environment; the app does not infer a source checkout from build paths. The service must be launched
with the checked-in Debug/source profile and must report `provisional_unvalidated`. Settings shows an
orange development-runtime banner while this profile is active.

The checked-in Debug profile selects the verified Sherpa INT8 artifact, the locked multilingual E5
artifact, and local Qdrant. Sherpa rejects foreign imported modules, extra files, and symlinks.
Strict Whisper Metal and Core ML are separate candidate runtimes with fallback disabled; neither is
selected by this Debug profile, and Core ML is not eligible until its encoder and macOS 14.2
attestation are present.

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

Real DeepSeek acceptance must use a replacement for the previously exposed credential. Rotate that
credential first, then enter the replacement yourself through the native SecureField/Keychain flow;
do not put it in source files, shell history, fixtures, or chat transcripts.

## Meetings

- Start capture manually after confirming the meeting is authorized.
- Use pause/resume when the meeting context should stop or continue.
- Use the language shortcut to cycle Auto, Chinese, and English output.
- Use force-generate for a draft from the current stable partial.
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

## Uninstall

Removing the `.app` does not silently delete user Markdown or Application Support data. Disclose
and remove those locations separately only when the user requests it. Model sets can be removed
after the app is closed; meeting Markdown remains owned by the user.
