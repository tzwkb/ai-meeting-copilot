# Real-endpoint gate identity follow-up report

Date: 2026-07-18
Base: `53c0ebd093cf9d3c035e169e96d277f2fd7ae2f8`

## Result

The two Important findings in `review-real-endpoint-modes.md` are fixed.

- `validate_driver_report()` now requires the configured canonical launch mode.
  A source configuration accepts only
  `source_debug + provisional_unvalidated + false`; a bundled configuration
  accepts only `bundled_release + final_validated + true`. Cross-mode reports
  fail with the fixed content-free code
  `integration_report_runtime_mode_mismatch` before scanner or gate evaluation.
- `main()` passes `config.runtime_mode` into report validation and permits only
  that fixed mismatch code through to the failed gate. Other validation errors
  retain the generic content-free failure code.
- `evaluate_gate()` independently derives success from the complete identity
  tuple. Only the two valid tuples can produce provisional/release pass. Every
  other combination produces `failed_real_endpoint` with
  `integration_report_runtime_identity_invalid`.

## RED

Command:

```text
uv run --project python-service pytest \
  python-service/tests/integration/providers/test_real_endpoint_runner.py -q
```

First result: `24 failed, 11 passed`.

- The configured-mode/report matrix failed because
  `expected_launch_mode` did not exist.
- All six invalid identity combinations were incorrectly marked as provisional
  or release pass by direct `evaluate_gate()` calls.
- The reviewer source-config/bundled-report reproduction emitted only the old
  generic validation failure rather than the fixed mismatch code.

## GREEN

Focused real-endpoint result:

```text
35 passed in 0.10s
```

Real-endpoint plus deterministic E2E runner tests:

```text
43 passed in 0.10s
```

Additional verification:

```text
uv run --project python-service python scripts/validation/run-e2e.py \
  --config benchmarks/config/e2e.yaml --runs 1
```

Result: exit `0`.

```text
uv run --project python-service ruff check \
  scripts/validation/run-real-endpoint.py \
  python-service/tests/integration/providers/test_real_endpoint_runner.py
uv run --project python-service mypy scripts/validation/run-real-endpoint.py
cd python-service && uv run ruff check . && uv run mypy src
git diff --check
```

Result: all checks passed; mypy passed for the validation runner and all 94
service source files.

No network request, Keychain access, real endpoint, or private fixture content
inspection was performed. Existing long-meeting working-tree changes were not
edited.
