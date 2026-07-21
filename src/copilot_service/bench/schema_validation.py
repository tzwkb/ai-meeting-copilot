import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

_PROJECT_ROOT = Path(__file__).resolve().parents[3]


class SchemaValidationError(ValueError):
    pass


@lru_cache(maxsize=None)
def _load_schema(relative_path: str) -> dict[str, Any]:
    path = _PROJECT_ROOT / relative_path
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise SchemaValidationError(f"cannot load schema {relative_path}: {error}") from error
    if not isinstance(value, dict):
        raise SchemaValidationError(f"schema is not an object: {relative_path}")
    Draft202012Validator.check_schema(value)
    return value


def validate_json_schema(value: object, relative_path: str, label: str) -> None:
    validator = Draft202012Validator(
        _load_schema(relative_path), format_checker=FormatChecker()
    )
    errors = list(validator.iter_errors(value))
    if not errors:
        return
    error = min(errors, key=lambda item: tuple(str(part) for part in item.absolute_path))
    location = ".".join(str(part) for part in error.absolute_path) or "<root>"
    raise SchemaValidationError(f"{label} schema violation at {location}: {error.message}")


def validate_benchmark_document(name: str, value: object) -> None:
    validate_json_schema(value, f"benchmarks/schemas/{name}.schema.json", name)


def validate_config_document(name: str, value: object) -> None:
    validate_json_schema(value, f"config/{name}.schema.json", name)
