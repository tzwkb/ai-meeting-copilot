# Real-endpoint runtime modes fix report

Date: 2026-07-18

## Result

Real-endpoint execution now has two explicit modes across YAML, Python, native
CLI, supervisor endpoint identity, integration report, schema validation, and
gate evaluation.

- `source_debug` / `source-debug` requires `service_root`, is Debug-only, checks
  only the debug source profile/repository shape, and uses a removable isolated
  model root. Its only successful identity is
  `source_debug + provisional_unvalidated + release_eligible=false`, producing
  `passed_provisional_real_endpoint`.
- `bundled_release` / `bundled-release` forbids `service_root`, accepts only
  `final_validated`, and is the only release-eligible identity. The current tree
  has no bundled integration harness, so this mode returns the fixed
  `bundled_release_harness_unavailable` block without fixture or Keychain access.
- Reports derive launch/status/eligibility from the endpoint returned by the
  supervisor. Native failures use a separate fixed-shape, allowlisted failure
  result; stderr, paths, content, and credentials are not copied to the gate.
- Deterministic reports remain compatible and explicitly use
  `deterministic_fixture + provisional_unvalidated + release_eligible=false`.

The committed real-endpoint config remains a `source_debug` diagnostic. It can
prove real provider execution but is not release evidence.

## RED evidence

First Swift run:

```text
swift test --package-path native/Packages/MeetingCopilotKit --filter IntegrationScenarioRunnerTests
```

Failed at compile time on the intended missing contracts: runtime mode parsing,
source preflight/workspace APIs, endpoint-derived runtime identity, and the
three report fields.

First Python run:

```text
uv run --project python-service pytest python-service/tests/integration/providers/test_real_endpoint_runner.py -q
```

Result: `9 failed, 12 passed`. Failures were the intended missing config mode,
command propagation, report identity matrix, gate semantics, and sanitized
native failure-code reader.

The bundled fail-closed isolation test was then added separately and first
failed because preflight continued to the Keychain check. The minimal fix made
the unavailable bundled harness return before fixture or Keychain inspection.

## GREEN evidence

Fresh final runs:

```text
swift test --package-path native/Packages/MeetingCopilotKit
```

Result: `133 tests`, `0 failures`.

```text
swift test -c release --package-path native/Packages/MeetingCopilotKit --filter IntegrationScenarioRunnerTests
```

Result: `8 tests`, `0 failures`. The first Release run exposed an old test that
expected Release to accept `--service-root`; the retry passed after the test was
split into its correct Debug/Release expectations.

```text
uv run --project python-service pytest \
  python-service/tests/integration/providers/test_real_endpoint_runner.py \
  python-service/tests/integration/providers/test_e2e_runner.py -q
```

Result: `30 passed`.

```text
uv run --project python-service python scripts/validation/run-e2e.py \
  --config benchmarks/config/e2e.yaml --runs 1
```

Result: exit `0`; the native deterministic report carried
`deterministic_fixture`, `provisional_unvalidated`, and
`release_eligible=false`, and its gate remained `passed_deterministic`.

```text
uv run --project python-service ruff check \
  scripts/validation/run-real-endpoint.py \
  scripts/validation/acceptance_schema.py \
  python-service/tests/integration/providers/test_real_endpoint_runner.py
uv run --project python-service mypy \
  scripts/validation/run-real-endpoint.py \
  scripts/validation/acceptance_schema.py
cd python-service && uv run ruff check . && uv run mypy src
```

Result: all Ruff checks passed; mypy passed for the two validation scripts and
all 94 service source files.

No real endpoint, network request, Keychain secret read, or private fixture
content inspection was performed during this fix.
