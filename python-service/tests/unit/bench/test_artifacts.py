from copy import deepcopy
import hashlib
import json
import stat
import zipfile
from pathlib import Path
from typing import Any

import pytest

from copilot_service.bench import trusted_artifacts
from copilot_service.bench.artifacts import (
    artifact_manifest_sha256,
    validate_selected_artifact,
)
from copilot_service.bench.trusted_artifacts import (
    TrustedArtifactInput,
    bind_trusted_inventory,
)


def _license() -> dict[str, Any]:
    return {
        "id": "Apache-2.0",
        "text_sha256": "1" * 64,
        "url": "https://www.apache.org/licenses/LICENSE-2.0.txt",
    }


def _downloadable(role: str = "model_data", *, name: str = "model") -> dict[str, Any]:
    return {
        "provenance_type": role,
        "logical_artifact_id": name,
        "source_revision": "0123456789abcdef",
        "export_recipe_sha256": "2" * 64,
        "distribution_zip": {"size": 100, "sha256": "3" * 64},
        "files": [{"path": f"{name}/weights.bin", "size": 42, "sha256": "4" * 64}],
        "tokenizer_revision": "tokenizer-full-revision",
        "wheel_sha256": [],
        "license": _license(),
    }


def _source() -> dict[str, Any]:
    return {
        "provenance_type": "bundled_project_source",
        "logical_component_id": "vector-adapter",
        "source_revision": "abcdef0123456789",
        "source_paths": [{"path": "python-service/src/adapter.py", "sha256": "5" * 64}],
        "license": _license(),
    }


def _manifest() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "artifacts": [_downloadable(), _source()],
        "selected_members": [
            {
                "path": "model/weights.bin",
                "size": 42,
                "sha256": "4" * 64,
                "provenance_type": "model_data",
                "artifact_id": "model",
                "distribution_zip_sha256": "3" * 64,
            },
            {
                "path": "python-service/src/adapter.py",
                "sha256": "5" * 64,
                "provenance_type": "bundled_project_source",
                "artifact_id": "vector-adapter",
            },
        ],
    }


def _real_manifest(
    tmp_path: Path,
    archive_members: list[tuple[str, bytes]],
    *,
    declared_count: int | None = None,
    role: str = "model_data",
) -> tuple[dict[str, Any], dict[str, TrustedArtifactInput]]:
    archive = tmp_path / "artifact.zip"
    extracted = tmp_path / "extracted"
    extracted.mkdir()
    with zipfile.ZipFile(archive, "w") as output:
        for path, content in archive_members:
            output.writestr(path, content)
            target = extracted / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
    declared = archive_members[: declared_count if declared_count is not None else len(archive_members)]
    archive_hash = hashlib.sha256(archive.read_bytes()).hexdigest()
    files = [
        {"path": path, "size": len(content), "sha256": hashlib.sha256(content).hexdigest()}
        for path, content in declared
    ]
    selected_members = [
        {
            **member,
            "provenance_type": role,
            "artifact_id": "real-model",
            "distribution_zip_sha256": archive_hash,
        }
        for member in files
    ]
    manifest = {
        "schema_version": 1,
        "artifacts": [
            {
                "provenance_type": role,
                "logical_artifact_id": "real-model",
                "source_revision": "0123456789abcdef",
                "export_recipe_sha256": "2" * 64,
                "distribution_zip": {
                    "size": archive.stat().st_size,
                    "sha256": archive_hash,
                },
                "files": files,
                "license": _license(),
            }
        ],
        "selected_members": selected_members,
    }
    return manifest, {
        "real-model": TrustedArtifactInput(archive_path=archive, extracted_root=extracted)
    }


def test_binds_real_archive_and_extracted_inventory(tmp_path: Path) -> None:
    manifest, inputs = _real_manifest(tmp_path, [("model/weights.bin", b"weights")])
    bound = bind_trusted_inventory(manifest, inputs)
    assert len(bound["trusted_inventory_sha256"]) == 64
    assert "artifact.zip" not in json.dumps(bound)
    assert str(tmp_path) not in json.dumps(bound)
    validate_selected_artifact(bound)
    assert len(artifact_manifest_sha256(bound)) == 64


