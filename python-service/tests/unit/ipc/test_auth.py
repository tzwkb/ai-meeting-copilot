import os

import pytest

from copilot_service.ipc.auth import (
    Handshake,
    SessionTokenError,
    authorize,
    take_session_token_from_environment,
)


def test_authorize_requires_all_three_credentials() -> None:
    valid = Handshake("Bearer secret", "copilot://native", "ai-meeting-copilot.v1")
    assert authorize(valid, expected_token="secret")
    assert not authorize(valid._replace(authorization="Bearer wrong"), expected_token="secret")
    assert not authorize(valid._replace(origin="https://localhost"), expected_token="secret")
    assert not authorize(valid._replace(subprotocol="v0"), expected_token="secret")


@pytest.mark.parametrize(
    "authorization",
    [None, "secret", "bearer secret", "Bearer", "Bearer ", "Bearer  secret", "Bearer secret "],
)
def test_authorize_rejects_noncanonical_bearer_values(
    authorization: str | None,
) -> None:
    assert not authorize(
        Handshake(authorization, "copilot://native", "ai-meeting-copilot.v1"),
        expected_token="secret",
    )


def test_session_token_is_taken_only_from_environment_and_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AI_MEETING_COPILOT_SESSION_TOKEN", "ephemeral-token")

    assert take_session_token_from_environment() == "ephemeral-token"
    assert "AI_MEETING_COPILOT_SESSION_TOKEN" not in os.environ
    with pytest.raises(SessionTokenError):
        take_session_token_from_environment()
