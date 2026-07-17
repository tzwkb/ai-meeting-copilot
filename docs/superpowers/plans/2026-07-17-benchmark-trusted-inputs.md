# Benchmark Trusted Inputs Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Bind benchmark decisions to descriptor-verified real artifact bytes and publish only immutable, content-free, finite-JSON snapshots.

**Architecture:** A new artifact-input verifier consumes strong runtime-only `TrustedArtifactInput` objects, derives a canonical trusted inventory, and injects only its hash into persisted documents. Promotion snapshots report files through non-symlink descriptors, validates and hashes only the snapshot, then publishes under `flock` with file/directory fsync.

**Tech Stack:** Python 3.12, `zipfile`, POSIX `dir_fd`/`O_NOFOLLOW`, `fcntl.flock`, JSON Schema draft 2020-12, pytest, Ruff, mypy.

## Global Constraints

- Runtime archive/root paths must never be serialized, rendered, printed, or logged.
- Downloadable artifacts require archive plus extracted root; bundled source requires extracted root only.
- Input key set must exactly equal selected logical artifact/component IDs.
- Trusted inventory must derive from one descriptor-bound observation; concurrent extracted-root changes fail.
- Initial undeclared directories are allowed but never enter selected inventory; every file/directory path and identity must remain stable through reconciliation.
- Production resource limits are fixed, not manifest-configurable: 20,000 archive/root members, 4 GiB per expanded ZIP member, 16 GiB archive/root expanded total, ZIP compression ratio at most 100:1 inclusive, and path depth at most 16.
- No binary fixture is committed; tests create bytes beneath `tmp_path`.
- JSON output rejects NaN and infinity and uses `allow_nan=False`.
- Promotion copies only the four baseline JSON files, never large model bytes or `report.md`.

---

### Task 1: Descriptor-bound trusted artifact inventory

**Files:**
- Create: `python-service/src/copilot_service/bench/trusted_artifacts.py`
- Modify: `python-service/src/copilot_service/bench/artifacts.py`
- Modify: `benchmarks/schemas/selected-artifact.schema.json`
- Test: `python-service/tests/unit/bench/test_artifacts.py`

**Interfaces:**
- Produces: `TrustedArtifactInput(archive_path: Path | None, extracted_root: Path)` and `bind_trusted_inventory(selected: dict[str, Any], inputs: Mapping[str, TrustedArtifactInput]) -> dict[str, Any]`.
- Produces: `trusted_inventory_sha256` in the returned selected-artifact copy.

- [ ] **Step 1: Write failing real-ZIP tests**

Create `tmp_path` archives and roots with `zipfile.ZipFile`; assert missing/extra inputs, undeclared archive members, simultaneous omission from both JSON arrays, ZIP traversal/symlink/duplicate, archive/extracted byte-size-hash mismatch, and model-data Mach-O/PE/ELF magic all raise `ValueError`.

```python
inputs = {"asr-model": TrustedArtifactInput(archive, extracted)}
with pytest.raises(ValueError, match="undeclared|native|mismatch"):
    bind_trusted_inventory(selected, inputs)
```

- [ ] **Step 2: Verify RED**

Run: `uv run pytest tests/unit/bench/test_artifacts.py -q`

Expected: collection fails because `TrustedArtifactInput` and `bind_trusted_inventory` do not exist.

- [ ] **Step 3: Implement descriptor verification**

Implement archive `os.open(..., O_NOFOLLOW)`, one-FD ZIP enumeration/stream hashing, safe/unique member validation, fixed metadata-before-expansion resource limits, magic detection, root dirfd enumeration plus `os.open(..., dir_fd=root_fd, O_NOFOLLOW)`, and post-hash root re-enumeration. Include directories and regular files in the initial/final root path set, retain every directory/file descriptor through archive reconciliation, compare device/inode/size/mtime/ctime on those same descriptors, and re-hash regular files. Allow initial undeclared empty directories while excluding every directory from the selected inventory. Construct canonical observed file objects and compute SHA-256 over sorted compact JSON with `allow_nan=False`.

- [ ] **Step 4: Verify GREEN**

Run: `uv run pytest tests/unit/bench/test_artifacts.py -q`

Expected: all artifact tests pass.

### Task 2: Closed environment, deterministic report, finite JSON, and UTC Z

