# Core Audio Tap Probe Report

## Run identity

- Date/time:
- Tester:
- Git revision:
- macOS version/build:
- Hardware class (for example Apple silicon generation; no serial number):
- Output-device class:
- Probe build configuration:

## Privacy boundary

- Audio files written: expected `0`; observed:
- Filenames or window titles recorded: expected `0`; observed:
- Report contains only counts, rates, statuses, OS version, and hardware class: PASS / FAIL / NOT RUN

## Selected-process capture

- Permission status before start:
- Selected PID count:
- Resolved AudioObjectID count:
- Resolution failures:
- Observation duration (seconds):
- Frames/second range:
- RMS range:
- Sample-rate range (Hz):
- Device ID changes:
- Discontinuity count:
- Ring drops:
- Last Core Audio status/error:
- Non-zero RMS from an authorized meeting app: PASS / FAIL / NOT RUN

## All-system capture

- Permission status before start:
- Exclusion PID count (including probe):
- Resolved exclusion AudioObjectID count:
- Observation duration (seconds):
- Frames/second range:
- RMS range:
- Sample-rate range (Hz):
- Device ID changes:
- Discontinuity count:
- Ring drops:
- Last Core Audio status/error:
- Browser playback produced non-zero RMS: PASS / FAIL / NOT RUN
- Probe process remained excluded: PASS / FAIL / NOT RUN

## Permission revocation

- Permission revoked while probe was active: YES / NO / NOT RUN
- Visible error latency (seconds):
- Crash count: expected `0`; observed:
- Visible error and no crash: PASS / FAIL / NOT RUN

## Device and sample-rate changes

- Requested change cycles: `30`
- Completed change cycles:
- Crash count: expected `0`; observed:
- Error-visible latency maximum (seconds; target `<= 1`):
- Resume latency maximum (seconds; target `<= 3`):
- Device/sample-rate change check: PASS / FAIL / NOT RUN

## Realtime allocation check

- Instruments template/version:
- Observation duration (minutes; target `10`):
- Allocations attributed to `amc_ring_io_proc` / `amc_ring_push_abl`: expected `0`; observed:
- IOProc allocation check: PASS / FAIL / NOT RUN

## Final result

- Selected-process mode: PASS / FAIL / NOT RUN
- All-system mode: PASS / FAIL / NOT RUN
- Permission revocation: PASS / FAIL / NOT RUN
- Device-change stress: PASS / FAIL / NOT RUN
- Realtime allocations: PASS / FAIL / NOT RUN
- Overall probe: PASS / FAIL / NOT RUN
- Notes (status and counts only; no audio-derived content):
