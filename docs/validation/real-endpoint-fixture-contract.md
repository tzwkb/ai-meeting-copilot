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
Hashes cover the complete WAV bytes. After streaming a verified remote WAV, the
native driver appends exactly 20 zero-valued frames (400 ms) to trigger the
selected endpoint/flush ASR path. It appends the same 400 ms boundary after an
optional microphone-context WAV. This generated silence contains no speech and
is not part of any fixture asset or asset hash. The driver still correlates the
remote transcript only when its complete native sequence interval is contained
within the original verified remote-WAV interval; padding cannot expand the
accepted transcript range. Language/no-evidence report counts come only from
the verified measured turn that produced the request.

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
last verified, non-padding remote 20 ms frame to the first complete speakable sentence.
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
real runtime/model/credential prerequisites are unavailable. A deterministic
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
SourceRef, or a no-evidence turn with one, is failed/degraded. The gate reports
the former as `evidence_miss_count`; it consumes the ≥95% request-success budget
without adding another absolute-zero reason. The latter is reported as
`no_evidence_false_positive_count` and remains zero-tolerance. Startup
readiness and per-turn grounding therefore have independent content-free
evidence.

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

Every source-debug request must carry the same complete runtime identity:
providers `asr=whisper-cpp`, `embedding=e5-onnx`,
`vector_store=qdrant-client-local`, and `llm=deepseek`; models
`asr=whisper-large-v3-turbo-q5_0`,
`embedding=intfloat/multilingual-e5-small`, and `llm=deepseek-v4-flash`.
The Whisper runtime variant is Metal and performs transcription at endpoint or
flush. A missing stage, an identity change across the 100 measured requests,
or disagreement with the report's top-level LLM provider fails schema
validation.

The runner binds the LLM provider/model to its YAML configuration and derives
the source-debug ASR, embedding, and vector-store expectations from the
schema-validated debug runtime profile. Stable but incorrect `wrong-*`
identities are rejected just like identity drift.

Authorized source-debug diagnostics select the non-secret
`credential_source: local_file`. The credential is plaintext only at the fixed
path `~/Library/Application Support/AI-Meeting-Copilot/Credentials/deepseek.key`.
The `AI-Meeting-Copilot` container and `Credentials` parent must be directories
owned by the current effective user with mode `0700`; the target must be a
regular non-symlink file owned by that user with mode `0600` and size 1...16384
bytes. The runner checks only this metadata. The fixed native Debug driver reads
the value and reuses the one-shot stdin envelope to the Python service. A
same-UID process can still read the plaintext file, so this is diagnostic
containment rather than encrypted credential storage.

The stdin-only provisioner is run from the repository root as follows; the key
must be supplied interactively on stdin and never as an argument or environment
variable:

```bash
python-service/.venv/bin/python -I -B scripts/dev/store-diagnostic-credential.py
```

The key must never enter Git, argv, environment variables, UserDefaults,
WebSocket messages, logs, reports, or the delivery directory. `local_file` is
Debug/source-debug only. A Release build and `bundled_release` reject it before
credential read or service launch; Release remains Keychain-only and requires a
signed App plus Data Protection Keychain. The project-specific custom Keychain
has been deleted, while the user's default Keychain and search list remain
login-only. Reports and native failure artifacts remain content-free.

Native raw success and failure reports are written only inside a fresh temporary
directory. The sensitive-artifact scanner covers both repository runtime
surfaces and that raw directory. Only after schema validation and a clean scan
does the runner publish the normalized native and attested reports with their
evaluated gate. A failed or blocked run may publish only a fixed-shape,
content-free gate. The temporary directory is deleted on every return path.
Native startup failures use a fixed shape containing only `schema_version`,
`status`, and an allowlisted `error_code`; the Python gate never copies stderr,
paths, fixture content, request content, or credentials. A caller-supplied
output path must not already exist, preventing reuse of an old native report.
