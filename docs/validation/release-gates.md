# Release gates

This document defines gates and includes a clearly dated diagnostic snapshot for traceability. The authoritative current execution report is `docs/reports/2026-07-17-validation-report.md`; a blank or `NOT_RUN` field is not evidence of a pass.

## Evidence classes

| Class | Permitted conclusion |
|---|---|
| Deterministic fake | Composition, recovery, fault handling, content safety, and reproducibility only |
| Source-debug real endpoint | Credentialed real-call execution, provisional latency, completion rate, and citation integrity; never release evidence |
| Bundled-release real endpoint | Release latency, completion rate, citation integrity, and final runtime identity |
| Target-machine soak | Resource stability and sustained queue/connection behavior |
| Authorized manual | Platform/device compatibility and shadow-meeting usability |

`fake=true` can never satisfy a release latency gate. A `source_debug` real-endpoint
run is also non-release evidence even though `fake=false`: it must report
`launch_mode=source_debug`, `runtime_validation_status=provisional_unvalidated`,
`release_eligible=false`, and can finish only as
`passed_provisional_real_endpoint`. Missing endpoint configuration, authorized
fixture IDs, or the referenced Keychain item must produce
`blocked_real_endpoint`; it must not select a fake substitute.

## Automated gates

| Gate | Command | Hard requirement |
|---|---|---|
| Deployment | `make check-deployment-targets` | Self-test and repository check require exactly macOS `14.2` in all three deployment declarations |
| Deterministic suite | `make validate` | Python, Swift, full-stack fake, contract fixtures, lint, type checks, Swift build, and `git diff --check` pass |
| Fault and persistence | `uv run --project python-service pytest python-service/tests/fault python-service/tests/e2e/test_checkpoint_under_load.py -q` | Approved visible fallback, bounded queues, checkpoint-first recovery, no duplicate final, no false citation, no stale update; checkpoint delta p95 ≤ 50 ms |
| Sensitive artifacts | `uv run --project python-service python scripts/validation/scan-sensitive-artifacts.py` | Finding count is zero outside authorized meeting Markdown and derived Qdrant data |
| Fake E2E | `uv run --project python-service python scripts/validation/run-e2e.py --config benchmarks/config/e2e.yaml --runs 100` | Deterministic jobs and evidence-detail contract pass; report remains `fake=true` and release-latency-ineligible |
| Source-debug real endpoint diagnostic | `uv run --project python-service python scripts/validation/run-real-endpoint.py --config benchmarks/config/real-endpoint.yaml --expected-driver-sha256 "$EXPECTED_NATIVE_DRIVER_SHA256" --turns 100` | `fake=false`, `passed_provisional_real_endpoint`, `release_eligible=false`, ≥95% of the same requests are complete, non-degraded, and ≤2,000 ms; first complete local suggestion p50 ≤1,000 ms and p95 ≤2,000 ms; zero fabricated citations and scanner findings; proves real calls only |
| Bundled-release real endpoint | Same runner with a separate `runtime_mode: bundled_release` config and no `service_root` | `fake=false`, `launch_mode=bundled_release`, `runtime_validation_status=final_validated`, `release_eligible=true`, `passed_release_real_endpoint`, and all quality/latency gates pass |
| Soak | `uv run --project python-service python scripts/validation/run-soak.py --duration 2h --expected-driver-sha256 "$EXPECTED_NATIVE_DRIVER_SHA256"` | `passed_soak`; sampled and parent wall clocks each cover 7,200 seconds; the 2-hour plan has 242 samples, 5/5 warmups, 240/240 successful workload turns, and one retained request; native and service RSS slopes are each ≤1 MiB/min; queue growth is ≤0, maximum orphan connections is 0, and all identity/exit/cleanup attestations pass |

`EXPECTED_NATIVE_DRIVER_SHA256` must be the independently reviewed lowercase
SHA-256 of the exact native driver artifact. The runner verifies that pin before
and after execution and also attests the service source tree plus the checked-in
Debug runtime profile and schema.

Each resource sample has exactly five content-free fields:
`monotonic_nanos`, `native_rss_mib`, `service_rss_mib`, `queue_depth`, and
`orphan_connections`. `native_rss_mib` is the native driver's
`MACH_TASK_BASIC_INFO.resident_size`; `service_rss_mib` is the live service
process's own resident size returned with the service PID. Both values must be
finite and non-negative. The gate computes separate
`native_rss_slope_mib_min` and `service_rss_slope_mib_min` values by
least-squares regression over every sample, including the teardown sample; each
must be ≤1 MiB/min for a release-duration run.

