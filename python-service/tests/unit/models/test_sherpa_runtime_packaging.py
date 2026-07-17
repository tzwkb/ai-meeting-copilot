from __future__ import annotations

import importlib.util
import sys
import tomllib
from pathlib import Path
from types import ModuleType


def _project_root() -> Path:
    return Path(__file__).resolve().parents[4]


def _fetch_module() -> ModuleType:
    scripts = _project_root() / "scripts/models"
    sys.path.insert(0, str(scripts))
    try:
        spec = importlib.util.spec_from_file_location(
            "fetch_sherpa_zipformer",
            scripts / "fetch-sherpa-zipformer.py",
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(scripts))


def test_asr_candidate_group_pins_sherpa_wrapper_and_core() -> None:
    project = tomllib.loads(
        (_project_root() / "python-service/pyproject.toml").read_text(encoding="utf-8")
    )

    assert project["dependency-groups"]["asr-candidates"] == [
        "sherpa-onnx==1.13.2",
        "sherpa-onnx-core==1.13.2",
    ]


def test_runtime_materializer_includes_sherpa_wrapper_and_core(
    tmp_path: Path,
    monkeypatch,
) -> None:
    module = _fetch_module()
    lock = tmp_path / "uv.lock"
    lock.write_text(
        """
version = 1

[[package]]
name = "sherpa-onnx"
version = "1.13.2"
wheels = [
  { url = "https://example.invalid/sherpa_onnx-1.13.2-cp312-cp312-macosx_11_0_arm64.whl", hash = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", size = 1 },
]

[[package]]
name = "sherpa-onnx-core"
version = "1.13.2"
wheels = [
  { url = "https://example.invalid/sherpa_onnx_core-1.13.2-py3-none-macosx_11_0_arm64.whl", hash = "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", size = 1 },
]
""",
        encoding="utf-8",
    )

    def fake_download(_wheel, output: Path) -> None:
        output.write_bytes(b"x")

    monkeypatch.setattr(module, "_download_wheel", fake_download)
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()
    wheels = module._materialize_runtime_wheels(
        lock,
        runtime_root,
        expected_version="1.13.2",
    )

    assert [path.name for path in wheels] == [
        "sherpa_onnx-1.13.2-cp312-cp312-macosx_11_0_arm64.whl",
        "sherpa_onnx_core-1.13.2-py3-none-macosx_11_0_arm64.whl",
    ]
