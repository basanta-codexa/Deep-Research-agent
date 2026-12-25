from __future__ import annotations

import asyncio

import pytest

from research_agent.llm import LLMError, Message, OllamaClient, OpenAICompatClient
from research_agent.redaction import redact_text


def _reply() -> dict:
    return {
        "choices": [
            {
                "message": {"content": "ok"},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 1,
            "completion_tokens": 1,
            "total_tokens": 2,
        },
    }


def test_openrouter_reasoning_effort_uses_nested_reasoning_object(monkeypatch):
    captured: dict = {}

    async def fake_post(http, path, payload, *, max_retries, headers=None):
        captured.update(payload)
        return _reply()

    monkeypatch.setattr(
        "research_agent.llm.openai_compat.post_json", fake_post
    )
    client = OpenAICompatClient(
        model="openai/gpt-oss-20b",
        base_url="https://openrouter.ai/api/v1",
        api_key="test-key",
        name="openrouter",
    )

    async def call():
        try:
            return await client.chat(
                [Message.user("hi")], reasoning_effort="low"
            )
        finally:
            await client.aclose()

    response = asyncio.run(call())

    assert response.message.content == "ok"
    assert captured["reasoning"] == {"effort": "low"}
    assert "reasoning_effort" not in captured


def test_openai_reasoning_effort_uses_top_level_field(monkeypatch):
    captured: dict = {}

    async def fake_post(http, path, payload, *, max_retries, headers=None):
        captured.update(payload)
        return _reply()

    monkeypatch.setattr(
        "research_agent.llm.openai_compat.post_json", fake_post
    )
    client = OpenAICompatClient(
        model="o3-mini",
        base_url="https://api.openai.com/v1",
        api_key="test-key",
        name="openai",
    )

    async def call():
        try:
            return await client.chat(
                [Message.user("hi")], reasoning_effort="low"
            )
        finally:
            await client.aclose()

    asyncio.run(call())

    assert captured["reasoning_effort"] == "low"
    assert "reasoning" not in captured


def test_non_reasoning_model_does_not_receive_an_unknown_parameter(monkeypatch):
    captured: dict = {}

    async def fake_post(http, path, payload, *, max_retries, headers=None):
        captured.update(payload)
        return _reply()

    monkeypatch.setattr(
        "research_agent.llm.openai_compat.post_json", fake_post
    )
    client = OpenAICompatClient(
        model="gpt-4.1-mini",
        base_url="https://api.openai.com/v1",
        api_key="test-key",
        name="openai",
    )

    async def call():
        try:
            return await client.chat(
                [Message.user("hi")], reasoning_effort="low"
            )
        finally:
            await client.aclose()

    asyncio.run(call())

    assert "reasoning_effort" not in captured
    assert "reasoning" not in captured


# --------------------------------------------------------------------------- #
# Error and secret handling at the adapter boundary
# --------------------------------------------------------------------------- #
def test_openai_client_registers_its_api_key_for_redaction():
    secret = "opaque-client-secret-918273"
    client = OpenAICompatClient(
        model="gpt-4.1-mini",
        base_url="https://api.openai.com/v1",
        api_key=secret,
        name="openai",
    )

    try:
        masked = redact_text(f"leaked value: {secret}")
    finally:
        asyncio.run(client.aclose())

    assert secret not in masked
    assert "*" * len(secret) in masked


def test_openai_unexpected_response_shape_is_redacted(monkeypatch):
    secret = "sk-llmshape123456"

    async def fake_post(http, path, payload, *, max_retries, headers=None):
        return {"error": f"provider failure Authorization: Bearer {secret}"}

    monkeypatch.setattr("research_agent.llm.openai_compat.post_json", fake_post)
    client = OpenAICompatClient(
        model="gpt-4.1-mini",
        base_url="https://api.openai.com/v1",
        api_key="sk-llmtest123456",
        name="openai",
    )

    async def call():
        try:
            with pytest.raises(LLMError) as caught:
                await client.chat([Message.user("hi")])
            return caught.value
        finally:
            await client.aclose()

    error = asyncio.run(call())
    assert secret not in str(error)
    assert "*" * len(secret) in str(error)


def test_openai_unparseable_tool_arguments_are_redacted(monkeypatch):
    secret = "sk-llmargs123456"

    async def fake_post(http, path, payload, *, max_retries, headers=None):
        return {
            "choices": [
                {
                    "message": {
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "function": {
                                    "name": "fetch_page",
                                    "arguments": (
                                        f'{{"Authorization": "Bearer {secret}"'
                                    ),
                                },
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {
                "prompt_tokens": 3,
                "completion_tokens": 2,
                "total_tokens": 5,
            },
        }

    monkeypatch.setattr("research_agent.llm.openai_compat.post_json", fake_post)
    client = OpenAICompatClient(
        model="gpt-4.1-mini",
        base_url="https://api.openai.com/v1",
        api_key="sk-llmtest123456",
        name="openai",
    )

    async def call():
        try:
            with pytest.raises(LLMError) as caught:
                await client.chat([Message.user("hi")])
            return caught.value
        finally:
            await client.aclose()

    error = asyncio.run(call())
    assert secret not in str(error)
    assert "*" * len(secret) in str(error)


def test_openai_compat_parses_and_echoes_tool_call_extra_content(monkeypatch):
    captured: dict = {}
    thought_signature = {"google": {"thought_signature": "opaque-sig-123"}}

    async def fake_post(http, path, payload, *, max_retries, headers=None):
        captured.update(payload)
        return {
            "choices": [
                {
                    "message": {
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_gemini_1",
                                "type": "function",
                                "extra_content": thought_signature,
                                "function": {
                                    "name": "ping",
                                    "arguments": '{"value": "hello"}',
                                },
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {
                "prompt_tokens": 3,
                "completion_tokens": 2,
                "total_tokens": 5,
            },
        }

    monkeypatch.setattr("research_agent.llm.openai_compat.post_json", fake_post)
    client = OpenAICompatClient(
        model="gemini-3.5-flash-lite",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        api_key="test-key",
        name="openai",
    )

    async def call():
        try:
            response = await client.chat([Message.user("call ping")])
            assert response.message.tool_calls[0].extra_content == thought_signature
            history = [
                Message.user("call ping"),
                response.message,
                Message.tool_result("call_gemini_1", "ping", "pong hello"),
            ]
            await client.chat(history)
        finally:
            await client.aclose()

    asyncio.run(call())

    wire_calls = captured["messages"][1]["tool_calls"]
    assert wire_calls[0]["extra_content"] == thought_signature
    assert captured["messages"][1]["tool_calls"][0]["function"] == {
        "name": "ping",
        "arguments": '{"value": "hello"}',
    }


def test_openai_compat_omits_extra_content_when_absent_or_invalid(monkeypatch):
    captured: dict = {}

    async def fake_post(http, path, payload, *, max_retries, headers=None):
        captured.update(payload)
        return _reply()

    monkeypatch.setattr("research_agent.llm.openai_compat.post_json", fake_post)
    client = OpenAICompatClient(
        model="gpt-4.1-mini",
        base_url="https://api.openai.com/v1",
        api_key="test-key",
        name="openai",
    )
    malformed = {
        "choices": [
            {
                "message": {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "function": {"name": "ping", "arguments": "{}"},
                            "extra_content": "not-a-dict",
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ]
    }

    async def call():
        try:
            parsed = client._parse(malformed, 1.0)
            assert parsed.message.tool_calls[0].extra_content is None
            await client.chat(
                [
                    Message.user("hi"),
                    parsed.message,
                    Message.tool_result("call_1", "ping", "pong"),
                ]
            )
        finally:
            await client.aclose()

    asyncio.run(call())

    wire_call = captured["messages"][1]["tool_calls"][0]
    assert "extra_content" not in wire_call


def test_create_client_uses_the_openai_compatible_adapter_for_gemini():
    from research_agent.config import Settings
    from research_agent.llm import create_client

    settings = Settings(
        provider="gemini",
        model="gemini-3.5-flash-lite",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        api_key="test-key",
        judge_model="gemini-3.5-flash-lite",
    )
    client = create_client(settings)

    try:
        assert isinstance(client, OpenAICompatClient)
        assert client.name == "gemini"
        assert client.model == "gemini-3.5-flash-lite"
        assert str(client._http.base_url).rstrip("/") == (
            "https://generativelanguage.googleapis.com/v1beta/openai"
        )
    finally:
        asyncio.run(client.aclose())


def test_create_client_requires_a_gemini_key():
    from research_agent.config import Settings
    from research_agent.llm import create_client

    settings = Settings(provider="gemini", api_key=None)
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        create_client(settings)


def test_ollama_unparseable_tool_arguments_are_redacted():
    secret = "sk-ollamaargs123456"
    client = OllamaClient(model="qwen3.5:4b")

    try:
        with pytest.raises(LLMError) as caught:
            client._parse(
                {
                    "message": {
                        "content": "",
                        "tool_calls": [
                            {
                                "function": {
                                    "name": "fetch_page",
                                    "arguments": (
                                        f'{{"Authorization": "Bearer {secret}"'
                                    ),
                                }
                            }
                        ],
                    }
                },
                1.0,
            )
    finally:
        asyncio.run(client.aclose())

    assert secret not in str(caught.value)
    assert "*" * len(secret) in str(caught.value)
