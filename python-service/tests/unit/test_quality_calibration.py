import json
from pathlib import Path

import pytest

from copilot_service.config import (
    RuntimeProfileError,
    load_quality_calibration,
)


def _write_calibration(path: Path, *, status: str = "provisional_unvalidated") -> None:
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "validation_status": status,
                "comparator_version": (
                    "normalized_answer_cosine_v1:multilingual-e5-small@immutable-revision"
                ),
                "material_change_threshold": 0.91,
            }
        ),
        encoding="utf-8",
    )


def test_debug_quality_calibration_is_explicitly_version_bound(tmp_path: Path) -> None:
    path = tmp_path / "quality-calibration.json"
    _write_calibration(path)

    calibration = load_quality_calibration(path, require_final=False)

    assert calibration.validation_status == "provisional_unvalidated"
    assert calibration.comparator_version.endswith(
        ":multilingual-e5-small@immutable-revision"
    )
    assert calibration.material_change_threshold == 0.91


def test_release_rejects_provisional_quality_calibration(tmp_path: Path) -> None:
    path = tmp_path / "quality-calibration.json"
    _write_calibration(path)

    with pytest.raises(RuntimeProfileError, match="quality_calibration_not_final"):
        load_quality_calibration(path, require_final=True)


def test_missing_quality_calibration_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(RuntimeProfileError, match="quality_calibration_unavailable"):
        load_quality_calibration(tmp_path / "missing.json", require_final=False)


def test_bundled_calibration_matches_debug_embedding_identity() -> None:
    repository = Path(__file__).parents[3]
    debug = json.loads(
        (repository / "config/debug-runtime-profile.json").read_text(encoding="utf-8")
    )
    calibration = load_quality_calibration(
        repository / "packaging/adaptive-quality-calibration.json",
        require_final=False,
    )
    embedding = debug["profile"]["embedding"]

    assert calibration.comparator_version == (
        "normalized_answer_cosine_v1:"
        f"{embedding['model_id']}@{embedding['revision']}"
    )


@pytest.mark.parametrize(
    "mutation",
    [
        {"comparator_version": ""},
        {"material_change_threshold": 1.1},
        {"validation_status": "unknown"},
    ],
)
def test_quality_calibration_rejects_invalid_identity_or_threshold(
    tmp_path: Path,
    mutation: dict[str, object],
) -> None:
    path = tmp_path / "quality-calibration.json"
    _write_calibration(path)
    value = json.loads(path.read_text(encoding="utf-8"))
    value.update(mutation)
    path.write_text(json.dumps(value), encoding="utf-8")

    with pytest.raises(RuntimeProfileError, match="quality_calibration_invalid"):
        load_quality_calibration(path, require_final=False)