For `--duration 2h`, the sampling plan is exactly 7,200 seconds at an absolute
30-second cadence with a 3-second tolerance. Deadlines are anchored to the first
sample rather than chained from the completion time of the prior turn. The
runner requires `ceil(duration / interval) + 2` samples: one initial sample, 240
scheduled samples, and one post-session teardown sample, for 242 total. Every
scheduled sample must be within ±3 seconds of its absolute target; the teardown
sample must be at or after the duration and no more than 33 seconds after the
last scheduled sample. Independently, Python measures wall-clock elapsed time
from driver launch through driver exit. Both sampled elapsed time and wall-clock
elapsed time, with only the fixed 50-ms wall-clock tolerance, must cover the
requested duration and the 7,200-second release floor.

Before sampling, the same persistent service must complete exactly five warmup
turns successfully. The measured workload then executes one successful fake
turn per scheduled sample. For the 2-hour plan,
`warmup_turn_count=successful_warmup_turn_count=5`,
`executed_turn_count=successful_turn_count=240`,
`retained_request_count=turn_count=1`, and
`observed_sample_count=executed_turn_count+2`. Only the final request record is
retained, but every executed turn must pass the native soak attestation.

The source identity is explicit and remains non-release evidence: the Debug
driver uses `ServiceLaunchSpec.sourceFixture` to run
`python-service/tests/e2e/native_driver_fixture.py` through `uv run --locked`
under the configured repository `service_root`. The accepted integration report
must be `fake=true`, `launch_mode=deterministic_fixture`,
`runtime_validation_status=provisional_unvalidated`, and
`release_eligible=false`. This source-fixture identity is not a bundled-release
identity or a service-source-tree hash.

Python invokes the native driver exactly once in a new session. A release soak
requires the independently reviewed driver SHA-256; it is checked before launch
and again after exit, and the gate records `driver_invocation_count=1`, the hash,
and that the pin was enforced. The driver's PID must equal the `Popen` PID. Its
fresh process group must have `PGID == driver PID` and must differ from the
runner's process group. Swift additionally binds one positive, distinct service
PID, a positive service generation, `service_start_count=1`, and stable service
identity through warmups and every sample.

`queue_depth` is the sum of current service and native depths. The service side
includes the active gateway audio/outbound queues, ASR work, each distinct
embedding queue once by object identity, and active meeting-memory embedding
work; the native side includes audio-send, coalesced-event, heartbeat, reset,
and resume work. Missing, negative, capacity, or historical-peak values are not
accepted. `queue_growth` is exactly the teardown depth minus the initial depth
and must be ≤0. `orphan_connections` is the number of live gateway connection
contexts other than the connection taking the snapshot; its maximum over all
samples must be 0.

After the measured session checkpoint completes and the primary connection
closes, a separate diagnostic connection takes the teardown sample. Any uncleared
primary connection therefore appears as an orphan. The probe then requires a
`resource_close_barrier` with `lifecycle_drained=true` before it closes. Swift's
supervisor terminates the service and launcher, escalates from TERM to KILL on
timeout, and may report `service_exit_attested=true` only after both exit. Python
then independently confirms that the service PID is gone. Normal driver exit
must leave the entire bound process group drained. Interruption or a live
descendant triggers group TERM, then KILL after the bounded timeout; a nonzero
driver exit also fails after cleanup checks, and no run passes when cleanup
cannot be attested.

Use
`swift test --package-path native/Packages/MeetingCopilotKit --filter PersistentSoakRunnerTests/testRealPersistentSoakKeepsDriverDiagnosticsBounded`
as the short wiring smoke. It is not memory-stability evidence; only the complete
two-hour command can satisfy the soak gate.

The authoritative release-gate latency origin is Swift native capture:
`lastValidRemoteSampleNanos → firstCompleteSpeakableSentenceNanos`. Python clocks are diagnostic
only and are never subtracted from Swift capture timestamps. The interactive Debug App also renders
a bounded, uncited cloud-streaming prefix and records its first-visible latency in the Swift clock
domain; that early-prefix measurement does not satisfy the stricter complete-answer release gate.
A complete cloud answer or adaptive refinement may synthesize or paraphrase, but citation metadata
and text must agree and unknown citation IDs are removed. An answer with no admitted source remains
explicitly no-evidence rather than borrowing retrieval citations. Real-endpoint distribution is 100
turns with at least 30 Chinese, 30 English, 30 mixed, and exactly 10 no-evidence turns after five
warmups.

