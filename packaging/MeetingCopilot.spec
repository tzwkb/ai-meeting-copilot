from __future__ import annotations

import json
import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs


repository_root = Path(os.environ["AMC_REPOSITORY_ROOT"]).resolve()
runtime_staging = Path(os.environ["AMC_RUNTIME_STAGING"]).resolve()
profile_path = Path(os.environ["AMC_RUNTIME_PROFILE"]).resolve()
quality_calibration = Path(os.environ["AMC_QUALITY_CALIBRATION"])
runtime_manifest = Path(os.environ["AMC_RUNTIME_MANIFEST"]).resolve()
model_manifest = Path(os.environ["AMC_MODEL_MANIFEST"]).resolve()
source_manifest = Path(os.environ["AMC_SOURCE_MANIFEST"]).resolve()
service_source = repository_root / "python-service" / "src"
entrypoint = service_source / "copilot_service" / "__main__.py"

profile = json.loads(profile_path.read_text(encoding="utf-8"))
asr_provider = profile["asr"]["provider"]
embedding_provider = profile["embedding"]["provider"]
vector_provider = profile["vector_store"]["provider"]
sparse_provider = profile["embedding"]["sparse_encoder"]

hiddenimports = [
    "copilot_service.models.installer",
    "copilot_service.models.manifest",
    "copilot_service.runtime",
    "markdown_it",
    "onnxruntime",
    "qdrant_client",
    "tokenizers",
]
asr_modules = {
    "whisper-cpp": "copilot_service.providers.whisper_cpp",
    "sherpa-onnx": "copilot_service.providers.sherpa_zipformer",
}
embedding_modules = {
    "e5-onnx": "copilot_service.providers.e5_onnx",
    "e5-hybrid": "copilot_service.providers.e5_onnx",
    "bge-m3-onnx": "copilot_service.providers.bge_m3_onnx",
}
hiddenimports.append(asr_modules[asr_provider])
hiddenimports.append(embedding_modules[embedding_provider])
if sparse_provider != "none":
    hiddenimports.append("jieba")
if vector_provider == "qdrant-edge-py":
    hiddenimports.extend(["copilot_service.vector.qdrant_edge", "qdrant_edge"])
else:
    hiddenimports.append("copilot_service.vector.qdrant_local")

excluded = [
    "IPython",
    "jupyter",
    "matplotlib",
    "pandas",
    "pytest",
    "torch",
    "transformers",
]
if asr_provider != "sherpa-onnx":
    excluded.append("sherpa_onnx")
if vector_provider != "qdrant-edge-py":
    excluded.extend(["qdrant_edge", "copilot_service.vector.qdrant_edge"])

datas = [
    (str(profile_path), "."),
    (str(quality_calibration), "."),
    (str(runtime_manifest), "."),
    (str(model_manifest), "."),
    (str(source_manifest), "."),
]
datas += collect_data_files("certifi")
datas += collect_data_files("tokenizers")
if sparse_provider != "none":
    datas += collect_data_files("jieba")
binaries = collect_dynamic_libs("onnxruntime")

macho_magics = {
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
    b"\xca\xfe\xba\xbf",
    b"\xbf\xba\xfe\xca",
}
for path in sorted(runtime_staging.rglob("*")):
    if not path.is_file() or path.is_symlink():
        continue
    relative = path.relative_to(runtime_staging)
    destination = str(Path("runtime") / relative.parent)
    with path.open("rb") as source:
        magic = source.read(4)
    target = binaries if magic in macho_magics else datas
    target.append((str(path), destination))

analysis = Analysis(
    [str(entrypoint)],
    pathex=[str(service_source), str(runtime_staging)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excluded,
    noarchive=False,
    optimize=1,
)
pyz = PYZ(analysis.pure)
executable = EXE(
    pyz,
    analysis.scripts,
    [],
    exclude_binaries=True,
    name="copilot-service",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    target_arch="arm64",
    contents_directory=".",
)
collection = COLLECT(
    executable,
    analysis.binaries,
    analysis.datas,
    strip=False,
    upx=False,
    name="copilot-service",
)
