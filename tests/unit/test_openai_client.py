from collections.abc import Callable
from typing import Any

import httpx
import pytest
from openai import (
    APIStatusError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    InternalServerError,
    NotFoundError,
    OpenAIError,
    RateLimitError,
)
from pydantic import BaseModel

from bqscraper.health import openai_client
from bqscraper.health.llm import LlmClientError


def _status_error(
    error_type: type[APIStatusError], status: int, code: str | None
) -> APIStatusError:
    request = httpx.Request("POST", "https://api.openai.com/v1/responses")
    body = {"message": "private provider response", "code": code}
    return error_type(
        "private provider response",
        response=httpx.Response(status, request=request),
        body=body,
    )


def test_openai_adapter_disables_response_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    request: dict[str, object] = {}
    response = object()

    class _Responses:
        def parse(self, **kwargs: object) -> object:
            request.update(kwargs)
            return response

    class _FakeOpenAI:
        def __init__(self, *, max_retries: int) -> None:
            assert max_retries == 0
            self.responses = _Responses()

        def close(self) -> None:
            pass

    class _Output(BaseModel):
        value: str

    monkeypatch.setattr(openai_client, "OpenAI", _FakeOpenAI)

    with openai_client.create_openai_client() as client:
        result = client.responses.parse(
            model="test-model",
            input=({"role": "user", "content": "test"},),
            text_format=_Output,
            max_output_tokens=10,
            timeout=1,
        )

    assert result is response
    assert request["store"] is False


@pytest.mark.parametrize(
    ("failure", "expected_reason"),
    [
        (lambda: APITimeoutError(request=object()), "provider_timeout"),
        (lambda: OpenAIError("private provider response"), "provider_request_failed"),
        (lambda: _status_error(AuthenticationError, 401, None), "provider_auth_failed"),
        (lambda: _status_error(NotFoundError, 404, None), "provider_model_not_found"),
        (
            lambda: _status_error(RateLimitError, 429, "insufficient_quota"),
            "provider_quota_exceeded",
        ),
        (
            lambda: _status_error(BadRequestError, 400, "unsupported_parameter"),
            "provider_bad_request_unsupported_parameter",
        ),
        (lambda: _status_error(BadRequestError, 400, "bad code!"), "provider_bad_request"),
        (lambda: _status_error(InternalServerError, 503, None), "provider_http_503"),
    ],
)
def test_openai_adapter_disables_retries_and_sanitizes_provider_errors(
    monkeypatch: pytest.MonkeyPatch,
    failure: Callable[[], OpenAIError],
    expected_reason: str,
) -> None:
    constructor_args: list[int] = []

    class _Responses:
        def parse(self, **kwargs: Any) -> None:
            raise failure()

    class _FakeOpenAI:
        def __init__(self, *, max_retries: int) -> None:
            constructor_args.append(max_retries)
            self.responses = _Responses()

        def close(self) -> None:
            pass

    class _Output(BaseModel):
        value: str

    monkeypatch.setattr(openai_client, "OpenAI", _FakeOpenAI)
    client = openai_client.create_openai_client()

    with pytest.raises(LlmClientError) as exc_info:
        client.responses.parse(
            model="test-model",
            input=({"role": "user", "content": "test"},),
            text_format=_Output,
            max_output_tokens=10,
            timeout=1,
        )

    assert constructor_args == [0]
    assert exc_info.value.reason_code == expected_reason
    assert "private provider response" not in str(exc_info.value)
