from __future__ import annotations

import json
import re
import struct
import threading
from collections.abc import Mapping
from typing import BinaryIO


MAX_CREDENTIAL_ENVELOPE_BYTES = 16 * 1024
_LENGTH = struct.Struct(">I")
_FIELDS = {"provider_id", "api_key"}
_PROVIDER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+\-]{0,255}")


class CredentialEnvelopeError(ValueError):
    def __init__(self) -> None:
        super().__init__("credential_envelope_invalid")


class CredentialVault:
    __slots__ = ("_credentials", "_lock")

    def __init__(self) -> None:
        self._credentials: dict[str, str] = {}
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return "CredentialVault(<redacted>)"

    def install(self, provider_id: str, api_key: str) -> None:
        if not provider_id or not api_key:
            raise CredentialEnvelopeError
        with self._lock:
            self._credentials.clear()
            self._credentials[provider_id] = api_key

    def get(self, provider_id: str) -> str | None:
        with self._lock:
            return self._credentials.get(provider_id)

    def clear(self) -> None:
        with self._lock:
            self._credentials.clear()

    @property
    def provider_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._credentials)


def _read_exact(stream: BinaryIO, size: int) -> bytearray:
    value = bytearray(size)
    offset = 0
    while offset < size:
        block = stream.read(size - offset)
        if not block:
            raise CredentialEnvelopeError
        value[offset : offset + len(block)] = block
        offset += len(block)
    return value


def _wipe(value: bytearray) -> None:
    value[:] = b"\x00" * len(value)


def _validate_payload(value: object) -> Mapping[str, str]:
    if not isinstance(value, dict) or set(value) != _FIELDS:
        raise CredentialEnvelopeError
    provider_id = value.get("provider_id")
    api_key = value.get("api_key")
    if (
        not isinstance(provider_id, str)
        or _PROVIDER_ID.fullmatch(provider_id) is None
        or not isinstance(api_key, str)
        or not api_key
        or len(api_key) > MAX_CREDENTIAL_ENVELOPE_BYTES
    ):
        raise CredentialEnvelopeError
    return {"provider_id": provider_id, "api_key": api_key}


def _closed_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise CredentialEnvelopeError
        value[key] = item
    return value


def read_credential_envelope(stream: BinaryIO, vault: CredentialVault) -> bool:
    length_buffer = bytearray()
    payload_buffer = bytearray()
    try:
        length_buffer = _read_exact(stream, _LENGTH.size)
        (length,) = _LENGTH.unpack(length_buffer)
        if length == 0:
            vault.clear()
            return False
        if length > MAX_CREDENTIAL_ENVELOPE_BYTES:
            raise CredentialEnvelopeError
        payload_buffer = _read_exact(stream, length)
        try:
            decoded = payload_buffer.decode("utf-8", errors="strict")
            loaded = json.loads(decoded, object_pairs_hook=_closed_object)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise CredentialEnvelopeError from error
        payload = _validate_payload(loaded)
        vault.install(payload["provider_id"], payload["api_key"])
        return True
    except (OSError, ValueError, TypeError, struct.error) as error:
        vault.clear()
        if isinstance(error, CredentialEnvelopeError):
            raise
        raise CredentialEnvelopeError from error
    finally:
        _wipe(length_buffer)
        _wipe(payload_buffer)
        try:
            stream.close()
        except OSError:
            pass


__all__ = [
    "CredentialEnvelopeError",
    "CredentialVault",
    "MAX_CREDENTIAL_ENVELOPE_BYTES",
    "read_credential_envelope",
]
