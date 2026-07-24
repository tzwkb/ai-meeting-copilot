import asyncio
import errno
import fcntl
import hashlib
import io
import os
import stat
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from copilot_service.models import installer as installer_module
from copilot_service.models import manifest as manifest_module
from copilot_service.models.installer import ModelInstallError, install_model_set
from copilot_service.models.manifest import (
    HTTPSArchiveFetcher,
    ManifestError,
    verify_installed_model_set,
)


PROFILE_HASH = "a" * 64
LICENSE_A = {
    "id": "license-a",
    "text_sha256": "b" * 64,
    "url": "https://licenses.example/a",
}
LICENSE_B = {
    "id": "license-b",
    "text_sha256": "c" * 64,
    "url": "https://licenses.example/b",
}


def _archive(path: str, content: bytes) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr(path, content)
    return output.getvalue()


def _manifest(
    definitions: list[tuple[str, str, bytes, dict[str, str]]],
    *,
    profile_hash: str = PROFILE_HASH,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    artifacts: list[dict[str, Any]] = []
    archives: dict[str, bytes] = {}
    for logical_id, member_path, content, license_value in definitions:
        archive = _archive(member_path, content)
        url = f"https://downloads.example/{logical_id}.zip"
        archives[url] = archive
        runtime_role = (
            "embedding_onnx" if member_path.endswith(".onnx") else "embedding_tokenizer"
        )
        artifacts.append(
            {
                "logical_artifact_id": logical_id,
                "provenance_type": "model_data",
                "provider_roles": ["embedding_model"],
                "source_revision": f"{logical_id}-revision-1",
                "artifact_metadata_sha256": "d" * 64,
                "selected_artifact_sha256": "e" * 64,
                "baseline_provenance": [
                    {"stage": "retrieval", "baseline_id": "2" * 12}
                ],
                "distribution_zip": {
                    "url": url,
                    "size": len(archive),
                    "sha256": hashlib.sha256(archive).hexdigest(),
                },
                "files": [
                    {
                        "path": member_path,
                        "size": len(content),
                        "sha256": hashlib.sha256(content).hexdigest(),
                        "runtime_roles": [runtime_role],
                    }
                ],
                "license": license_value,
                "destination": logical_id,
            }
        )
    value = {
        "schema_version": 1,
        "manifest_type": "model_data",
        "runtime_profile_sha256": profile_hash,
        "artifact_set_sha256": "0" * 64,
        "artifacts": sorted(artifacts, key=lambda item: item["logical_artifact_id"]),
    }
    value["artifact_set_sha256"] = manifest_module._artifact_set_hash(value)
    return value, archives


class FakeFetcher:
    def __init__(
        self,
        archives: dict[str, bytes],
        *,
        failing_url: str | None = None,
        pause: bool = False,
    ) -> None:
        self.archives = archives
        self.failing_url = failing_url
        self.pause = pause
        self.calls: list[str] = []
        self.active = 0
        self.max_active = 0

    async def fetch(
        self,
        *,
        url: str,
        destination: Path,
        expected_size: int,
        expected_sha256: str,
    ) -> None:
        self.calls.append(url)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(0.01 if self.pause else 0)
            if url == self.failing_url:
                raise ManifestError("blocked_artifact_distribution")
            data = self.archives[url]
            if len(data) != expected_size or hashlib.sha256(data).hexdigest() != expected_sha256:
                raise ManifestError("artifact_distribution_mismatch")
            destination.write_bytes(data)
            destination.chmod(0o600)
        finally:
            self.active -= 1


@pytest.mark.parametrize("accepted", [[], ["license-a", "unknown"]])
async def test_complete_license_set_is_required_before_network(
    tmp_path: Path,
    accepted: list[str],
) -> None:
    manifest, archives = _manifest(
        [
            ("model-a", "model.onnx", b"model", LICENSE_A),
            ("model-b", "tokenizer.json", b"tokens", LICENSE_B),
        ]
    )
    fetcher = FakeFetcher(archives)

    with pytest.raises(ModelInstallError, match="model_license_acceptance_incomplete"):
        await install_model_set(
            manifest=manifest,
            destination=tmp_path / "models",
            accepted_license_ids=accepted,
            fetcher=fetcher,
            allowed_application_support_root=tmp_path,
        )

    assert fetcher.calls == []
    assert not (tmp_path / "models").exists()


async def test_duplicate_acceptance_flags_are_normalized_without_weakening_coverage(
    tmp_path: Path,
) -> None:
    manifest, archives = _manifest(
        [
            ("model-a", "model.onnx", b"model", LICENSE_A),
            ("model-b", "tokenizer.json", b"tokens", LICENSE_B),
        ]
    )

    installed = await install_model_set(
        manifest=manifest,
        destination=tmp_path / "models",
        accepted_license_ids=["license-a", "license-a", "license-b"],
        fetcher=FakeFetcher(archives),
        allowed_application_support_root=tmp_path,
    )

    assert installed == tmp_path / "models" / PROFILE_HASH
    verify_installed_model_set(manifest, installed)
    assert (tmp_path / "models" / f".{PROFILE_HASH}.install.lock").is_file()


async def test_install_uses_bounded_concurrency_two_and_seals_permissions(
    tmp_path: Path,
) -> None:
    manifest, archives = _manifest(
        [
            ("model-a", "a.onnx", b"a", LICENSE_A),
            ("model-b", "b.onnx", b"b", LICENSE_A),
            ("model-c", "tokenizer.json", b"c", LICENSE_A),
        ]
    )
    fetcher = FakeFetcher(archives, pause=True)

    installed = await install_model_set(
        manifest=manifest,
        destination=tmp_path / "models",
        accepted_license_ids=["license-a"],
        fetcher=fetcher,
        allowed_application_support_root=tmp_path,
    )

    assert fetcher.max_active == 2
    for path in [installed, *installed.rglob("*")]:
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode == (0o700 if path.is_dir() else 0o600)


async def test_interrupted_multi_artifact_install_never_activates_partial_set(
    tmp_path: Path,
) -> None:
    manifest, archives = _manifest(
        [
            ("model-a", "a.onnx", b"a", LICENSE_A),
            ("model-b", "b.onnx", b"b", LICENSE_A),
        ]
    )
    failing_url = "https://downloads.example/model-b.zip"

    with pytest.raises(ModelInstallError):
        await install_model_set(
            manifest=manifest,
            destination=tmp_path / "models",
            accepted_license_ids=["license-a"],
            fetcher=FakeFetcher(archives, failing_url=failing_url),
            allowed_application_support_root=tmp_path,
        )

    assert not (tmp_path / "models" / PROFILE_HASH).exists()
    assert not list((tmp_path / "models").glob(f".{PROFILE_HASH}.staging-*"))


async def test_failed_new_set_keeps_previously_verified_set(tmp_path: Path) -> None:
    first_hash = "1" * 64
    first, first_archives = _manifest(
        [("first", "first.onnx", b"first", LICENSE_A)],
        profile_hash=first_hash,
    )
    root = tmp_path / "models"
    prior = await install_model_set(
        manifest=first,
        destination=root,
        accepted_license_ids=["license-a"],
        fetcher=FakeFetcher(first_archives),
        allowed_application_support_root=tmp_path,
    )
    second, second_archives = _manifest(
        [
            ("second-a", "a.onnx", b"a", LICENSE_A),
            ("second-b", "b.onnx", b"b", LICENSE_A),
        ]
    )

    with pytest.raises(ModelInstallError):
        await install_model_set(
            manifest=second,
            destination=root,
            accepted_license_ids=["license-a"],
            fetcher=FakeFetcher(
                second_archives,
                failing_url="https://downloads.example/second-b.zip",
            ),
            allowed_application_support_root=tmp_path,
        )

    verify_installed_model_set(first, prior)
    assert not (root / PROFILE_HASH).exists()


async def test_duplicate_install_request_is_rejected_before_download(tmp_path: Path) -> None:
    manifest, archives = _manifest(
        [("model", "model.onnx", b"model", LICENSE_A)]
    )
    root = tmp_path / "models"
    root.mkdir()
    lock_path = root / f".{PROFILE_HASH}.install.lock"
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    fetcher = FakeFetcher(archives)

    try:
        with pytest.raises(ModelInstallError, match="model_install_in_progress"):
            await install_model_set(
                manifest=manifest,
                destination=root,
                accepted_license_ids=["license-a"],
                fetcher=fetcher,
                allowed_application_support_root=tmp_path,
            )
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)

    assert fetcher.calls == []
    assert lock_path.is_file()


