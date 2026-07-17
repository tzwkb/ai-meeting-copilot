# Task 21 implementation report

## Scope

- Added the immutable E5 ONNX/tokenizer source inventory without downloading model bytes.
- Serialized Sherpa Zipformer benchmark candidates with provider `sherpa-onnx` while retaining `sherpa-zipformer` artifact paths and candidate names.
- Added E5 MIT provenance to the third-party inventory.

## File provenance

At Task 21 start, `config/model-build-sources.lock.json`,
`docs/reports/third-party-inventory.md`,
`python-service/src/copilot_service/bench/asr.py`, and
`python-service/tests/unit/bench/test_asr.py` were pre-existing untracked implementation
files in the shared worktree. Task 21 did not delete or rewrite their pre-existing ASR
implementation; it made the narrow provider-identity and inventory/test edits described below.
Because Git has no prior tracked blob for an untracked file, staging any required edit necessarily
records the complete file as a creation in the Task 21 commit.

## RED

Command:

```text
uv run --project python-service pytest python-service/tests/unit/bench/test_asr.py::test_prepare_sherpa_candidate_uses_production_provider_identity python-service/tests/unit/models/test_model_build_sources.py::test_e5_source_lock_has_immutable_two_file_inventory
```

Result: `2 failed`.

- The Sherpa candidate was serialized as `sherpa-zipformer`, not the production runtime identifier `sherpa-onnx`.
- The E5 lock entry was absent (`KeyError: 'e5'`).

## GREEN

Minimal changes:

- Added the `e5` source lock entry with the required immutable Hugging Face URLs, local names, exact sizes/hashes, and MIT license provenance.
- Changed only the Sherpa benchmark candidate provider identity and its closed allowlist to `sherpa-onnx`; concrete artifact directory and logical candidate names remain `sherpa-zipformer` / `sherpa-fp32`.
- Added focused inventory and candidate serialization/loading tests.

Focused command (same as RED): `2 passed`.

## Verification

```text
uv run --project python-service pytest python-service/tests/unit/bench/test_asr.py python-service/tests/unit/bench/test_profile.py python-service/tests/unit/models/test_model_build_sources.py
```

Result: `28 passed`.

```text
uv run --project python-service ruff check python-service/src/copilot_service/bench/asr.py python-service/tests/unit/bench/test_asr.py python-service/tests/unit/models/test_model_build_sources.py
```

Result: `All checks passed!`.

```text
uv run --project python-service mypy python-service/src
```

Result: `Success: no issues found in 93 source files`.

```text
git diff --check
python3 -m json.tool config/model-build-sources.lock.json >/dev/null
```

Result: both passed.

No model bytes were downloaded. Credentials, decisions, baselines, runtime profile, and release locks were not changed.

## Follow-up factory coverage

Added `test_benchmark_selected_sherpa_profile_serializes_and_reaches_factory`. It constructs the
benchmark-selected Sherpa configuration, validates and JSON-round-trips it through
`RuntimeProfile`/`AsrRuntimeProfile`, then invokes the real
`SelectedRuntimeComponentFactory.create`. Verified local artifact objects and dependency doubles
are used only to avoid I/O and model loading; the factory creates a `SherpaZipformerProvider` for
the serialized `sherpa-onnx` profile.

```text
uv run --project python-service pytest python-service/tests/unit/bench/test_asr.py python-service/tests/unit/bench/test_profile.py python-service/tests/unit/models/test_model_build_sources.py python-service/tests/unit/test_selected_sherpa_runtime_profile.py
```

Result: `29 passed`.

```text
uv run --project python-service ruff check python-service/tests/unit/test_selected_sherpa_runtime_profile.py
uv run --project python-service mypy python-service/src
```

Result: Ruff passed; mypy reported `Success: no issues found in 93 source files`.
