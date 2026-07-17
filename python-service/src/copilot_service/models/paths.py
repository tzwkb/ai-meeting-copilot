from __future__ import annotations

import sys
from pathlib import Path


_APPLICATION_NAME = "AI Meeting Copilot"


class ModelPathError(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def application_support_root() -> Path:
    return Path.home() / "Library" / "Application Support" / _APPLICATION_NAME


def default_model_root() -> Path:
    return application_support_root() / "models"


def bundled_resource_path(name: str) -> Path:
    if not name or Path(name).name != name:
        raise ModelPathError("bundled_resource_invalid")
    frozen_root = getattr(sys, "_MEIPASS", None)
    if isinstance(frozen_root, str) and frozen_root:
        return Path(frozen_root) / name
    project_root = Path(__file__).resolve().parents[4]
    if name == "runtime-profile.json":
        return project_root / "config" / name
    return project_root / "packaging" / name


def bundled_runtime_root() -> Path:
    root = bundled_resource_path("runtime")
    try:
        resolved = root.resolve(strict=True)
    except OSError as error:
        raise ModelPathError("bundled_runtime_unavailable") from error
    if not resolved.is_dir() or root.is_symlink():
        raise ModelPathError("bundled_runtime_unavailable")
    return resolved


def require_application_support_model_root(
    path: Path,
    *,
    allowed_root: Path | None = None,
    create: bool = False,
) -> Path:
    root = (allowed_root or application_support_root()).expanduser()
    candidate = Path(path).expanduser()
    try:
        if create:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
        resolved_root = root.resolve(strict=True)
        resolved = candidate.resolve(strict=False)
        resolved.relative_to(resolved_root)
        if create:
            candidate.mkdir(mode=0o700, parents=True, exist_ok=True)
            resolved = candidate.resolve(strict=True)
            resolved.relative_to(resolved_root)
        elif not resolved.is_dir():
            raise OSError("model root is unavailable")
    except (OSError, ValueError) as error:
        raise ModelPathError("model_root_outside_application_support") from error
    if create:
        resolved.chmod(0o700)
    return resolved


__all__ = [
    "ModelPathError",
    "application_support_root",
    "bundled_resource_path",
    "bundled_runtime_root",
    "default_model_root",
    "require_application_support_model_root",
]