The five configured hard gates may be stricter but cannot weaken the fixed
baseline: completion ≥95%, p50 ≤1,000 ms, p95 ≤2,000 ms, fabricated citations
= 0, and scanner findings = 0. The additional joint metric requires ≥95% of
all measured requests to be complete, non-degraded, and within 2,000 ms, so a
failed request carrying a zero-duration timestamp cannot help the run pass.
Manifest-grounding mismatches are directional. A `no_evidence_turn=1` request
that returns external evidence increments `no_evidence_false_positive_count`;
this count must remain zero and otherwise adds
`no_evidence_false_positive_detected`. A `no_evidence_turn=0` request that
returns no external evidence increments `evidence_miss_count`. That request is
already failed/degraded and reduces both success metrics, but the miss count is
not a separate run-wide absolute-zero gate.

Every real request must report one stable runtime identity. The required source-debug identity is:

| Stage | Provider | Model |
|---|---|---|
| ASR | `whisper-cpp` | `whisper-large-v3-turbo-q5_0` |
| Embedding | `e5-onnx` | `intfloat/multilingual-e5-small` |
| Vector store | `qdrant-client-local` | Not separately modeled |
| LLM | `deepseek` | `deepseek-v4-flash` |

The ASR runtime variant is Metal and transcribes at endpoint/flush. Missing provider/model stages,
identity drift between requests, or disagreement between the per-request LLM provider and the
top-level provider fails schema validation.

The LLM provider/model must match the real-endpoint YAML exactly. Source-debug
ASR, embedding, and vector-store identities are loaded from the checked and
schema-validated `config/debug-runtime-profile.json`; every request must equal
that expected identity exactly.

Score-aware hybrid RRF controls candidate order only. Evidence admission uses one candidate's
paired raw scores: dense cosine `>=0.85`, or dense `>=0.80` together with sparse `>=0.90`.
Sparse-only candidates cannot become evidence. Attempt 27 observed a no-evidence variation at
dense `0.797502` / sparse `0.960906`; the paired `0.80` boundary rejected it while the standard
Chinese, English, and mixed evidence samples still passed. This is provisional private-fixture
evidence, not a production-wide threshold validation.

Runtime mode is explicit end to end. YAML uses `source_debug` or
`bundled_release`; the native CLI uses `--runtime-mode source-debug` or
`--runtime-mode bundled-release`. Source mode requires `service_root` and is
accepted only by a Debug driver. Bundled mode forbids `service_root` and may not
fall back to source. The repository currently has no signed-app/packaged-service
driver harness, so `bundled_release` is fixed fail-closed as
`bundled_release_harness_unavailable` until that harness exists.

## Current evidence snapshot

Authorized source-debug Attempt 27 produced the following content-free gate result:

| Field | Result |
|---|---:|
| Measured turns | 100 |
| Non-degraded complete within 2 seconds | 97.0% |
| First complete suggestion p50 / p95 | 285.521209 / 853.623209 ms |
| Initial LLM attempt / success | 100.0% / 100.0% |
| Evidence miss / no-evidence false positive | 3 / 0 |
| Protocol anomalies | 0 |
| Fabricated citations / scanner findings | 0 / 0 |
| Status | `passed_provisional_real_endpoint` |
| Runtime validation / release eligibility | `provisional_unvalidated` / `false` |

This is source-debug diagnostic evidence, not release evidence. The current Swift package suite
passes 325 tests with zero failures, the Xcode App unit suite passes 57 tests, and the locally signed
UI automation suite passes 10/10 tests. Xcode `build-for-testing` and Debug build pass. Local
`Sign to Run Locally` is only sufficient for this machine's automation session; this snapshot does
not claim Release signing/notarization, a clean-machine run, or an authorized platform matrix.

The corrected strict two-hour deterministic soak passed on an earlier code snapshot:
`7200.233576` sampled seconds, `7201.218548` wall-clock seconds, 242/242 samples, 5/5 warmups,
240/240 workload turns, native/service RSS slopes `0.003770` / `0.040026 MiB/min`, zero queue growth,
zero orphan connections, and attested service exit/cleanup. Because that workload is `fake=true`,
it is release-soak eligible for that earlier snapshot but never release-latency eligible.

The immediately preceding question-assembly build completed a time-boxed 15-minute persistent smoke:
`900.171969` sampled seconds, `900.621375` wall-clock seconds, 32/32 samples, 5/5 warmups,
30/30 workload turns, native/service RSS slopes `0.014951` / `0.061340 MiB/min`, zero queue growth,
zero orphan connections, and attested service exit/cleanup. It is `passed_smoke` with
`release_soak_eligible=false`. The later `max_span` change from 12 to 30 seconds passed 1,513 Python
tests, including the public-human 26-second question, plus a packaged-App launch/quit smoke. The
earlier 15-minute result is not relabeled as current-version soak evidence, and neither result
replaces the current-version two-hour gate.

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
