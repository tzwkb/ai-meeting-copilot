# Session-start readiness validation

Status: local Debug runtime and App packaging passed; final unlocked UI smoke is pending.

## Delivered local Debug artifacts

- App: `/Users/spellbook/Desktop/AI-Meeting-Copilot/MeetingCopilot-Debug.app`
- Runtime: `/Users/spellbook/Library/Application Support/AI Meeting Copilot/DebugRuntime`
- Recoverable backup root: `/Users/spellbook/.Trash/AI-Meeting-Copilot-hardened-runtime.Zc0F1H`
- Prior runtime backup: `DebugRuntime-bvj9s7v6.backup` under that root
- Prior App backup: `MeetingCopilot-Debug-4331a21843a848c1ac89a7afcb0985dc.app` under that root
- Runtime size after manifest-only staging: 1.3 GB
- Top-level delivery contains exactly one `.app`.

The staged runtime contains only the selected service source, virtual environment, configuration,
artifact manifests, and manifest-declared payloads. It contains no distribution ZIP, exact Desktop
repository path bytes, or non-system extended attributes. Its Python import resolves to the staged
`copilot_service` under Application Support.

The App is ad-hoc signed and passes strict deep signature verification. Its marker points to the
Application Support runtime. `NSAudioCaptureUsageDescription` and
`NSMicrophoneUsageDescription` are present. The packaged-App sensitive-artifact scan reports zero
findings.

## Fresh regression

- Python: 1264 passed, 7 skipped, 2 warnings
- Swift package: 283 passed, 0 failed
- Runtime/package focused tests: 102 passed
- Ruff: clean
- strict mypy: 95 source files plus both packaging scripts passed
- uv lock: 127 packages resolved, lock unchanged
- `git diff --check`: passed

The two Python warnings are the existing `websockets` deprecation warning and the Qdrant Local
payload-index warning.

## Runtime smoke

The staged service received its credential only through the fixed private credential file and stdin
envelope. The credential did not enter argv, environment variables, logs, or this report. The
service emitted `ready` with `provisional_unvalidated` in 4297.0 ms and then exited cleanly with no
residual App or service process.

This is cold-start evidence, not the in-meeting suggestion SLA. The existing current-tree
100-turn real-endpoint result remains 100% complete non-degraded suggestions within 2000 ms, with
260.731 ms p50 and 841.293 ms p95 first-complete-suggestion latency.

## Knowledge-index preflight

- Registered root UUID: `fbfc997c-f38e-452e-8234-40d82b98c203`
- Active index version: `knowledge-v1-e93c534b7b685c3091b73b4885bfabe504fd34be5cb2f5ae79162232807857b1`
- Active documents/chunks: `12|119`
- Ordered active revision/chunk digest: `6f8890b15ee906795215f64734596cd872108f05eebc174bfbc20a8309925829`

The registered root and index directory are unique, and the index directory is a real private
directory rather than a symlink. These values were recorded read-only before the final UI restart.

## First-run and retry record

- The first source-checkout App launch was blocked by Desktop-related macOS privacy access.
- Moving executable runtime content to Application Support removed that dependency.
- The first packaged App lacked the system-audio usage-description key and macOS rejected capture.
- The corrected App reached the normal system-audio permission prompt.
- The final App was repackaged after runtime/package atomicity and path-integrity hardening.

## Pending UI evidence

The Mac was locked at final validation time. Computer-driven UI inspection cannot run while locked.
After manual unlock, the remaining smoke is:

1. Open the delivered App and accept any pending microphone/system-audio prompts.
2. Start a meeting and confirm `Pause`, `Draft now`, and `End` replace the inactive control.
3. Speak a non-sensitive knowledge-base question and confirm the first visible suggestion is within
   two seconds and cites the expected Markdown source when evidence passes the retrieval gate.
4. End the meeting, verify the Markdown note, relaunch, and confirm settings persist.

This report covers the current Mac local Debug workflow only. It is not notarized Release or
clean-machine distribution evidence.
