import json
import math
from typing import Any


def ensure_finite_json(value: object, label: str = "JSON") -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{label} contains a non-finite number")
    if isinstance(value, dict):
        for child in value.values():
            ensure_finite_json(child, label)
    elif isinstance(value, (list, tuple)):
        for child in value:
            ensure_finite_json(child, label)


def strict_json_loads(value: str) -> Any:
    def reject_constant(constant: str) -> None:
        raise ValueError(f"JSON contains non-finite constant: {constant}")

    return json.loads(value, parse_constant=reject_constant)


def strict_json_dumps(value: object, *, indent: int | None = None) -> str:
    ensure_finite_json(value)
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        indent=indent,
        separators=None if indent is not None else (",", ":"),
        allow_nan=False,
    )