**Files:**
- Create: `python-service/src/copilot_service/bench/json_safety.py`
- Modify: `python-service/src/copilot_service/bench/report.py`
- Modify: `python-service/src/copilot_service/bench/artifacts.py`
- Modify: `benchmarks/schemas/environment.schema.json`
- Test: `python-service/tests/unit/bench/test_report.py`
- Test: `python-service/tests/unit/bench/test_sensitive_scanner.py`

**Interfaces:**
- Consumes: `bind_trusted_inventory` from Task 1.
- Produces: `render_report(gate: Mapping[str, Any]) -> bytes`, `ensure_finite_json(value: object, label: str) -> None`, and strict JSON dump/load helpers.
- Changes: `create_report(..., *, artifact_inputs: Mapping[str, TrustedArtifactInput]) -> Path`.

- [ ] **Step 1: Write failing content/number/time tests**

Assert ordinary prose in `os_build`/`chip`/revisions fails, `started_at_utc` must be canonical UTC `Z` and equal `started_at`, appended benign prose in `report.md` fails promotion, and NaN/Inf/-Inf in metrics or ASR selected configuration fails without a run/baseline/decision.

```python
environment["started_at_utc"] = "not-a-time"
with pytest.raises(ValueError, match="UTC|timestamp"):
    create_report(..., artifact_inputs=inputs)
```

- [ ] **Step 2: Verify RED**

Run: `uv run pytest tests/unit/bench/test_report.py tests/unit/bench/test_sensitive_scanner.py -q`

Expected: prose/time/report/ASR nonfinite cases fail because current code accepts them.

- [ ] **Step 3: Implement closed rendering and JSON safety**

Validate environment enums/opaque bounded fields and explicit `%Y-%m-%dT%H:%M:%SZ` parsing. Require equality to canonical `started_at`. Render exact report bytes in one function and compare on promotion. Recursively reject nonfinite floats; set `allow_nan=False` for all report/decision dumps and reject JSON constants during loads.

- [ ] **Step 4: Verify GREEN**

Run: `uv run pytest tests/unit/bench/test_report.py tests/unit/bench/test_sensitive_scanner.py -q`

Expected: all focused tests pass.

### Task 3: Immutable FD snapshot and kernel-locked promotion

**Files:**
- Create: `python-service/src/copilot_service/bench/stage_result.py`
- Modify: `python-service/src/copilot_service/bench/runner.py`
- Modify: `python-service/src/copilot_service/bench/report.py`
- Test: `python-service/tests/unit/bench/test_report.py`

**Interfaces:**
- Consumes: strict report validation and trusted artifact inputs from Tasks 1-2.
- Produces: snapshot-only `promote_run(..., *, artifact_inputs: Mapping[str, TrustedArtifactInput]) -> PromotionResult`.

- [ ] **Step 1: Write failing mutation/lock tests**

Monkeypatch the scanner to mutate source report files immediately after snapshot scanning; assert baseline bytes remain the original validated bytes and `compute_baseline_sha256(baseline, fixture_hash)` equals the decision/result hash. Precreate an unlocked `.lock` file and assert promotion succeeds. Preserve the existing two-thread collision/non-mutation assertions.

- [ ] **Step 2: Verify RED**

Run: `uv run pytest tests/unit/bench/test_report.py -q`

Expected: source mutation contaminates current baseline and stale lock file blocks promotion.

- [ ] **Step 3: Implement snapshot/flock/fsync**

Open run directory and five files by dirfd with `O_NOFOLLOW`; copy exact bytes to a mode-0700 snapshot and fsync them. Validate only snapshot paths. Open reusable lock file, take nonblocking `flock`, publish the four snapshot JSON files through a private directory using injectable macOS `renamex_np(..., RENAME_EXCL)`, and fsync files/directories. Snapshot the previous decision before atomic replacement. If its parent fsync fails, restore the prior bytes or prior absence and fsync the restoration; remove an invocation-owned baseline only after restoration succeeds, and retain it if restoration fails. Apply the same durable rollback writer to the final profile.

- [ ] **Step 4: Verify GREEN**

Run: `uv run pytest tests/unit/bench/test_report.py -q`

Expected: report/concurrency tests pass.

### Task 4: Decision/profile trusted hash and finite JSON

**Files:**
- Modify: `config/decision.schema.json`
- Modify: `config/runtime-profile.schema.json`
- Modify: `python-service/src/copilot_service/bench/profile.py`
- Test: `python-service/tests/unit/bench/test_profile.py`

**Interfaces:**
- Consumes: `trusted_inventory_sha256` from selected artifact and promotion decision.
- Produces: runtime profile `trusted_inventory_sha256` stage map.

