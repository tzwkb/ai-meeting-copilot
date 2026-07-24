import json
from pathlib import Path


def test_e5_source_lock_has_immutable_two_file_inventory() -> None:
    project_root = Path(__file__).parents[4]
    lock = json.loads((project_root / "config/model-build-sources.lock.json").read_text())

    e5 = lock["sources"]["e5"]
    revision = "614241f622f53c4eeff9890bdc4f31cfecc418b3"
    assert e5["model_id"] == "intfloat/multilingual-e5-small"
    assert e5["repository"] == "https://huggingface.co/intfloat/multilingual-e5-small"
    assert e5["revision"] == revision
    assert e5["tokenizer_revision"] == revision
    assert e5["files"] == [
        {
            "path": "model.onnx",
            "url": f"https://huggingface.co/intfloat/multilingual-e5-small/resolve/{revision}/onnx/model.onnx",
            "size": 470268510,
            "sha256": "ca456c06b3a9505ddfd9131408916dd79290368331e7d76bb621f1cba6bc8665",
        },
        {
            "path": "tokenizer.json",
            "url": f"https://huggingface.co/intfloat/multilingual-e5-small/resolve/{revision}/onnx/tokenizer.json",
            "size": 17082730,
            "sha256": "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39",
        },
    ]
    assert e5["license"] == {
        "id": "MIT",
        "text_sha256": "904dc4d8749877f1dba1cda48200d2462dccbeb7c134d5e4ef6fa75e0198c8fe",
        "url": "https://raw.githubusercontent.com/microsoft/unilm/833df7e7832e5064a281131ee64a481afa8e5b95/LICENSE",
    }


def test_sherpa_runtime_lock_uses_minimum_os_compatible_release() -> None:
    project_root = Path(__file__).parents[4]
    lock = json.loads((project_root / "config/model-build-sources.lock.json").read_text())

    sherpa = lock["sources"]["sherpa_onnx"]
    assert sherpa == {
        "repository": "https://github.com/k2-fsa/sherpa-onnx.git",
        "revision": "13d0ae6c539d2809d32f5eaa3ef1db0c459d0b24",
        "version": "1.13.2",
        "license": {
            "id": "Apache-2.0",
            "text_sha256": "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30",
            "url": "https://raw.githubusercontent.com/k2-fsa/sherpa-onnx/v1.13.2/LICENSE",
        },
    }


def test_full_whisper_turbo_source_is_immutable() -> None:
    project_root = Path(__file__).parents[4]
    lock = json.loads((project_root / "config/model-build-sources.lock.json").read_text())

    model = lock["sources"]["whisper_large_v3_turbo"]
    assert model["repository"] == "https://huggingface.co/ggerganov/whisper.cpp"
    assert model["revision"] == "5359861c739e955e79d9a303bcbc70fb988958b1"
    assert model["file"] == {
        "path": "ggml-large-v3-turbo.bin",
        "size": 1624555275,
        "sha256": "1fc70f774d38eb169993ac391eea357ef47c88757ef72ee5943879b7e8e2bc69",
    }
