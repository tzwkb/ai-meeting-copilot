# AI Meeting Copilot IPC Protocol v1

Protocol version 1 is the only supported wire version. WebSocket clients use Origin
`copilot://native`, subprotocol `ai-meeting-copilot.v1`, and `Authorization: Bearer
<ephemeral-session-token>`. Authentication tokens and provider credentials are never written to
fixtures, logs, checkpoints, or control messages.

The 2026-07-24 bundled app/service revision adds an atomic question-assembly extension to
`retrieval_status`, `suggestion_delta`, and `suggestion_final`. The extension is deliberately
optional at the schema level so existing canonical fixtures remain valid, but older strict
decoders reject events carrying the new declared fields. Therefore the native app and embedded
Python service MUST be built and deployed together; mixed old/new binaries are unsupported.

## Binary audio frame

Each binary WebSocket message is one 32-byte big-endian header followed by exactly 640 payload
bytes. The payload is 20 ms of 16 kHz, mono PCM S16LE: 320 signed 16-bit samples. The payload is
little-endian even though the header is big-endian.

| Offset | Size | Field | Value |
|---:|---:|---|---|
| 0 | 4 | magic | ASCII `AMCP` |
| 4 | 1 | protocol version | `1` |
| 5 | 1 | channel | remote=`1`, me=`2` |
| 6 | 2 | flags | unsigned bit set |
| 8 | 8 | sequence | unsigned global sequence |
| 16 | 8 | capture monotonic ns | unsigned Swift capture-clock value |
| 24 | 4 | sample count | `320` |
| 28 | 4 | payload bytes | `640` |

Allowed flags are replay=`0x0001`, no-trigger=`0x0002`, and discontinuity=`0x0004`; every other
bit is invalid. Every `me` frame must set `no_trigger`; codecs reject microphone frames without it.
Remote frames may set replay and/or `no_trigger`. The sequence is global across remote and me frames. It is not a per-channel media
clock, and transcript intervals must not be inferred from sequence deltas. Python sends a
cumulative `audio_ack` only after a frame enters the bounded ASR ingress queue. ACK sequence N
acknowledges all accepted frames through N in that same `session_id` epoch.

`capture_monotonic_ns` is produced from `mach_continuous_time` after exact
`mach_timebase_info` conversion. Transcript capture start/end values are copied from the first and
last accepted frame of that channel and require only start <= end. Python
`service_emitted_monotonic_ns` comes from `time.monotonic_ns()` and belongs to a different clock
domain. Capture and service timestamps must never be compared or subtracted.

## JSON envelope and identities

Every text message is a UTF-8 JSON object containing `protocol_version: 1` and a discriminating
`type`. Unknown message types, missing required fields, and unknown fields at any nesting level are
rejected. Integers representing sequences, revisions, generations, and monotonic nanoseconds are
non-negative.

`session_id` is the UUID of one Swift capture epoch. It survives Python reconnect and replay but is
new after Swift restarts. An utterance identity is deterministic within the epoch, in the form
`channel:start_sequence:end_sequence`. A transcript revision is globally keyed by
`(session_id, utterance_id, revision)`; deduplicating by `utterance_id` alone is invalid.

Transcript events require the `request_id` key but allow its value to be explicit JSON `null`.
Suggestion delta/final events require a present, non-empty string `request_id`; missing, null, and
empty values are invalid.

### Latest-request consumption rule

For the active capture epoch, `retrieval_status` with `status="started"` MUST establish its
non-empty `request_id` as the current request before any suggestion event for that request is
consumed. A later `started` event MUST replace the current request and logically invalidate the
previous request immediately; consumers MUST NOT wait for transport or provider cancellation.
Every retrieval status (`started`, `complete`, or `unavailable`) MUST carry a present, non-empty
string `request_id`; missing, null, and empty values are invalid.
Question-aware retrieval and suggestion events MAY additionally carry the complete tuple
`assembly_id`, `assembly_revision`, and `assembled_question`. Supplying only part of that tuple is
invalid. `assembly_id` is a non-empty string of at most 128 characters,
`assembly_revision` is a positive integer, and `assembled_question` is non-empty UTF-8 text of at
most 4096 characters. When a `started` event carries the tuple, consumers MUST establish both its
request ID and its assembly ID/revision as current.
Only `suggestion_delta` and `suggestion_final` events whose `session_id` equals the active capture
epoch and whose `request_id` exactly equals the current request may reach or update the overlay.
If assembly provenance is present, the event's assembly ID and revision MUST also equal the
current assembly established by `retrieval_status`; an older revision is discarded even if its
request ID is replayed.
Events with a stale or unknown request ID, or with a different session ID, MUST be discarded before
any UI mutation even when cancellation of the older transport operation is delayed.

Task 15's event sink and Task 18's reducer MUST independently enforce this rule. Both tasks MUST
include stale-response tests proving that a newer `started` event immediately blocks prior-request
deltas/finals and that unknown-request or wrong-epoch suggestions cannot mutate overlay state.

External knowledge and meeting recollection use separate namespaces. `knowledge_source_ids`
contains only S1-S5. `meeting_refs` contains only M1-M4 objects with `ref_id`, `session_id`,
`utterance_id`, `capture_end_monotonic_ns`, and `channel`. `evidence_status` is derived only from S
sources: non-empty S sources require `grounded`; no S sources require `no_knowledge_evidence`, even
when M references exist.

After retrieval completes, `evidence_detail` carries the same request-scoped S namespace plus the
active `index_version`. Its ordered `sources` contain only verified Qdrant payloads: document and
revision identity, canonical relative Markdown path, title/heading path, exact source span and
content hash, modification time, and retrieval score. It travels only over the authenticated
loopback channel and MUST NOT be copied into content-free logs. Consumers discard it unless its
`request_id` is current.

