# Task 21 implementation report

## Scope

- Added the immutable E5 ONNX/tokenizer source inventory without downloading model bytes.
- Serialized Sherpa Zipformer benchmark candidates with provider `sherpa-onnx` while retaining `sherpa-zipformer` artifact paths and candidate names.
- Added E5 MIT provenance to the third-party inventory.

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
