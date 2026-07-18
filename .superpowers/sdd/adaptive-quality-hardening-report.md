# Task 15 Step 5 Adaptive Quality Hardening Report

Date: 2026-07-18

## Outcome

Adaptive quality now uses explicit `QualityAdmission`, `LoadProbe`, and `AnswerSemanticComparator` dependencies. Production combines the active Gateway ingress queue depth with the ASR worker's current pending depth. Missing, invalid, or nonzero load and unknown or over-budget fast latency fail closed as `skipped_load`.

Fast latency is measured from the remote transcript `capture_end_monotonic_ns` to the first emitted fast `GenerationDelta`/fallback final. The configurable production default is 2,000 ms. Quality starts in a separate task only after the fast final and is absent from the first-sentence await chain.

Speech epoch observation covers remote and microphone channels and ignores exact duplicate observations. New speech cancels the quality token and task. Epoch/current-request checks run before admission, before provider entry, for every delta, and before publication, so a provider that does not cooperate with its token cannot publish a later quality result.

Quality reuses the exact fast `GenerationRequest`; it does not repeat query embedding, meeting recall, or knowledge retrieval. Source IDs are compared as sets. With an unchanged set, UI updates only when normalized-answer cosine is strictly below the configured threshold. Production uses the selected local embedding provider in the background quality task, versioned as `normalized_answer_cosine_v1:<provider_id>`; `SequenceMatcher` remains only in partial/final prefetch repair and is not presented as semantic comparison.

Adaptive persistence remains on the existing `MeetingStore.append_suggestion` path without changing storage code. Persistence is deferred until the quality outcome so exactly one selected final—the fast fallback or applied quality result—is written.

Each queued quality pass emits one content-free `MetricRecord` with `stage="quality_pass"` and exactly one approved status: `applied`, `skipped_new_speech`, `skipped_load`, or `no_material_change`. No answer/transcript text, source IDs, similarity, URL, or secret is included.

## TDD Evidence

RED was observed before production changes:

- Coordinator suite: 23 failures from missing admission/load/comparator/metrics injection.
- ASR worker: missing current queue depth.
- Speech pipeline: missing real provider-depth exposure.
- Gateway: missing active ingress pending depth and Runtime probe attachment.
- Runtime load probe and embedding semantic comparator: missing imports.

GREEN coverage includes both channels before admission and mid-quality cancellation, noncooperative provider cancellation, nonzero and unknown ingress/ASR load, unhealthy and unknown fast latency, first-sentence independence, source-set order, semantic threshold equality/strict-low behavior, exact typed-request reuse, single persistence, and four-state content-free metrics.

## Verification

- Focused coordinator: `25 passed`.
- Focused runtime/gateway/ASR/speech and race/e2e suites: passed.
- Full Python: `705 passed, 7 skipped, 0 failed`; two pre-existing third-party warnings.
- `uv run ruff check src tests`: passed.
- `uv run mypy src`: passed for 94 source files.
- Ruff format check for all 13 task files: passed.
- `git diff --check`: passed.

## Production Signal Decision

No blocker remains. Gateway reports the current active connection queue via `qsize()`. `AsrWorker.current_queue_depth` is lock-protected and distinct from historical `max_queue_depth`; Sherpa and Whisper providers expose it through `SpeechPipeline`. Runtime combines both real signals. No capacity, historical maximum, ACK inference, or default zero is used; unavailable signals remain `None` and fail closed.