async def test_invalid_existing_set_is_atomically_replaced(tmp_path: Path) -> None:
    manifest, archives = _manifest(
        [("model", "model.onnx", b"replacement", LICENSE_A)]
    )
    root = tmp_path / "models"
    invalid_root = root / PROFILE_HASH
    (invalid_root / "prior").mkdir(parents=True)
    (invalid_root / "prior/corrupt.bin").write_bytes(b"prior")

    installed = await install_model_set(
        manifest=manifest,
        destination=root,
        accepted_license_ids=["license-a"],
        fetcher=FakeFetcher(archives),
        allowed_application_support_root=tmp_path,
    )

    verify_installed_model_set(manifest, installed)
    assert not (installed / "prior/corrupt.bin").exists()


async def test_failed_post_activation_verification_restores_prior_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest, archives = _manifest(
        [("model", "model.onnx", b"replacement", LICENSE_A)]
    )
    root = tmp_path / "models"
    final_root = root / PROFILE_HASH
    (final_root / "prior").mkdir(parents=True)
    prior_file = final_root / "prior/corrupt.bin"
    prior_file.write_bytes(b"prior")
    real_verify = verify_installed_model_set

    def fail_activated_set(value: dict[str, Any], candidate: Path) -> Any:
        replacement = candidate / "model/model.onnx"
        if candidate == final_root and replacement.is_file():
            raise ManifestError("artifact_extracted_hash_mismatch")
        return real_verify(value, candidate)

    monkeypatch.setattr(
        installer_module,
        "verify_installed_model_set",
        fail_activated_set,
    )

    with pytest.raises(ModelInstallError, match="artifact_extracted_hash_mismatch"):
        await install_model_set(
            manifest=manifest,
            destination=root,
            accepted_license_ids=["license-a"],
            fetcher=FakeFetcher(archives),
            allowed_application_support_root=tmp_path,
        )

    assert prior_file.read_bytes() == b"prior"
    assert not (final_root / "model/model.onnx").exists()


