# Third-party notices

Current release inventory status: **BLOCKED — final runtime profile and exact distribution URLs
have not been produced**. This document must not be represented as a complete distributable NOTICE
until the generated lock inventory below is populated and reconciled.

The release inventory is derived only from:

- `packaging/runtime-artifacts.lock.json` for bundled runtime code;
- `packaging/model-assets.lock.json` for first-run model data and conversion outputs;
- `packaging/bundled-sources.lock.json` for selected in-repository adapter source;
- `python-service/uv.lock` for the exact packaged Python distribution versions/hashes.

Each final entry must record logical artifact/component ID, exact version or immutable revision,
distribution SHA-256 where applicable, license ID, license-text SHA-256, canonical license URL,
copyright attribution, and NOTICE obligations. A framework license does not replace a model-weight
license, and a model license does not cover converted runtime code unless its terms explicitly do.

## Bundled runtime code

No final entries recorded. Populate from the generated `runtime_code` lock after selected bytes are
downloaded and reverified. Include PyInstaller, Python, ONNX Runtime, selected NumPy components,
TLS certificates, tokenizer runtime, selected ASR runtime, Qdrant runtime, and every selected
transitive native distribution actually present in the app.

## Model weights and tokenizer/conversion assets

No final entries recorded. Populate from the generated `model_data` lock. Record ASR weights,
Core ML conversion artifacts when selected, embedding ONNX files, tokenizer files, and each
separate model license/NOTICE obligation.

## Bundled project source

No final entries recorded. Populate from the generated `bundled_project_source` lock and the
repository license/copyright record. Project source entries cannot be assigned a fabricated
download URL or an Application Support destination.

## Development-only tools

Benchmark exporters, model conversion dependencies, pytest, mypy, Ruff, Jupyter, PyTorch (unless
the finalized runtime explicitly selects it, which the current design does not), and test fixtures
are development inputs. They must not appear in the staged app. Their presence in a development
environment is not evidence that they are distributed.
