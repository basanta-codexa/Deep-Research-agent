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
