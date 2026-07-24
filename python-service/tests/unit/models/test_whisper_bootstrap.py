from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest


def _artifact_module() -> ModuleType:
    project_root = Path(__file__).resolve().parents[4]
    spec = importlib.util.spec_from_file_location(
        "model_artifact_builder",
        project_root / "scripts/models/_artifact.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _cmake_cache(
    path: Path,
    *,
    coreml: str,
    fallback: str = "OFF",
) -> Path:
    path.write_text(
        "\n".join(
            [
                "CMAKE_GENERATOR:INTERNAL=Ninja",
                "CMAKE_BUILD_TYPE:STRING=Release",
                "CMAKE_OSX_ARCHITECTURES:STRING=arm64",
                "CMAKE_OSX_DEPLOYMENT_TARGET:STRING=14.2",
                "BUILD_SHARED_LIBS:BOOL=ON",
                "GGML_METAL:BOOL=ON",
                f"WHISPER_COREML:BOOL={coreml}",
                f"WHISPER_COREML_ALLOW_FALLBACK:BOOL={fallback}",
                "WHISPER_BUILD_EXAMPLES:BOOL=OFF",
                "WHISPER_BUILD_TESTS:BOOL=OFF",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return path


def test_whisper_bridge_compile_includes_public_ggml_headers() -> None:
    project_root = Path(__file__).resolve().parents[4]
    script = (project_root / "scripts/models/bootstrap-whisper-cpp.sh").read_text(
        encoding="utf-8"
    )

    assert '-I"$temporary/source/include"' in script
    assert '-I"$temporary/source/ggml/include"' in script


def test_whisper_bridge_auto_detects_language_without_translation() -> None:
    project_root = Path(__file__).resolve().parents[4]
    bridge = (project_root / "scripts/models/whisper_bridge.cpp").read_text(
        encoding="utf-8"
    )

    assert 'params.language = "auto";' in bridge
    assert "params.translate = false;" in bridge


def test_whisper_bridge_enables_flash_attention() -> None:
    project_root = Path(__file__).resolve().parents[4]
    bridge = (project_root / "scripts/models/whisper_bridge.cpp").read_text(
        encoding="utf-8"
    )

    assert "context_params.flash_attn = true;" in bridge


def test_whisper_bridge_uses_five_way_beam_search() -> None:
    project_root = Path(__file__).resolve().parents[4]
    bridge = (project_root / "scripts/models/whisper_bridge.cpp").read_text(
        encoding="utf-8"
    )

    assert "WHISPER_SAMPLING_BEAM_SEARCH" in bridge
    assert "params.beam_search.beam_size = 5;" in bridge


def test_whisper_bridge_accepts_a_runtime_terminology_prompt() -> None:
    project_root = Path(__file__).resolve().parents[4]
    bridge = (project_root / "scripts/models/whisper_bridge.cpp").read_text(
        encoding="utf-8"
    )

    assert "const char *initial_prompt" in bridge
    assert "params.initial_prompt =" in bridge


def test_whisper_runtime_recipes_are_derived_from_distinct_cmake_caches(
    tmp_path: Path,
) -> None:
    module = _artifact_module()
    metal = module.whisper_runtime_recipe(
        _cmake_cache(tmp_path / "metal-cache.txt", coreml="OFF"),
        variant="metal",
        source_revision="a" * 40,
    )
    coreml = module.whisper_runtime_recipe(
        _cmake_cache(tmp_path / "coreml-cache.txt", coreml="ON"),
        variant="coreml",
        source_revision="a" * 40,
    )

    assert metal["WHISPER_COREML"] is False
    assert metal["WHISPER_COREML_ALLOW_FALLBACK"] is False
    assert coreml["WHISPER_COREML"] is True
    assert coreml["WHISPER_COREML_ALLOW_FALLBACK"] is False


@pytest.mark.parametrize(
    ("variant", "coreml", "fallback"),
    [
        ("metal", "ON", "OFF"),
        ("metal", "OFF", "ON"),
        ("coreml", "OFF", "OFF"),
        ("coreml", "ON", "ON"),
    ],
)
def test_whisper_runtime_recipe_rejects_non_strict_cache(
    tmp_path: Path,
    variant: str,
    coreml: str,
    fallback: str,
) -> None:
    module = _artifact_module()
    cache = _cmake_cache(
        tmp_path / f"{variant}-cache.txt",
        coreml=coreml,
        fallback=fallback,
    )

    with pytest.raises(ValueError, match=f"strict {variant} runtime"):
        module.whisper_runtime_recipe(
            cache,
            variant=variant,
            source_revision="a" * 40,
        )


def test_package_whisper_writes_separate_runtime_artifacts_from_cmake_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _artifact_module()
    metal_runtime = tmp_path / "metal-runtime"
    coreml_runtime = tmp_path / "coreml-runtime"
    metal_runtime.mkdir()
    coreml_runtime.mkdir()
    (metal_runtime / "libamc_whisper_bridge.dylib").write_bytes(b"metal")
    (coreml_runtime / "libamc_whisper_bridge.dylib").write_bytes(b"coreml")
    lock = {
        "whisper_cpp": {
            "revision": "a" * 40,
            "license": {"id": "MIT", "text_sha256": "b" * 64, "url": "https://invalid"},
        },
        "whisper_large_v3_turbo_q5_0": {
            "repository": "https://invalid",
            "revision": "c" * 40,
            "file": {"path": "model.bin", "size": 1, "sha256": "d" * 64},
            "license": {"id": "MIT", "text_sha256": "b" * 64, "url": "https://invalid"},
        },
        "whisper_large_v3_turbo": {
            "repository": "https://invalid",
            "revision": "c" * 40,
            "file": {"path": "model.bin", "size": 1, "sha256": "d" * 64},
            "license": {"id": "MIT", "text_sha256": "b" * 64, "url": "https://invalid"},
        },
    }
    calls: list[dict[str, Any]] = []

    monkeypatch.setattr(module, "load_lock", lambda _path: {"sources": lock})
    monkeypatch.setattr(
        module,
        "download_verified",
        lambda _source, _repository, _revision, output: output.write_bytes(b"m"),
    )

    def capture_write(output: Path, **kwargs: Any) -> Path:
        calls.append({"output": output, **kwargs})
        return output

    monkeypatch.setattr(module, "write_artifact", capture_write)
    module.package_whisper(
        tmp_path / "lock.json",
        metal_runtime,
        _cmake_cache(tmp_path / "metal-cache.txt", coreml="OFF"),
        coreml_runtime,
        _cmake_cache(tmp_path / "coreml-cache.txt", coreml="ON"),
        tmp_path / "output",
        tmp_path,
    )

    assert [call["output"].relative_to(tmp_path / "output").as_posix() for call in calls] == [
        "runtime/libwhisper",
        "runtime/libwhisper-coreml",
        "models/q5_0",
        "models/f16",
    ]
    assert [call["artifact_id"] for call in calls[:2]] == [
        "whisper-cpp-runtime",
        "whisper-cpp-runtime-coreml",
    ]
    assert calls[0]["recipe"]["WHISPER_COREML"] is False
    assert calls[1]["recipe"]["WHISPER_COREML"] is True


def test_package_whisper_validates_both_caches_before_writing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _artifact_module()
    metal_runtime = tmp_path / "metal-runtime"
    coreml_runtime = tmp_path / "coreml-runtime"
    metal_runtime.mkdir()
    coreml_runtime.mkdir()
    (metal_runtime / "libamc_whisper_bridge.dylib").write_bytes(b"metal")
    (coreml_runtime / "libamc_whisper_bridge.dylib").write_bytes(b"coreml")
    monkeypatch.setattr(
        module,
        "load_lock",
        lambda _path: {
            "sources": {
                "whisper_cpp": {"revision": "a" * 40, "license": {}},
                "whisper_large_v3_turbo_q5_0": {},
                "whisper_large_v3_turbo": {},
            }
        },
    )
    writes: list[Path] = []
    monkeypatch.setattr(
        module,
        "write_artifact",
        lambda output, **_kwargs: writes.append(output),
    )

    with pytest.raises(ValueError, match="strict coreml runtime"):
        module.package_whisper(
            tmp_path / "lock.json",
            metal_runtime,
            _cmake_cache(tmp_path / "metal-cache.txt", coreml="OFF"),
            coreml_runtime,
            _cmake_cache(
                tmp_path / "coreml-cache.txt",
                coreml="ON",
                fallback="ON",
            ),
            tmp_path / "output",
            tmp_path,
        )

    assert writes == []