async def test_wrong_extracted_hash_removes_staging(tmp_path: Path) -> None:
    manifest, archives = _manifest(
        [("model", "model.onnx", b"model", LICENSE_A)]
    )
    manifest["artifacts"][0]["files"][0]["sha256"] = "0" * 64
    manifest["artifact_set_sha256"] = manifest_module._artifact_set_hash(manifest)

    with pytest.raises(ModelInstallError, match="artifact_extracted_hash_mismatch"):
        await install_model_set(
            manifest=manifest,
            destination=tmp_path / "models",
            accepted_license_ids=["license-a"],
            fetcher=FakeFetcher(archives),
            allowed_application_support_root=tmp_path,
        )

    assert not (tmp_path / "models" / PROFILE_HASH).exists()


async def test_no_space_during_atomic_activation_keeps_set_inactive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest, archives = _manifest(
        [("model", "model.onnx", b"model", LICENSE_A)]
    )

    def no_space(source: Path, destination: Path) -> None:
        del source, destination
        raise OSError(errno.ENOSPC, "injected")

    monkeypatch.setattr(installer_module.os, "rename", no_space)
    with pytest.raises(ModelInstallError, match="model_install_no_space"):
        await install_model_set(
            manifest=manifest,
            destination=tmp_path / "models",
            accepted_license_ids=["license-a"],
            fetcher=FakeFetcher(archives),
            allowed_application_support_root=tmp_path,
        )

    assert not (tmp_path / "models" / PROFILE_HASH).exists()


async def test_runtime_code_manifest_cannot_enter_first_run_installer(tmp_path: Path) -> None:
    manifest, archives = _manifest(
        [("runtime", "runtime.dylib", b"runtime", LICENSE_A)]
    )
    manifest["manifest_type"] = "runtime_code"
    manifest["artifacts"][0]["provenance_type"] = "runtime_code"
    manifest["artifacts"][0]["provider_roles"] = ["vector_runtime"]
    manifest["artifacts"][0]["files"][0]["runtime_roles"] = ["vector_runtime_file"]
    manifest["artifact_set_sha256"] = manifest_module._artifact_set_hash(manifest)
    fetcher = FakeFetcher(archives)

    with pytest.raises(ModelInstallError, match="manifest_role_invalid"):
        await install_model_set(
            manifest=manifest,
            destination=tmp_path / "models",
            accepted_license_ids=["license-a"],
            fetcher=fetcher,
            allowed_application_support_root=tmp_path,
        )

    assert fetcher.calls == []


async def test_overlapping_destinations_reject_before_network(tmp_path: Path) -> None:
    manifest, archives = _manifest(
        [
            ("model-a", "a.onnx", b"a", LICENSE_A),
            ("model-b", "b.onnx", b"b", LICENSE_A),
        ]
    )
    manifest["artifacts"][0]["destination"] = "model"
    manifest["artifacts"][1]["destination"] = "model/child"
    manifest["artifact_set_sha256"] = manifest_module._artifact_set_hash(manifest)
    fetcher = FakeFetcher(archives)

    with pytest.raises(ModelInstallError, match="artifact_destination_overlap"):
        await install_model_set(
            manifest=manifest,
            destination=tmp_path / "models",
            accepted_license_ids=["license-a"],
            fetcher=fetcher,
            allowed_application_support_root=tmp_path,
        )

    assert fetcher.calls == []


async def test_https_fetcher_rejects_redirect_downgrade(tmp_path: Path) -> None:
    archive = _archive("model.onnx", b"model")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.scheme == "https":
            return httpx.Response(302, headers={"Location": "http://downloads.example/model.zip"})
        return httpx.Response(200, content=archive)

    fetcher = HTTPSArchiveFetcher(transport=httpx.MockTransport(handler))
    with pytest.raises(ManifestError, match="blocked_artifact_distribution"):
        await fetcher.fetch(
            url="https://downloads.example/model.zip",
            destination=tmp_path / "model.zip",
            expected_size=len(archive),
            expected_sha256=hashlib.sha256(archive).hexdigest(),
        )
    assert not (tmp_path / "model.zip").exists()
