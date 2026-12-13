"""OpenAI Responses API adapter for the bounded LLM audit."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import cast

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    NotFoundError,
    OpenAI,
    OpenAIError,
    PermissionDeniedError,
    RateLimitError,
)
from openai.types.responses.response_create_params import ResponseInputParam
from pydantic import BaseModel

from bqscraper.health.llm import LlmClientError, _Response, _ResponsesAPI


class _OpenAIResponses(_ResponsesAPI):
    def __init__(self, client: OpenAI) -> None:
        self._client = client

    def parse(
        self,
        *,
        model: str,
        input: Sequence[Mapping[str, str]],
        text_format: type[BaseModel],
        max_output_tokens: int,
        timeout: float,
    ) -> _Response:
        try:
            response = self._client.responses.parse(
                model=model,
                input=cast(ResponseInputParam, [dict(message) for message in input]),
                text_format=text_format,
                max_output_tokens=max_output_tokens,
                timeout=timeout,
                store=False,
            )
        except APITimeoutError as exc:
            raise LlmClientError("provider_timeout") from exc
        except OpenAIError as exc:
            raise LlmClientError(_reason_code(exc)) from exc
        return response


def _reason_code(exc: OpenAIError) -> str:
    """Map an SDK error to a coarse category; never include provider message text."""
    if isinstance(exc, APIConnectionError):
        return "provider_connection_failed"
    if isinstance(exc, AuthenticationError):
        return "provider_auth_failed"
    if isinstance(exc, PermissionDeniedError):
        return "provider_permission_denied"
    if isinstance(exc, NotFoundError):
        return "provider_model_not_found"
    if isinstance(exc, RateLimitError):
        if exc.code == "insufficient_quota":
            return "provider_quota_exceeded"
        return "provider_rate_limited"
    if isinstance(exc, BadRequestError):
        code = exc.code if isinstance(exc.code, str) else None
        if code and code.isascii() and code.replace("_", "").isalnum() and len(code) <= 40:
            return f"provider_bad_request_{code}"
        return "provider_bad_request"
    if isinstance(exc, APIStatusError):
        return f"provider_http_{exc.status_code}"
    return "provider_request_failed"


class OpenAIClientAdapter:
    def __init__(self, client: OpenAI) -> None:
        self.responses: _ResponsesAPI = _OpenAIResponses(client)
        self._client = client

    def __enter__(self) -> OpenAIClientAdapter:
        return self

    def __exit__(self, *_: object) -> None:
        self._client.close()


def create_openai_client() -> OpenAIClientAdapter:
    return OpenAIClientAdapter(OpenAI(max_retries=0))
