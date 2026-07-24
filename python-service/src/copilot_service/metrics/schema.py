from __future__ import annotations

import re
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


Identifier = Annotated[str, Field(min_length=1, max_length=256)]
NonNegativeInt = Annotated[int, Field(ge=0, strict=True)]
Duration = Annotated[float, Field(ge=0, allow_inf_nan=False, strict=True)]
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+\-]*")
_NORMALIZED_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")


class MetricRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    correlation_id: Identifier | None = None
    request_id: Identifier | None = None
    provider_id: Identifier | None = None
    model_id: Identifier | None = None
    stage: Identifier
    monotonic_ns: NonNegativeInt | None = None
    started_monotonic_ns: NonNegativeInt | None = None
    ended_monotonic_ns: NonNegativeInt | None = None
    duration_ms: Duration | None = None
    item_count: NonNegativeInt | None = None
    input_count: NonNegativeInt | None = None
    output_count: NonNegativeInt | None = None
    retry_count: NonNegativeInt | None = None
    status: Identifier
    error_code: Identifier | None = None
    degraded: bool = False

    @field_validator("correlation_id", "request_id", "provider_id", "model_id")
    @classmethod
    def validate_identifier(cls, value: str | None) -> str | None:
        if value is not None and not _IDENTIFIER.fullmatch(value):
            raise ValueError("metric identifier is not normalized")
        return value

    @field_validator("stage", "status", "error_code")
    @classmethod
    def validate_code(cls, value: str | None) -> str | None:
        if value is not None and not _NORMALIZED_CODE.fullmatch(value):
            raise ValueError("metric code is not normalized")
        return value

    @model_validator(mode="after")
    def validate_timestamps(self) -> MetricRecord:
        if (
            self.started_monotonic_ns is not None
            and self.ended_monotonic_ns is not None
            and self.started_monotonic_ns > self.ended_monotonic_ns
        ):
            raise ValueError("metric monotonic interval is reversed")
        return self
