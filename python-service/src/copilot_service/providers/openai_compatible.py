from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

import httpx

from copilot_service.providers.protocols import CancellationToken


class CredentialReader(Protocol):
    def get(self, provider_id: str) -> str | None: ...


@dataclass(frozen=True, slots=True)
class OpenAICompatibleConfig:
    provider_id: str
    base_url: str
    model_id: str
    credential_reference_id: str
    connect_timeout_seconds: float = 0.5
    total_timeout_seconds: float = 3.0
    max_output_tokens: int = 160
    thinking_mode: Literal["provider_default", "enabled", "disabled"] = "provider_default"

    def __post_init__(self) -> None:
        parsed = urlsplit(self.base_url)
        loopback = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
        if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
            raise ValueError("LLM base URL must use HTTPS except loopback development")
        if parsed.query or parsed.fragment or not parsed.netloc:
            raise ValueError("LLM base URL must be an absolute service root")
        if not self.provider_id or not self.model_id or not self.credential_reference_id:
            raise ValueError("LLM provider configuration is incomplete")
        if (
            self.connect_timeout_seconds <= 0
            or self.total_timeout_seconds <= 0
            or self.total_timeout_seconds < self.connect_timeout_seconds
            or self.max_output_tokens <= 0
        ):
            raise ValueError("LLM timeout or output limits are invalid")
        if self.thinking_mode not in {"provider_default", "enabled", "disabled"}:
            raise ValueError("LLM thinking mode is invalid")

    @property
    def endpoint(self) -> str:
        return f"{self.base_url.rstrip('/')}/chat/completions"


class ProviderStreamError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class OpenAICompatibleProvider:
    def __init__(
        self,
        config: OpenAICompatibleConfig,
        credentials: CredentialReader,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        self._credentials = credentials
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(
                config.total_timeout_seconds,
                connect=config.connect_timeout_seconds,
            ),
            limits=httpx.Limits(max_connections=2, max_keepalive_connections=1),
        )
        self._closed = False

    async def stream_answer(
        self,
        messages: Sequence[Mapping[str, str]],
        cancellation: CancellationToken,
    ) -> AsyncIterator[str]:
        if self._closed:
            raise RuntimeError("LLM provider is closed")
        api_key = self._credentials.get(self.config.credential_reference_id)
        if not api_key:
            raise ProviderStreamError("credential_unavailable")
        payload = {
            "model": self.config.model_id,
            "messages": [dict(message) for message in messages],
            "stream": True,
            "max_tokens": self.config.max_output_tokens,
        }
        if self.config.thinking_mode != "provider_default":
            payload["thinking"] = {"type": self.config.thinking_mode}
        try:
            async with self._client.stream(
                "POST",
                self.config.endpoint,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Accept": "text/event-stream",
                    "Content-Type": "application/json",
                },
                json=payload,
            ) as response:
                if response.status_code >= 400:
                    raise ProviderStreamError(f"http_{response.status_code}")
                async for line in response.aiter_lines():
                    if _is_cancelled(cancellation):
                        return
                    if not line or line.startswith(":"):
                        continue
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        return
                    content, finish_reason = _decode_event(data)
                    if content:
                        yield content
                    if finish_reason == "length":
                        raise ProviderStreamError("output_truncated")
                    if finish_reason == "stop":
                        return
        except ProviderStreamError:
            raise
        except httpx.TimeoutException as error:
            raise ProviderStreamError("timeout") from error
        except httpx.HTTPError as error:
            raise ProviderStreamError("network_error") from error

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._owns_client:
            await self._client.aclose()


def _decode_event(value: str) -> tuple[str, str | None]:
    try:
        payload: Any = json.loads(value)
        choices = payload["choices"]
        choice = choices[0]
        delta = choice["delta"]
        content = delta.get("content", "")
        finish_reason = choice.get("finish_reason")
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as error:
        raise ProviderStreamError("invalid_sse") from error
    if content is None:
        content = ""
    if not isinstance(content, str) or (
        finish_reason is not None and not isinstance(finish_reason, str)
    ):
        raise ProviderStreamError("invalid_sse")
    return content, finish_reason


def _is_cancelled(value: object) -> bool:
    attribute = getattr(value, "cancelled", False)
    if callable(attribute):
        attribute = attribute()
    return bool(attribute)


__all__ = [
    "OpenAICompatibleConfig",
    "OpenAICompatibleProvider",
    "ProviderStreamError",
]
