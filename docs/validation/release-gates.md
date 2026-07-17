# Release gates

This document defines gates; it is not an execution report. A blank or `NOT_RUN` field is not evidence of a pass.

## Evidence classes

| Class | Permitted conclusion |
|---|---|
| Deterministic fake | Composition, recovery, fault handling, content safety, and reproducibility only |
| Real endpoint | Release latency, completion rate, and citation integrity |
| Target-machine soak | Resource stability and sustained queue/connection behavior |
| Authorized manual | Platform/device compatibility and shadow-meeting usability |

`fake=true` can never satisfy a release latency gate. Missing endpoint configuration, authorized fixture IDs, or the referenced Keychain item must produce `blocked_real_endpoint`; it must not select a fake substitute.

## Automated gates

| Gate | Command | Hard requirement |
|---|---|---|
| Deployment | `make check-deployment-targets` | Self-test and repository check require exactly macOS `14.2` in all three deployment declarations |
| Deterministic suite | `make validate` | Python, Swift, full-stack fake, contract fixtures, lint, type checks, Swift build, and `git diff --check` pass |
| Fault and persistence | `uv run --project python-service pytest python-service/tests/fault python-service/tests/e2e/test_checkpoint_under_load.py -q` | Approved visible fallback, bounded queues, checkpoint-first recovery, no duplicate final, no false citation, no stale update; checkpoint delta p95 ≤ 50 ms |
| Sensitive artifacts | `uv run --project python-service python scripts/validation/scan-sensitive-artifacts.py` | Finding count is zero outside authorized meeting Markdown and derived Qdrant data |
| Fake E2E | `uv run --project python-service python scripts/validation/run-e2e.py --config benchmarks/config/e2e.yaml --runs 100` | Deterministic jobs and evidence-detail contract pass; report remains `fake=true` and release-latency-ineligible |
| Real endpoint | `uv run --project python-service python scripts/validation/run-real-endpoint.py --config benchmarks/config/real-endpoint.yaml --turns 100` | `fake=false`, ≥95% complete, p50 ≤1,000 ms, p95 ≤2,000 ms, zero fabricated citations, zero scanner findings |
| Soak | `uv run --project python-service python scripts/validation/run-soak.py --duration 2h` | No queue growth or orphan connection; RSS slope ≤1 MiB/min |

The authoritative total latency origin is Swift native capture: `lastValidRemoteSampleNanos → firstCompleteSpeakableSentenceNanos`. Python clocks are diagnostic only. Real-endpoint distribution is 100 turns with at least 30 Chinese, 30 English, 30 mixed, and exactly 10 no-evidence turns after five warmups.

The real gate uses the private, hash-bound audio and knowledge contract in
`docs/validation/real-endpoint-fixture-contract.md`. Manifest labels alone are
not accepted: both launch and native playback validate count, paths, symlinks,
hashes, WAV format, the complete Markdown set, and rights evidence. Reports
contain no fixture content or private paths.

Knowledge readiness is attested without a fixed delay: runtime rejects
`start_session` until the active index is ready, and the native driver uses a
same-WebSocket start/heartbeat barrier. Every real request must carry
`knowledge_index_readiness_attested=1`.

Missing stage-level timings in a fake run are reported as `diagnostic_performance.status=incomplete` and
cannot satisfy a release performance gate. They do not turn an otherwise correct deterministic wiring run
into a functional failure. An observed fake-path regression above a configured threshold still fails the
deterministic gate.

## SourceRef detail contract

A grounded response passes only when the native client receives and renders the actual trusted `SourceRef` detail corresponding to each typed `S` ID: `relative_path`, `title`, `heading_path`, and bounded source content. The detail travels in the independent, request-scoped `evidence_detail` event; it is not duplicated inside `suggestion` or `retrieval_status`. The native report must record content-free counts proving:

- `request_id` is identical across retrieval, evidence detail, and suggestion events;
- evidence-detail `S` IDs equal retrieval `S` IDs;
- suggestion cited `S` IDs are a subset of evidence-detail IDs;
- each request records exactly one completed citation-integrity audit;
- rendered detail records equal received trusted records;
- an `M`-only response renders zero external evidence;
- cross-class IDs are rejected before UI mutation.

Do not place source content in validation reports.

## Target-machine performance

Run on the authorized M5 Pro / 48-GB target after five warmups and three randomized measured passes.

| Metric | Gate |
|---|---:|
| Full hot path p50 / p95 | ≤1,000 / ≤2,000 ms |
| Query embedding p95 | ≤120 ms |
| Qdrant p95 | ≤80 ms |
| 45-minute and 2-hour memory recall p95 | ≤20 ms |
| Context assembly p95 | ≤10 ms |
| Query embeddings per retrieval generation | exactly 1 |
| Stale UI updates | 0 |
| Valid-turn deadline success | ≥95% |
| IPC recovery p95 | ≤3,000 ms |
| Model readiness p95 | ≤10,000 ms |
| Incremental update visibility p95 | ≤5,000 ms |

## Manual release conditions

- Platform matrix has zero high-severity open defects.
- Thirty device/rate switches have zero crash, visible error within one second, and recovery within three seconds.
- Three to five authorized shadow meetings reach ≥95% valid-turn deadline success, zero fabricated citations, and no more than one false trigger per fifteen minutes.
- Manual records contain no meeting text, participant data, audio, source content, or credential values.