## Swift to Python commands

All fields below are required unless marked optional.

| `type` | Additional payload |
|---|---|
| `hello` | `client_name`, `client_version` |
| `configure_runtime` | canonical `knowledge_root`; `knowledge_root_identity`; canonical `meeting_output_root`; app-owned `model_root`; `llm`; `adaptive_quality_enabled` |
| `start_session` | `session_id`, `meeting_title`, `language` |
| `resume_checkpoint` | `meeting_id`, `ledger_generation`, optional typed `last_audio_ack`, `latest_silence`, `last_context_final`, `last_suggestion` |
| `list_recoverable_meetings` | no additional fields |
| `resume_recovered_meeting` | server-issued `meeting_id` |
| `archive_recovered_meeting` | server-issued `meeting_id` |
| `pause_session` | `session_id`, unique `operation_id` |
| `end_session` | `session_id`, unique `operation_id` |
| `set_language` | `session_id`, `language` |
| `force_generate` | `session_id`, `request_id` |
| `reset_audio_stream` | unique `reset_id`, `session_id`, optional `dropped_after_sequence`, `resume_from_sequence`, `reason` |
| `heartbeat` | `heartbeat_id`, `client_monotonic_ns` |

`knowledge_root_identity` contains `schema_version: 1`, `root_uuid`, `volume_uuid`,
`identity_kind` (`document_identifier` or `launch_fallback`), `identity_proof_sha256`, and
`canonical_path_sha256`. The two hashes are lowercase SHA-256 hex. `llm` contains `provider_id`,
`base_url`, `model_id`, `context_window_tokens`, `connect_timeout_ms`, `total_timeout_ms`, and a
non-secret `credential_reference_id`. It never contains an API key, secret, or bookmark bytes.
`model_root` must be canonical and below the current user's Application Support container.
`document_identifier` requires a non-null `volume_uuid`. `launch_fallback` keeps a null wire
`volume_uuid`; the macOS identity store binds and reuses the complete UUID/proof pair by local
volume UUID plus NFC canonical-path SHA-256. A same-volume replacement at the same path is
reconciled by the mandatory startup scan.

Recovery commands accept only server-issued IDs, never client paths. `SequenceCursor` is
`(session_id, sequence)`. `FinalRevisionCursor` is `(session_id, utterance_id, revision,
end_sequence)`. `SuggestionCursor` is `(session_id, trigger_utterance_id, trigger_revision,
end_sequence)`. No persisted cursor is a bare sequence.

Reset reasons are `replay_overflow`, `capture_overrun`, `device_change`, and
`clock_discontinuity`. Audio is blocked until the exact correlated reset acknowledgement arrives.
Lifecycle `operation_id` is 1-64 ASCII characters matching
`[A-Za-z0-9][A-Za-z0-9._:-]*`. Swift creates a fresh value for every pause-toggle or end command.

## Python to Swift events

| `type` | Additional payload |
|---|---|
| `ready` | `service_version` |
| `config_applied` | `config_revision` |
| `recoverable_meetings` | `meetings[]` of server-issued `meeting_id`, `title`, `ledger_generation` |
| `health` | `status`, `service_monotonic_ns` |
| `heartbeat_ack` | echoed `heartbeat_id`, `service_monotonic_ns` |
| `audio_ack` | cumulative `acknowledged: SequenceCursor`, optional `latest_silence: SequenceCursor` |
| `audio_reset_ack` | exact echoed `reset_id`, `session_id`, `resume_from_sequence` |
| `checkpoint` | `meeting_id`, `ledger_generation`, optional four typed cursors, optional lifecycle `operation_id` |
| `checkpoint_restored` | effective persisted `meeting_id`, generation, and optional four typed cursors |
| `transcript_partial` / `transcript_final` | common identity fields, `channel`, start/end sequences, capture start/end ns, `text`, `language`, `confidence`, optional `interrupts_current_request` (omitted means `true`) |
| `retrieval_status` | `request_id`, `status`, `knowledge_source_ids`; optional all-or-none `assembly_id`, `assembly_revision`, `assembled_question` |
| `evidence_detail` | `request_id`, `index_version`, ordered trusted `sources` (`S1`–`S5`) |
| `suggestion_delta` / `suggestion_final` | common identity fields, `text`, `evidence_status`, `knowledge_source_ids`, `meeting_refs`, `degraded`, `end_sequence`; optional all-or-none `assembly_id`, `assembly_revision`, `assembled_question` |
| `degraded` | `component`, `reason`, `recoverable` |
| `error` | `code`, `message`, `retryable` |

Transcript and suggestion common identity fields are `protocol_version`, `type`, `session_id`,
`utterance_id`, `revision`, `request_id`, and `service_emitted_monotonic_ns`.
Health `status` is exactly `operational` or `degraded`. Retrieval `status` is exactly `started`,
`complete`, or `unavailable`; unknown values are rejected in both languages.

The assembly tuple is authoritative for UI question text, revision gating, and durable suggestion
history. Raw transcript events remain separate audit records and are not rewritten or combined.
Only the latest sealed assembly revision is eligible for final suggestion persistence.

On recovery, Python emits `checkpoint_restored` before accepting replay. Replay suppression applies
only when a persisted cursor's `session_id` matches the replay frame epoch. An
`audio_reset_ack` must echo the exact reset ID, session ID, and resume sequence; a stale ACK cannot
release audio.

A checkpoint forced by a pause or end command MUST echo that command's exact `operation_id`.
Periodic/autosave checkpoints omit `operation_id` (an explicit JSON `null` is semantically
equivalent), and therefore cannot complete a lifecycle wait. `checkpoint_restored` never carries
`operation_id`; Swift waits for that distinct event during recovery and does not treat it as a
pause/end acknowledgement.
