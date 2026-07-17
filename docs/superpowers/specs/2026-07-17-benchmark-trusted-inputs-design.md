# Benchmark Trusted Inputs and Immutable Promotion Design

## Scope

Close the second Task 3 review without persisting workstation paths or binary fixtures. The change covers trusted artifact inputs, content-free reports, immutable promotion, finite JSON, fixture schema enforcement, and canonical UTC timestamps.

## Trusted artifact inputs

Add a frozen `TrustedArtifactInput` with `archive_path: Path | None` and `extracted_root: Path`. `create_report` and `promote_run` require a mapping keyed by every closed selected-artifact logical artifact/component ID. Missing, extra, or duplicate CLI keys fail before output mutation. Downloadable artifacts require both archive and extracted root; bundled project source requires only the root. Runtime paths are never serialized, rendered, or logged.

For every downloadable artifact, production opens the exact archive without following symlinks, verifies regular-file type, and keeps that descriptor open for archive enumeration, member reads, and streaming SHA-256. It never reopens the archive by path between enumeration and hashing. Archive size/hash are compared to `distribution_zip`. Before any member is opened or expanded, ZIP metadata is checked against fixed production limits: at most 20,000 members, 4 GiB per expanded member, 16 GiB total expanded bytes, compression ratio at most 100:1, and path depth at most 16 components. The ratio boundary is inclusive. These non-configurable limits bound CPU, memory, disk, and traversal work without allowing an untrusted manifest to weaken the verifier. ZIP enumeration also rejects unsafe paths, duplicate names, symlinks, undeclared files, and archive/extracted set differences. Every file is stream-hashed from both archive and extracted root and reconciled to selected-member path, size, SHA-256, provenance role, logical artifact ID, and distribution ZIP hash. Model-data members are rejected as native code when either the filename extension or Mach-O, PE, or ELF magic indicates executable code.

The extracted root is opened once as a non-symlink directory descriptor. Production enumerates from that descriptor and rejects more than 20,000 entries, more than 16 GiB total file bytes, or a path deeper than 16 components before hashing. It opens files relative to the root with `openat` semantics and `O_NOFOLLOW`; the root and every member descriptor remain open through archive reconciliation. A final verification compares device, inode, size, modification time, and change time on the same descriptors, re-hashes every file through its held descriptor, and re-enumerates the root path set. Any concurrent change fails verification, including same-inode/same-size mutation with a restored modification time. Large model bytes are never copied into the promoted baseline; the trusted inventory is derived only from this single descriptor-bound observation set.

Bundled source files are enumerated beneath the trusted root without following symlinks and reconciled to their source entries and selected-member records.

The canonical observed inventory is hashed with `allow_nan=False`. `create_report` ignores any caller-provided trusted hash, writes the recomputed hash into `selected-artifact.json`, and report promotion independently recomputes it. The decision contains the same trusted inventory hash, while `selected_artifact_sha256` binds the complete selected-artifact document.

## Content-free documents and finite JSON

Environment values remain caller-supplied but are closed to short internal identifiers: OS enum, opaque bounded build/chip/revision values, exact SHA-256, integer counts, and a canonical RFC3339 UTC timestamp ending in `Z`. `started_at_utc` must equal the canonical value derived from the timezone-aware `started_at` argument. Natural-language environment values fail.

`report.md` is produced only by a deterministic renderer over the already validated closed gate. Creation writes exactly those bytes. Promotion rerenders from staged `gate.json` and requires byte equality; appended or altered text fails even if it contains no scanner canary.

A central recursive finite-JSON check rejects NaN and positive/negative infinity before report, decision, or profile serialization. Every JSON dump sets `allow_nan=False`; strict JSON loading rejects non-standard numeric constants.

## Immutable promotion

Promotion opens the run directory and all five required artifacts with non-symlink file descriptors. It copies their exact bytes into a private staging directory, flushes and fsyncs each file, and closes the source descriptors. All parsing, schemas, privacy scanning, report rendering comparison, artifact verification, and hashes operate only on this snapshot. Later source mutations cannot affect the baseline or decision.

After validation, promotion opens a reusable lock file and acquires `fcntl.flock(LOCK_EX | LOCK_NB)`. A stale unlocked file does not block. While holding the kernel lock, it copies the four baseline JSON files from the immutable snapshot into a private publication directory, fsyncs files and directory, publishes with macOS `renamex_np(..., RENAME_EXCL)`, fsyncs the baseline parent, atomically writes/fsyncs the decision and its parent, and then releases the lock. There is no check-then-rename fallback that can overwrite an empty target directory. The no-clobber primitive is injectable for race tests and is valid on the supported macOS 14.2-or-newer deployment target.

Decision and profile writes snapshot their previous regular-file bytes, replace atomically, and fsync the parent. If the post-replace parent fsync fails, the writer restores the prior bytes or prior absence and fsyncs that restoration. Promotion removes its newly published baseline only after a proven successful decision rollback; if restoration itself fails, the baseline is retained so the visible decision can never reference a deleted target.

## Fixture schemas and CLI

Production validates ASR manifests, retrieval questions, and basis-specific consent records against repository JSON Schemas before detailed checks. Every `schema_version` is an integer exactly equal to 1; booleans fail. Fixture failure still writes only the fixed content-free blocked gate atomically.

Promotion CLI accepts repeatable `--artifact-archive ID=PATH` and `--artifact-root ID=PATH`. Parsing is strict, duplicate IDs fail, and no supplied path is printed. This is the explicit manual/recovery interface. The canonical dynamic workflow returns `StageRunResult(run_directory, artifact_inputs: Mapping[str, TrustedArtifactInput])` from the selected stage and lets `bench.runner run-stage ... --decision-out FILE` promote the winner in the same process from that in-memory mapping. It never creates a persistent absolute-path sidecar, and runtime paths never appear in report files, stdout, stderr, or logs. Existing error messages remain content-free.

## Test strategy

Tests create archives and extracted trees under `tmp_path`; no binary fixture is committed. RED/GREEN coverage includes undeclared native members despite both JSON arrays omitting them, ZIP traversal/symlink/duplicate entries, fixed resource-limit boundaries including compression ratio 100 accepted and greater than 100 rejected, mismatched archive/extracted bytes/size/hash, same-inode mutation with restored mtime, exact report rendering, natural-language environment rejection, invalid/noncanonical UTC timestamps, post-scan source mutation, stale lock files, exclusive-publication races, post-replace fsync rollback and restoration failure, baseline byte/hash consistency, NaN/infinity across report/decision/profile, boolean fixture versions, and non-mutating failures. Focused/full pytest, Ruff, mypy, lock/schema checks, real blocked CLIs, and absence of private/runtime outputs are required before the final commit.
