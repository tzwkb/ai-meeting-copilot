# Platform and device acceptance matrix

Status: `NOT_RUN`. Complete only during authorized calls. Record aggregate numbers and normalized codes; never record meeting text, participant identity, audio, transcript, suggestion, source content, or credentials.

Common fields for every row: date UTC, tester ID, hardware model, OS version/build, app/version, device/firmware, capture scope, result (`PASS`/`FAIL`/`BLOCKED`), normalized failure code, latency p50/p95 ms, visible-error maximum ms, recovery maximum ms, crash count, notes code.

| ID | Meeting app | Device / case | Status | Failure code | Latency p50/p95 | Error / recovery | Crash |
|---|---|---|---|---|---|---|---|
| PM-001 | 企业微信 | AirPods; remote app audio only | NOT_RUN |  |  |  |  |
| PM-002 | 腾讯会议 | USB headset; remote app audio only | NOT_RUN |  |  |  |  |
| PM-003 | 微信语音 | Built-in speaker/mic | NOT_RUN |  |  |  |  |
| PM-004 | Zoom | Multi-output device | NOT_RUN |  |  |  |  |
| PM-005 | 钉钉 | Bluetooth mode change | NOT_RUN |  |  |  |  |
| PM-006 | Authorized browser meeting | Browser process scope | NOT_RUN |  |  |  |  |
| PM-007 | 企业微信 | Notification contamination | NOT_RUN |  |  |  |  |
| PM-008 | 腾讯会议 | Shared-video contamination | NOT_RUN |  |  |  |  |
| PM-009 | 微信语音 | Multiple speakers | NOT_RUN |  |  |  |  |
| PM-010 | Zoom | Accent and low volume | NOT_RUN |  |  |  |  |
| PM-011 | 钉钉 | Overlapping speech | NOT_RUN |  |  |  |  |
| PM-012 | Authorized browser meeting | Mixed Chinese/English | NOT_RUN |  |  |  |  |
| PM-013 | 企业微信 | Full screen | NOT_RUN |  |  |  |  |
| PM-014 | 腾讯会议 | Multiple displays | NOT_RUN |  |  |  |  |
| PM-015 | 微信语音 | Spaces transition | NOT_RUN |  |  |  |  |
| PM-016 | Zoom | Shortcut conflict | NOT_RUN |  |  |  |  |
| PM-017 | 钉钉 | Sleep/wake with pre-sleep unacknowledged frame | NOT_RUN |  |  |  |  |
| PM-018 | Authorized browser meeting | Permission reauthorization | NOT_RUN |  |  |  |  |

## Device/rate switch run

Record 30 content-free rows below. A switch passes only with no crash, a visible normalized error within 1,000 ms when interruption occurs, correlated reset before discontinuity release, and recovery within 3,000 ms.

| Switch ID | From → to | Sample-rate transition | Error visible ms | Recovery ms | Reset correlation ID | Crash | Result |
|---|---|---|---:|---:|---|---:|---|
| SW-01 |  |  |  |  |  |  | NOT_RUN |
| SW-02 |  |  |  |  |  |  | NOT_RUN |
| SW-03 |  |  |  |  |  |  | NOT_RUN |
| SW-04 |  |  |  |  |  |  | NOT_RUN |
| SW-05 |  |  |  |  |  |  | NOT_RUN |
| SW-06 |  |  |  |  |  |  | NOT_RUN |
| SW-07 |  |  |  |  |  |  | NOT_RUN |
| SW-08 |  |  |  |  |  |  | NOT_RUN |
| SW-09 |  |  |  |  |  |  | NOT_RUN |
| SW-10 |  |  |  |  |  |  | NOT_RUN |
| SW-11 |  |  |  |  |  |  | NOT_RUN |
| SW-12 |  |  |  |  |  |  | NOT_RUN |
| SW-13 |  |  |  |  |  |  | NOT_RUN |
| SW-14 |  |  |  |  |  |  | NOT_RUN |
| SW-15 |  |  |  |  |  |  | NOT_RUN |
| SW-16 |  |  |  |  |  |  | NOT_RUN |
| SW-17 |  |  |  |  |  |  | NOT_RUN |
| SW-18 |  |  |  |  |  |  | NOT_RUN |
| SW-19 |  |  |  |  |  |  | NOT_RUN |
| SW-20 |  |  |  |  |  |  | NOT_RUN |
| SW-21 |  |  |  |  |  |  | NOT_RUN |
| SW-22 |  |  |  |  |  |  | NOT_RUN |
| SW-23 |  |  |  |  |  |  | NOT_RUN |
| SW-24 |  |  |  |  |  |  | NOT_RUN |
| SW-25 |  |  |  |  |  |  | NOT_RUN |
| SW-26 |  |  |  |  |  |  | NOT_RUN |
| SW-27 |  |  |  |  |  |  | NOT_RUN |
| SW-28 |  |  |  |  |  |  | NOT_RUN |
| SW-29 |  |  |  |  |  |  | NOT_RUN |
| SW-30 |  |  |  |  |  |  | NOT_RUN |

## Sign-off

- High-severity open defects: `NOT_EVALUATED`
- Capture-scope isolation verified: `NOT_EVALUATED`
- SourceRef detail rendered from trusted IPC records, not S IDs alone: `NOT_EVALUATED`
- Approver IDs/date UTC:
