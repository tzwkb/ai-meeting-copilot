from __future__ import annotations

import json

import httpx
import pytest

from copilot_service.providers.openai_compatible import (
    OpenAICompatibleConfig,
    OpenAICompatibleProvider,
    ProviderStreamError,
)
from copilot_service.runtime_factory import _first_draft_thinking_mode


class Credentials:
    def __init__(self, value: str | None = "test-secret") -> None:
        self.value = value

    def get(self, _provider_id: str) -> str | None:
        return self.value


class Cancellation:
    cancelled = False


def provider_for(response: httpx.Response) -> OpenAICompatibleProvider:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer test-secret"
        payload = json.loads(request.content)
        assert set(payload) == {"model", "messages", "stream", "max_tokens"}
        assert payload["max_tokens"] == 320
        return response

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OpenAICompatibleProvider(
        OpenAICompatibleConfig(
            provider_id="deepseek",
            base_url="https://api.deepseek.com",
            model_id="deepseek-v4-flash",
            credential_reference_id="deepseek",
        ),
        Credentials(),
        client=client,
    )


@pytest.mark.asyncio
async def test_provider_streams_openai_compatible_sse_without_conversation_state() -> None:
    body = (
        'data: {"choices":[{"delta":{"content":"Ship"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":" Thursday."}}]}\n\n'
        "data: [DONE]\n\n"
    )
    provider = provider_for(
        httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)
    )
    chunks = [
        chunk
        async for chunk in provider.stream_answer(
            ({"role": "user", "content": "When?"},), Cancellation()
        )
    ]
    assert chunks == ["Ship", " Thursday."]


@pytest.mark.asyncio
async def test_provider_reports_output_truncated_when_finish_reason_is_length() -> None:
    body = (
        'data: {"choices":[{"delta":{"content":"Ship Thursday."},'
        '"finish_reason":null}]}\n\n'
        'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\n'
        "data: [DONE]\n\n"
    )
    provider = provider_for(
        httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)
    )

    with pytest.raises(ProviderStreamError) as captured:
        _ = [
            chunk
            async for chunk in provider.stream_answer(
                ({"role": "user", "content": "When?"},), Cancellation()
            )
        ]

    assert captured.value.code == "output_truncated"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "terminal_event",
    (
        'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
        "data: [DONE]\n\n",
    ),
)
async def test_provider_accepts_clean_stream_completion(terminal_event: str) -> None:
    body = (
        'data: {"choices":[{"delta":{"content":"Ship Thursday."},'
        '"finish_reason":null}]}\n\n'
        + terminal_event
    )
    provider = provider_for(
        httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)
    )

    chunks = [
        chunk
        async for chunk in provider.stream_answer(
            ({"role": "user", "content": "When?"},), Cancellation()
        )
    ]

    assert chunks == ["Ship Thursday."]


@pytest.mark.asyncio
async def test_provider_can_explicitly_disable_deepseek_thinking() -> None:
    observed: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        observed.update(json.loads(request.content))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content="data: [DONE]\n\n",
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OpenAICompatibleProvider(
        OpenAICompatibleConfig(
            provider_id="deepseek",
            base_url="https://api.deepseek.com",
            model_id="deepseek-v4-flash",
            credential_reference_id="deepseek",
            thinking_mode="disabled",
        ),
        Credentials(),
        client=client,
    )

    assert [
        chunk
        async for chunk in provider.stream_answer(
            ({"role": "user", "content": "When?"},), Cancellation()
        )
    ] == []
    assert observed["thinking"] == {"type": "disabled"}


@pytest.mark.parametrize(
    ("provider_id", "model_id", "expected"),
    [
        ("deepseek", "deepseek-v4-flash", "disabled"),
        ("DEEPSEEK", "deepseek-v4-pro", "disabled"),
        ("deepseek", "DEEPSEEK-V4-FLASH", "provider_default"),
        ("deepseek", "deepseek-chat", "provider_default"),
        ("compatible", "deepseek-v4-flash", "provider_default"),
    ],
)
def test_first_draft_thinking_mode_is_deepseek_v4_specific(
    provider_id: str,
    model_id: str,
    expected: str,
) -> None:
    assert _first_draft_thinking_mode(provider_id, model_id) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "code"),
    [
        (httpx.Response(429), "http_429"),
        (
            httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content="data: not-json\n\n",
            ),
            "invalid_sse",
        ),
    ],
)
async def test_provider_reports_content_free_failure_code(
    response: httpx.Response, code: str
) -> None:
    provider = provider_for(response)
    with pytest.raises(ProviderStreamError) as captured:
        _ = [
            chunk
            async for chunk in provider.stream_answer(
                ({"role": "user", "content": "secret prompt"},), Cancellation()
            )
        ]
    assert captured.value.code == code
    assert "secret prompt" not in str(captured.value)


def test_provider_rejects_plain_http_outside_loopback() -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        OpenAICompatibleConfig(
            provider_id="deepseek",
            base_url="http://api.deepseek.com",
            model_id="deepseek-v4-flash",
            credential_reference_id="deepseek",
        )


def test_provider_rejects_unknown_thinking_mode() -> None:
    with pytest.raises(ValueError, match="thinking"):
        OpenAICompatibleConfig(
            provider_id="deepseek",
            base_url="https://api.deepseek.com",
            model_id="deepseek-v4-flash",
            credential_reference_id="deepseek",
            thinking_mode="fast",
        )
