from __future__ import annotations

import hmac
import os
from typing import NamedTuple


EXPECTED_ORIGIN = "copilot://native"
EXPECTED_SUBPROTOCOL = "ai-meeting-copilot.v1"
SESSION_TOKEN_ENVIRONMENT_VARIABLE = "AI_MEETING_COPILOT_SESSION_TOKEN"


class Handshake(NamedTuple):
    authorization: str | None
    origin: str | None
    subprotocol: str | None


class SessionTokenError(RuntimeError):
    pass


def authorize(handshake: Handshake, *, expected_token: str) -> bool:
    if not expected_token:
        return False
    if handshake.origin != EXPECTED_ORIGIN or handshake.subprotocol != EXPECTED_SUBPROTOCOL:
        return False
    authorization = handshake.authorization
    if authorization is None or not authorization.startswith("Bearer "):
        return False
    supplied = authorization.removeprefix("Bearer ")
    if not supplied or supplied != supplied.strip():
        return False
    return hmac.compare_digest(supplied.encode("utf-8"), expected_token.encode("utf-8"))


def take_session_token_from_environment() -> str:
    token = os.environ.pop(SESSION_TOKEN_ENVIRONMENT_VARIABLE, "")
    if not token or token != token.strip():
        raise SessionTokenError("session_token_unavailable")
    return token


__all__ = [
    "EXPECTED_ORIGIN",
    "EXPECTED_SUBPROTOCOL",
    "Handshake",
    "SESSION_TOKEN_ENVIRONMENT_VARIABLE",
    "SessionTokenError",
    "authorize",
    "take_session_token_from_environment",
]
