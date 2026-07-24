import sys
from pathlib import Path

import pytest

from copilot_service.models.paths import bundled_resource_path


def test_source_runtime_profile_resolves_from_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    repository_root = Path(__file__).resolve().parents[4]

    assert bundled_resource_path("runtime-profile.json") == (
        repository_root / "config/runtime-profile.json"
    )
    assert bundled_resource_path("model-assets.lock.json") == (
        repository_root / "packaging/model-assets.lock.json"
    )


def test_frozen_resources_resolve_from_meipass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)

    assert bundled_resource_path("runtime-profile.json") == tmp_path / "runtime-profile.json"
    assert bundled_resource_path("runtime") == tmp_path / "runtime"
