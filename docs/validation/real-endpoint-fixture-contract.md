# Real-endpoint fixture contract

The real-endpoint gate consumes only an authorized, ignored fixture at
`benchmarks/fixtures/private/real-endpoint/manifest.json`. The committed JSON
Schema is `benchmarks/schemas/real-endpoint-fixture.schema.json`. Audio,
knowledge documents, consent records, and retained rights evidence remain
private and must never be committed.

## Directory layout

```text
real-endpoint/
  manifest.json
  audio/
  knowledge/
  consent/
    <consent_record_id>.json
  rights-evidence/
```

The manifest contains one authorized warmup turn and exactly 100 measured
turns. `warmup_count: 5` means that the driver replays that same hash-bound
warmup turn once in each of five warmup executions; it does not require five
different warmup assets. Those executions are discarded before the measured
batch, and the report attests `warmup_repetitions: 5` without including their
request records or timings in gate metrics. Every measured turn has a unique
opaque ID, `zh`, `en`, or `mixed`
language metadata, a `no_evidence` gold flag, an authorized remote WAV, an
optional microphone-context WAV, a rights basis, and a consent-record ID plus
SHA-256. It contains no transcript, question, answer, participant identity, or
credential.

Every WAV must be uncompressed RIFF/WAVE PCM, little-endian signed 16-bit,
16 kHz, mono, non-empty, no longer than 30 seconds, and an exact number of
20 ms / 320-sample frames.
Each remote fixture includes sufficient trailing silence for the selected ASR
to emit a final without appending unmanifested speech or synthetic content.
Hashes cover the complete WAV bytes. The native driver streams the decoded PCM
at 20 ms cadence and derives language/no-evidence report counts only from the
verified measured turn that produced the request.

`knowledge.root_path` identifies the private Markdown fact root.
`knowledge.documents` is the complete set of regular `.md` files beneath that
root. Every document is hash-bound. Unlisted Markdown, duplicate canonical
paths, traversal, symlinks, non-regular files, or hash mismatches block the
gate.

For each turn, `consent/<consent_record_id>.json` must match
`benchmarks/schemas/consent-record.schema.json`, its manifest SHA-256, rights
basis, non-revoked/unexpired state, and retained evidence hash. IDs must be
opaque; names and contact details do not belong in the fixture.

## Correlation and timing

The driver waits for a remote final whose protocol sequence interval overlaps
that turn's verified remote-frame interval, then sends `force_generate` with a
request ID derived from the opaque turn ID. Only events carrying that request
ID can complete the measured record. Automatic suggestions started before the
forced request are ignored.

Total latency is measured on the native monotonic clock from the end of the
last streamed remote 20 ms frame to the first complete speakable sentence.
Reports contain IDs, timing, component identity, status, and content-free
counts plus the complete manifest SHA-256 only. The launcher requires that
hash to match the validated private manifest. Reports never contain fixture
paths, per-asset hashes, rights IDs, PCM, transcripts, source text, or
suggestions.

The post-run scanner treats only
`~/Library/Application Support/AI Meeting Copilot/indexes` as the authorized
derived Qdrant root. That exemption permits seeded source-content canaries in
the index; secrets and raw PCM remain findings everywhere, including that
directory.

The existing protocol does not carry a fixture turn ID into ASR transcript
events. Correlation therefore uses strict sequential playback plus the
transcript's native `start_sequence`/`end_sequence` interval. If no remote final
overlaps the turn's remote frames, the turn is recorded as failed and no
successful correlation is fabricated.

## Fail-closed rules

Both the Python launcher and native driver validate the manifest and assets.
The gate blocks or fails when the manifest is missing, the measured count or
configured distribution differs, a file is unsafe, consent cannot be
validated, audio/knowledge bytes differ, the remote final is absent, or the
real runtime/model/Keychain prerequisites are unavailable. A deterministic
fixture cannot replace this evidence.

The IPC has no separate initial-index-ready event, so the driver does not
substitute a fixed sleep. Runtime session start is guarded by the knowledge
runtime's authoritative `ready` state. The driver sends `start_session`
followed immediately by a unique heartbeat on the same ordered WebSocket. A
matching heartbeat ACK with no intervening start error attests that the guarded
start succeeded. `knowledge_index_not_ready` causes a bounded signal-driven
retry; another error or a ten-second deadline fails the run. Each request binds
that result as `knowledge_index_readiness_attested=1`.

Every measured turn also audits the manifest's `no_evidence` gold flag against
the actual trusted external SourceRefs: a positive-evidence turn with no
SourceRef, or a no-evidence turn with one, is failed. Startup readiness and
per-turn grounding therefore have independent content-free evidence.

## Runtime evidence classes

The committed `benchmarks/config/real-endpoint.yaml` selects `source_debug` for
an authorized diagnostic run. It requires the repository `service_root`, the
checked-in debug profile, and an isolated removable model root. It does not
inspect or require the final runtime profile, packaged runtime, or installed
release model set. Its supervisor-ready identity must be
`provisional_unvalidated`; a clean run reports
`passed_provisional_real_endpoint` and `release_eligible=false`. This proves a
real provider call through the native/service pipeline, not release readiness.

`bundled_release` forbids `service_root`, accepts only a final-validated endpoint,
and is the sole mode that may report `passed_release_real_endpoint` with
`release_eligible=true`. It cannot use a source fallback. Until a signed-app or
attested packaged-service integration harness is available, this mode blocks
with the fixed content-free code `bundled_release_harness_unavailable`.

Native startup failures use a separate fixed-shape failure result containing
only `schema_version`, `status`, and an allowlisted `error_code`. The Python gate
never copies stderr, paths, fixture content, request content, or credentials.