- [ ] **Step 1: Write failing binding/nonfinite tests**

Assert altered trusted hash fails finalization and previous profile remains unchanged. Parametrize NaN/Inf/-Inf in profile-bound ASR configuration and assert no JSON output or temp remains.

- [ ] **Step 2: Verify RED**

Run: `uv run pytest tests/unit/bench/test_profile.py -q`

Expected: schema lacks the trusted hash and JSON writer accepts non-standard floats.

- [ ] **Step 3: Implement decision/profile binding**

Add exact SHA-256 fields/maps to closed schemas, compare baseline selected-artifact trusted hash to decision, recursively reject nonfinite values before profile write, and serialize with `allow_nan=False` plus parent-directory fsync.

- [ ] **Step 4: Verify GREEN**

Run: `uv run pytest tests/unit/bench/test_profile.py -q`

Expected: profile tests pass.

### Task 5: Fixture schemas and strict boolean versions

**Files:**
- Add: `benchmarks/schemas/consent-record.schema.json`
- Modify: `python-service/src/copilot_service/bench/fixtures.py`
- Test: `python-service/tests/unit/bench/test_fixtures.py`

**Interfaces:**
- Consumes: existing schema loader.
- Produces: production schema validation for ASR/retrieval/consent before detailed checks.

- [ ] **Step 1: Write failing boolean-version tests**

Set ASR, retrieval, and consent `schema_version` to `True`; assert `validate_fixtures(..., write_gate=True)` returns blocked counts and writes the fixed content-free gate. Assert importer exits 2 without output for the consent case.

- [ ] **Step 2: Verify RED**

Run: `uv run pytest tests/unit/bench/test_fixtures.py -q`

Expected: ASR/retrieval boolean versions are accepted by equality checks.

- [ ] **Step 3: Implement actual schema gates**

Add the closed basis-discriminated consent schema. Call `validate_benchmark_document` for ASR, retrieval, and consent; convert schema errors into existing content-free counts/errors. Keep explicit `isinstance(version, int) and not isinstance(version, bool)` checks.

- [ ] **Step 4: Verify GREEN**

Run: `uv run pytest tests/unit/bench/test_fixtures.py -q`

Expected: all fixture/importer tests pass.

### Task 6: Strict CLI inputs, aggregate verification, report, and commit

**Files:**
- Modify: `python-service/src/copilot_service/bench/report.py`
- Modify: `python-service/tests/unit/bench/test_cli.py`
- Modify: `.superpowers/sdd/task-3-report.md` (ignored local report)

**Interfaces:**
- Consumes: `TrustedArtifactInput` and promotion API.
- Produces: stable `copilot_service.bench.stage_result.StageRunResult(run_directory: Path, artifact_inputs: Mapping[str, TrustedArtifactInput])`, canonical `bench.runner run-stage ... --decision-out FILE`, and repeatable strict manual CLI `--artifact-archive ID=PATH` and `--artifact-root ID=PATH`.

- [ ] **Step 1: Write failing CLI tests**

Assert missing, extra, malformed, and duplicate `ID=PATH` values exit 2; valid pairs promote; stderr/stdout never contain supplied absolute paths. Run a real `python -m copilot_service.bench.runner` subprocess against a temporary importable stage returning the canonical stable result and require successful in-process promotion.

- [ ] **Step 2: Verify RED**

Run: `uv run pytest tests/unit/bench/test_cli.py -q`

Expected: argparse does not recognize artifact input options.

- [ ] **Step 3: Implement CLI parsing**

Parse each repeatable option into unique ID maps, combine exact IDs into `TrustedArtifactInput`, and pass only the objects to promotion. Define `StageRunResult` in the independent `stage_result.py`; both runner and later stage modules import it there so `__main__` execution cannot create a second class identity. For dynamic winners, require that result and promote from its in-memory mapping in the same runner process. Never persist an absolute-path sidecar or print/log runtime paths. Emit content-free errors without path values.

- [ ] **Step 4: Run final verification**

Run focused/full pytest, `ruff check .`, `mypy src`, `uv lock --check`, parse every schema, run real blocked fixture/stage/profile CLIs, inspect ignored/private/runtime outputs, and append exact RED/GREEN evidence to the Task 3 report.

- [ ] **Step 5: Commit**

```bash
git add benchmarks/schemas config python-service scripts docs/superpowers
git commit -m "fix: bind benchmark artifacts to immutable inputs"
```
