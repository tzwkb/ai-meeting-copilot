# Model and bundled-runtime layout contract

Status: implemented as a validation contract; no production artifact set has been generated.

The canonical runtime-profile identity is `RuntimeProfile.identity_sha256`. Both downloadable
locks and the bundled-source lock carry that value as `runtime_profile_sha256`. A provider must
reject a lock whose value differs from the active profile.

Default profile resolution has exactly two modes: source execution reads
`config/runtime-profile.json` from the repository, while a PyInstaller process reads
`runtime-profile.json` from `sys._MEIPASS`. The clean-machine smoke launches the packaged service
without `--runtime-profile` so this frozen default remains exercised.

## Lock shape

Every final lock has only these top-level fields:

```text
schema_version = 1
manifest_type = model_data | runtime_code | bundled_project_source
runtime_profile_sha256 = 64 lowercase hex characters
artifact_set_sha256 = SHA-256 of canonical JSON with this field omitted
artifacts = ordered, non-empty artifact array
```

Downloadable artifacts contain `logical_artifact_id`, immutable `source_revision`,
`artifact_metadata_sha256`, every exact `selected_artifact_sha256`, ordered
`baseline_provenance`, immutable HTTPS `distribution_zip`, `provider_roles`, relative
`destination`, exact `files`, and one license identity. Each file has `path`, `size`, `sha256`,
and `runtime_roles`. A source artifact uses `logical_component_id` and `source_paths`; it cannot
contain a URL, distribution ZIP, or installation destination.

The role vocabulary is:

- model artifacts: `asr_model`, `embedding_model`
- bundled code: `asr_runtime`, `embedding_runtime`, `vector_runtime`
- bundled source: `asr_provider_source`, `embedding_provider_source`,
  `vector_provider_source`
- model files: `asr_weights`, `asr_coreml_asset`, `asr_asset`, `embedding_onnx`,
  `embedding_tokenizer`, `embedding_asset`
- runtime files: `asr_runtime_file`, `embedding_runtime_file`, `vector_runtime_file`

Lists are intentional: one byte-identical logical artifact can be selected by multiple baseline
stages. `lock-release` deduplicates it only when all Phase 0 bytes and metadata match, while
retaining every baseline, selected-manifest hash, provider role, and file role.

## Activated model set

The first-run installer receives the Application Support model root and activates exactly one
directory:

```text
~/Library/Application Support/AI Meeting Copilot/models/
  <runtime_profile_sha256>/
    <artifact.destination>/<artifact file paths>
```

The complete set is downloaded into one random sibling staging directory. No artifact becomes
active before all distribution hashes, extracted file hashes, destination constraints, licenses,
and the set hash pass. A first activation is one atomic rename. Replacement of a damaged target
uses the platform's atomic directory-exchange primitive; failed post-activation verification
exchanges the prior target back before reporting failure. The per-profile advisory lock file is
persistent so concurrent processes always lock the same inode. Directories are mode `0700`;
files are mode `0600`.

Python integration API:

```python
model_lock = load_release_manifest(path, expected_type="model_data")
verified = verify_installed_model_set(model_lock, active_model_set_root)
asr = verified.by_role("asr_model")
embedding = verified.by_role("embedding_model")
```

Each returned artifact exposes its verified `root` and `files`; each file exposes its absolute
verified path, size, SHA-256, and runtime roles. Providers must consume only those returned paths.

## Bundled runtime set

PyInstaller places every runtime-lock destination under one dedicated resource root:

```text
copilot-service/
  runtime/
    <artifact.destination>/<artifact file paths>
```

Other PyInstaller files are outside this root. Integration API:

```python
runtime_root = bundled_runtime_root()
runtime_lock = load_release_manifest(path, expected_type="runtime_code")
verified = verify_bundled_runtime_set(runtime_lock, runtime_root)
vector = verified.by_role("vector_runtime")
```

`verify_bundled_runtime_set` requires the dedicated `runtime/` tree to contain exactly the locked
files. It does not compare the manifest against the whole PyInstaller directory.