@pytest.mark.parametrize("mutation", ["missing", "extra"])
def test_trusted_input_keys_must_exactly_match_manifest(tmp_path: Path, mutation: str) -> None:
    manifest, inputs = _real_manifest(tmp_path, [("model/weights.bin", b"weights")])
    if mutation == "missing":
        inputs = {}
    else:
        inputs["extra"] = next(iter(inputs.values()))
    with pytest.raises(ValueError, match="input|artifact"):
        bind_trusted_inventory(manifest, inputs)


@pytest.mark.parametrize(
    "native_bytes",
    [b"\x7fELFpayload", b"\xcf\xfa\xed\xfepayload", b"MZpayload"],
)
def test_undeclared_native_archive_member_is_rejected_when_both_json_arrays_omit_it(
    tmp_path: Path, native_bytes: bytes
) -> None:
    manifest, inputs = _real_manifest(
        tmp_path,
        [("model/weights.bin", b"weights"), ("model/opaque.bin", native_bytes)],
        declared_count=1,
    )
    with pytest.raises(ValueError, match="undeclared|native"):
        bind_trusted_inventory(manifest, inputs)


@pytest.mark.parametrize("mutation", ["archive_hash", "declared_hash", "extracted_bytes"])
def test_real_member_content_size_and_hash_must_match(
    tmp_path: Path, mutation: str
) -> None:
    manifest, inputs = _real_manifest(tmp_path, [("model/weights.bin", b"weights")])
    if mutation == "archive_hash":
        manifest["artifacts"][0]["distribution_zip"]["sha256"] = "0" * 64
        manifest["selected_members"][0]["distribution_zip_sha256"] = "0" * 64
    elif mutation == "declared_hash":
        manifest["artifacts"][0]["files"][0]["sha256"] = "0" * 64
        manifest["selected_members"][0]["sha256"] = "0" * 64
    else:
        inputs["real-model"].extracted_root.joinpath("model/weights.bin").write_bytes(
            b"different"
        )
    with pytest.raises(ValueError, match="hash|size|mismatch"):
        bind_trusted_inventory(manifest, inputs)


@pytest.mark.parametrize("mutation", ["traversal", "symlink", "duplicate"])
def test_archive_rejects_unsafe_or_duplicate_members(tmp_path: Path, mutation: str) -> None:
    manifest, inputs = _real_manifest(tmp_path, [("model/weights.bin", b"weights")])
    archive = inputs["real-model"].archive_path
    assert archive is not None
    archive.unlink()
    with zipfile.ZipFile(archive, "w") as output:
        if mutation == "traversal":
            output.writestr("../escape.bin", b"escape")
        elif mutation == "duplicate":
            output.writestr("model/weights.bin", b"weights")
            with pytest.warns(UserWarning, match="Duplicate name"):
                output.writestr("model/weights.bin", b"weights")
        else:
            info = zipfile.ZipInfo("model/weights.bin")
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            output.writestr(info, b"target")
    archive_hash = hashlib.sha256(archive.read_bytes()).hexdigest()
    manifest["artifacts"][0]["distribution_zip"] = {
        "size": archive.stat().st_size,
        "sha256": archive_hash,
    }
    manifest["selected_members"][0]["distribution_zip_sha256"] = archive_hash
    with pytest.raises(ValueError, match="path|symlink|duplicate|member"):
        bind_trusted_inventory(manifest, inputs)


def test_archive_mutation_during_descriptor_verification_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest, inputs = _real_manifest(tmp_path, [("model/weights.bin", b"weights")])
    archive = inputs["real-model"].archive_path
    assert archive is not None
    original_members = trusted_artifacts._archive_members

    def mutate_after_members(
        descriptor: int,
    ) -> dict[str, tuple[int, str, bytes]]:
        members = original_members(descriptor)
        content = archive.read_bytes()
        archive.write_bytes(bytes([content[0] ^ 0xFF]) + content[1:])
        return members

    monkeypatch.setattr(trusted_artifacts, "_archive_members", mutate_after_members)
    with pytest.raises(ValueError, match="changed|archive"):
        bind_trusted_inventory(manifest, inputs)


