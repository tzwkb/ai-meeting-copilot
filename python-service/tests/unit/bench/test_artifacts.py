from copy import deepcopy
import json
from pathlib import Path
from typing import Any

import pytest

from copilot_service.bench.artifacts import (
    artifact_manifest_sha256,
    validate_selected_artifact,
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
