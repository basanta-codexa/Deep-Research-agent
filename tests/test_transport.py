from __future__ import annotations

import asyncio

import httpx
import pytest

from research_agent.llm import LLMError, PermanentLLMError
from research_agent.llm.transport import post_json


class FakeResponse:
    def __init__(self, status_code: int, text: str = "") -> None:
        self.status_code = status_code
        self.text = text
        self.headers: dict[str, str] = {}

    def json(self) -> dict:
        return {}


class JsonResponse(FakeResponse):
    def __init__(self, status_code: int, payload: object) -> None:
        super().__init__(status_code, "")
        self.payload = payload

    def json(self) -> dict:
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload  # type: ignore[return-value]


class FakeHttp:
    def __init__(self, response: FakeResponse) -> None:
        self.response = response

    async def post(self, *args, **kwargs) -> FakeResponse:
        return self.response


def test_exhausted_retries_keep_the_last_status_for_diagnosis():
    with pytest.raises(LLMError) as caught:
        asyncio.run(
            post_json(
                FakeHttp(FakeResponse(429, "free-models-per-day")),
                "/chat/completions",
                {},
                max_retries=0,
            )
        )

    assert "HTTP 429" in str(caught.value)
    assert "free-models-per-day" in str(caught.value)


def test_non_retryable_error_is_permanent():
    with pytest.raises(PermanentLLMError) as caught:
        asyncio.run(
            post_json(
                FakeHttp(FakeResponse(402, "insufficient credits")),
                "/chat/completions",
                {},
                max_retries=3,
            )
        )

    assert "HTTP 402" in str(caught.value)


def test_transient_error_body_is_redacted_when_retries_are_exhausted():
    secret = "sk-transportretry123456"
    with pytest.raises(LLMError) as caught:
        asyncio.run(
            post_json(
                FakeHttp(
                    FakeResponse(500, f"failed with Authorization: Bearer {secret}")
                ),
                "/chat/completions",
                {},
                max_retries=0,
            )
        )

    assert secret not in str(caught.value)
    assert "*" * len(secret) in str(caught.value)
    assert "HTTP 500" in str(caught.value)


def test_permanent_error_body_is_redacted():
    secret = "sk-transportperm123456"
    with pytest.raises(PermanentLLMError) as caught:
        asyncio.run(
            post_json(
                FakeHttp(FakeResponse(401, f"invalid api_key={secret}")),
                "/chat/completions",
                {},
                max_retries=0,
            )
        )

    assert secret not in str(caught.value)
    assert "*" * len(secret) in str(caught.value)


def test_invalid_json_error_is_redacted():
    secret = "sk-transportjson123456"
    response = JsonResponse(200, ValueError("not json"))
    response.text = f"not json Authorization: Bearer {secret}"
    with pytest.raises(PermanentLLMError) as caught:
        asyncio.run(
            post_json(
                FakeHttp(response),
                "/chat/completions",
                {},
                max_retries=0,
            )
        )

    assert secret not in str(caught.value)
    assert "*" * len(secret) in str(caught.value)


def test_provider_error_object_is_redacted():
    secret = "sk-transportbody123456"
    with pytest.raises(PermanentLLMError) as caught:
        asyncio.run(
            post_json(
                FakeHttp(
                    JsonResponse(
                        200,
                        {"error": {"message": f"upstream rejected Bearer {secret}"}},
                    )
                ),
                "/chat/completions",
                {},
                max_retries=0,
            )
        )

    assert secret not in str(caught.value)
    assert "*" * len(secret) in str(caught.value)


def test_transport_exception_message_is_redacted():
    secret = "sk-transportnet123456"

    class FailingHttp:
        async def post(self, *args, **kwargs):
            raise httpx.ConnectError(f"connect failed api_key={secret}")

    with pytest.raises(LLMError) as caught:
        asyncio.run(
            post_json(
                FailingHttp(),
                "/chat/completions",
                {},
                max_retries=0,
            )
        )

    assert secret not in str(caught.value)
    assert "*" * len(secret) in str(caught.value)
