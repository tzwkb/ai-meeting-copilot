# Authorized shadow-meeting scorecard

Status: `NOT_RUN`. Use the copilot only as non-critical assistance. Do not record meeting text, participant identity, audio, transcripts, suggestions, source content, file paths, or credentials.

## Authorization

- Authorization/consent record ID:
- Meeting pseudonymous ID:
- Date UTC:
- Observer ID:
- Duration minutes:
- Copilot version / OS build:

## Turn records

Allowed utility labels: `directly_speakable`, `minor_edit`, `unusable`.

Allowed latency buckets: `le_1s`, `gt_1s_le_2s`, `gt_2s`, `no_complete_suggestion`.

Allowed evidence states: `grounded_external`, `meeting_memory_only`, `no_knowledge_evidence`, `invalid`.

| Turn ID | Language (`zh`/`en`/`mixed`) | Utility label | Latency bucket | Evidence state | Error code | False trigger | Fabricated citation | SourceRef detail complete |
|---|---|---|---|---|---|---:|---:|---:|
| T-001 |  |  |  |  |  | 0 | 0 |  |

## Aggregate scorecard

- Valid turn count:
- Complete within two seconds count / percent:
- `directly_speakable` count:
- `minor_edit` count:
- `unusable` count:
- Grounded external count:
- Meeting-memory-only count:
- No-evidence count:
- Fabricated citation count:
- False-trigger count / meeting minutes:
- Normalized error-code counts:
- SourceRef detail completeness percent:

Release thresholds: valid-turn deadline success ≥95%, fabricated citations = 0, false triggers ≤1 per 15 minutes, and SourceRef detail completeness =100% for grounded external turns.

## Defect handoff

Record only defect ID, normalized failure code, severity, and whether an authorized/reconstructed regression fixture exists. Do not describe the original meeting content.
