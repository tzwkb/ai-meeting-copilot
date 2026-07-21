import hashlib
import zipfile
from pathlib import Path
from typing import Any

from copilot_service.bench.trusted_artifacts import TrustedArtifactInput


def materialize_trusted_inputs(
    root: Path, selected: dict[str, Any]
) -> dict[str, TrustedArtifactInput]:
    selected.pop("trusted_inventory_sha256", None)
    members = {
        (member["artifact_id"], member["path"]): member
        for member in selected["selected_members"]
    }
    inputs: dict[str, TrustedArtifactInput] = {}
    for entry in selected["artifacts"]:
        role = entry["provenance_type"]
        artifact_id = entry.get("logical_artifact_id", entry.get("logical_component_id"))
        extracted = root / "extracted" / artifact_id
        extracted.mkdir(parents=True)
        if role in {"model_data", "runtime_code"}:
            archive = root / "archives" / f"{artifact_id}.zip"
            archive.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(archive, "w") as output:
                for file in entry["files"]:
                    path = file["path"]
                    content = f"trusted:{artifact_id}:{path}".encode()
                    target = extracted / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
                    output.writestr(path, content)
                    digest = hashlib.sha256(content).hexdigest()
                    file.update(size=len(content), sha256=digest)
                    members[(artifact_id, path)].update(size=len(content), sha256=digest)
            archive_hash = hashlib.sha256(archive.read_bytes()).hexdigest()
            entry["distribution_zip"] = {
                "size": archive.stat().st_size,
                "sha256": archive_hash,
            }
            for file in entry["files"]:
                members[(artifact_id, file["path"])][
                    "distribution_zip_sha256"
                ] = archive_hash
            inputs[artifact_id] = TrustedArtifactInput(archive, extracted)
        else:
            for source in entry["source_paths"]:
                path = source["path"]
                content = f"trusted:{artifact_id}:{path}".encode()
                target = extracted / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
                digest = hashlib.sha256(content).hexdigest()
                source["sha256"] = digest
                members[(artifact_id, path)]["sha256"] = digest
            inputs[artifact_id] = TrustedArtifactInput(None, extracted)
    return inputs