def test_valid_manifest_accounts_for_every_selected_member() -> None:
    value = _manifest()
    validate_selected_artifact(value)
    assert len(artifact_manifest_sha256(value)) == 64


def test_order_and_complete_set_are_part_of_manifest_hash() -> None:
    first = _manifest()
    second = deepcopy(first)
    second["artifacts"] = list(reversed(second["artifacts"]))
    assert artifact_manifest_sha256(first) != artifact_manifest_sha256(second)


def test_rejects_mixed_code_and_model_distribution_zip() -> None:
    value = _manifest()
    runtime = _downloadable("runtime_code", name="runtime")
    runtime["distribution_zip"] = deepcopy(value["artifacts"][0]["distribution_zip"])
    value["artifacts"].append(runtime)
    with pytest.raises(ValueError, match="mixed provenance roles"):
        validate_selected_artifact(value)


def test_rejects_source_with_distribution_fields() -> None:
    value = _manifest()
    value["artifacts"][1]["distribution_zip"] = {"size": 1, "sha256": "3" * 64}
    with pytest.raises(ValueError, match="unknown fields"):
        validate_selected_artifact(value)


def test_rejects_downloadable_without_distribution_provenance() -> None:
    value = _manifest()
    del value["artifacts"][0]["distribution_zip"]
    with pytest.raises(ValueError, match="required fields"):
        validate_selected_artifact(value)


@pytest.mark.parametrize(
    "bad_path", ["../escape", "/Users/person/model", "a/../../escape", "a\\member"]
)
def test_rejects_path_traversal_and_workstation_paths(bad_path: str) -> None:
    value = _manifest()
    value["artifacts"][0]["files"][0]["path"] = bad_path
    with pytest.raises(ValueError, match="relative path"):
        validate_selected_artifact(value)


def test_rejects_duplicate_files_across_entries() -> None:
    value = _manifest()
    duplicate = _downloadable(name="other")
    duplicate["files"] = deepcopy(value["artifacts"][0]["files"])
    value["artifacts"].append(duplicate)
    with pytest.raises(ValueError, match="duplicate selected member"):
        validate_selected_artifact(value)


def test_rejects_unaccounted_selected_member() -> None:
    value = _manifest()
    value["selected_members"].pop()
    with pytest.raises(ValueError, match="unaccounted selected members"):
        validate_selected_artifact(value)


def test_rejects_selected_member_with_wrong_role() -> None:
    value = _manifest()
    value["selected_members"][0]["provenance_type"] = "runtime_code"
    with pytest.raises(ValueError, match="selected member manifest"):
        validate_selected_artifact(value)


def test_rejects_model_data_native_library_member() -> None:
    value = _manifest()
    value["artifacts"][0]["files"][0]["path"] = "model/backend.dylib"
    value["selected_members"][0]["path"] = "model/backend.dylib"
    with pytest.raises(ValueError, match="model_data.*native code"):
        validate_selected_artifact(value)


def test_selected_member_inventory_is_hash_bound() -> None:
    first = _manifest()
    second = deepcopy(first)
    second["selected_members"] = list(reversed(second["selected_members"]))
    assert artifact_manifest_sha256(first) != artifact_manifest_sha256(second)


def test_rejects_empty_artifact_set() -> None:
    with pytest.raises(ValueError, match="at least one"):
        validate_selected_artifact(
            {"schema_version": 1, "artifacts": [], "selected_members": []}
        )


def test_rejects_mutable_source_revision() -> None:
    value = _manifest()
    value["artifacts"][0]["source_revision"] = "main"
    with pytest.raises(ValueError, match="immutable source revision"):
        validate_selected_artifact(value)


def test_selected_artifact_json_schema_is_closed_oneof() -> None:
    root = Path(__file__).parents[4]
    schema = json.loads((root / "benchmarks/schemas/selected-artifact.schema.json").read_text())
    assert schema["additionalProperties"] is False
    branches = schema["properties"]["artifacts"]["items"]["oneOf"]
    assert len(branches) == 3
    assert all(branch["additionalProperties"] is False for branch in branches)
