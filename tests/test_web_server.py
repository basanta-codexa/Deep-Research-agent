from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from research_agent.config import Settings
from research_agent.evidence import EvidenceStore
from research_agent.pipeline import PipelineResult
from research_agent.tracing import Tracer
from research_agent.writer import Report
from web.server import build_pipeline, create_app

TEXT = "The GIL prevents multiple threads from executing Python bytecodes at once."
QUOTE = "prevents multiple threads from executing Python bytecodes"
TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture(autouse=True)
def web_env(monkeypatch):
    monkeypatch.setenv("RA_WEB_TOKEN", TOKEN)
    monkeypatch.setenv("RA_WEB_RATE_LIMIT", "100")
    monkeypatch.setenv("RA_WEB_RATE_WINDOW_S", "60")
    monkeypatch.setenv("RA_WEB_MAX_CONCURRENCY", "2")


class FakePipeline:
    client = SimpleNamespace(name="fake", model="fake-1")
    judge_client = SimpleNamespace(model="fake-judge")

    async def run(self, question: str, *, tracer: Tracer | None = None, **_: Any):
        assert tracer is not None
        with tracer.activate():
            with tracer.span("pipeline", kind="pipeline"):
                with tracer.span("plan", kind="stage") as item:
                    item.attributes["questions"] = [{"question": "What is the GIL?"}]
        store = EvidenceStore()
        store.register_source("https://example.com/gil", TEXT, "Example")
        found = store.add(claim="Only one thread runs bytecode.", quote=QUOTE, url="https://example.com/gil")
        body = f"Bytecode is serialized [{found.id}]."
        report = Report(markdown=f"# GIL\n\n{body}", body=body, cited_ids=[found.id], word_count=4)
        return PipelineResult(question=question, store=store, report=report, trace=tracer)


def test_index_and_config():
    with TestClient(create_app(FakePipeline())) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert "Ask a question" in page.text
        assert client.get("/static/styles.css").status_code == 200

        config = client.get("/api/config").json()
        assert config["model"] == "fake-1"
        assert config["judge_model"] == "fake-judge"
        assert config["max_seconds"] > 0


def test_timeout_is_configurable(monkeypatch):
    monkeypatch.setenv("RA_WEB_TIMEOUT", "900")
    with TestClient(create_app(FakePipeline())) as client:
        assert client.get("/api/config").json()["max_seconds"] == 900.0


def test_question_validation():
    with TestClient(create_app(FakePipeline())) as client:
        too_short = client.post(
            "/api/research", json={"question": "hi"}, headers=AUTH
        )
        assert too_short.status_code == 422
        too_long = client.post(
            "/api/research", json={"question": "x" * 600}, headers=AUTH
        )
        assert too_long.status_code == 422


def test_research_streams_sse():
    with TestClient(create_app(FakePipeline())) as client:
        with client.stream(
            "POST",
            "/api/research",
            json={"question": "What is the GIL?"},
            headers=AUTH,
        ) as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            body = "".join(response.iter_text())
        assert client.app.state.gate.active == 0

    assert "event: start" in body
    assert "event: span" in body
    assert "event: report" in body
    assert "event: done" in body


def test_research_fails_closed_without_configured_token(monkeypatch):
    monkeypatch.setenv("RA_WEB_TOKEN", "")
    with TestClient(create_app(FakePipeline())) as client:
        response = client.post(
            "/api/research",
            json={"question": "What is the GIL?"},
            headers={"Authorization": "Bearer anything"},
        )
    assert response.status_code == 503
    assert "RA_WEB_TOKEN" in response.json()["detail"]


def test_research_rejects_missing_and_invalid_tokens():
    with TestClient(create_app(FakePipeline())) as client:
        missing = client.post(
            "/api/research", json={"question": "What is the GIL?"}
        )
        invalid = client.post(
            "/api/research",
            json={"question": "What is the GIL?"},
            headers={"Authorization": "Bearer wrong-token"},
        )
    assert missing.status_code == 401
    assert missing.headers["www-authenticate"] == "Bearer"
    assert invalid.status_code == 401


def test_rate_limit_rejects_after_limit(monkeypatch):
    monkeypatch.setenv("RA_WEB_RATE_LIMIT", "2")
    with TestClient(create_app(FakePipeline())) as client:
        for _ in range(2):
            response = client.post(
                "/api/research",
                json={"question": "What is the GIL?"},
                headers=AUTH,
            )
            assert response.status_code == 200
        blocked = client.post(
            "/api/research",
            json={"question": "What is the GIL?"},
            headers=AUTH,
        )
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) >= 1


def test_busy_server_rejects_extra_run_with_429(monkeypatch):
    monkeypatch.setenv("RA_WEB_MAX_CONCURRENCY", "1")
    with TestClient(create_app(FakePipeline())) as client:
        release = client.app.state.gate.try_acquire()
        assert release is not None
        try:
            busy = client.post(
                "/api/research",
                json={"question": "What is the GIL?"},
                headers=AUTH,
            )
        finally:
            release()
    assert busy.status_code == 429
    assert "capacity" in busy.json()["detail"]


def test_build_pipeline_wires_spending_limits():
    pipeline = build_pipeline(
        Settings(provider="ollama", model="qwen3.5:4b"),
        max_tokens=1234,
        max_cost_usd=2.5,
    )
    assert pipeline.config.max_tokens == 1234
    assert pipeline.config.max_cost_usd == 2.5
