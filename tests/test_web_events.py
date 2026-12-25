from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from research_agent.evidence import EvidenceStore
from research_agent.pipeline import PipelineResult
from research_agent.tracing import Tracer
from research_agent.writer import Problem, Report
from web.events import sse, span_payload, stream_run

URL = "https://example.com/gil"
TEXT = "The GIL prevents multiple threads from executing Python bytecodes at once."
QUOTE = "prevents multiple threads from executing Python bytecodes"


def make_result(question: str = "What is the GIL?") -> PipelineResult:
    store = EvidenceStore()
    store.register_source(URL, TEXT, "Example")
    item = store.add(claim="The GIL serializes bytecode.", quote=QUOTE, url=URL)
    assert item is not None
    item.support = "supported"
    item.trust = "community"
    body = f"Only one thread runs bytecode [{item.id}]."
    report = Report(
        markdown=f"# GIL\n\n{body}\n",
        body=body,
        cited_ids=[item.id],
        word_count=4,
    )
    return PipelineResult(question=question, store=store, report=report)


class FakePipeline:
    client = SimpleNamespace(name="fake", model="fake-1")
    judge_client = SimpleNamespace(model="fake-judge")

    def __init__(self, result: PipelineResult | None = None, delay: float = 0.0) -> None:
        self.result = result
        self.delay = delay

    async def run(self, question: str, *, tracer: Tracer | None = None, **_: Any):
        if self.delay:
            await asyncio.sleep(self.delay)
        assert tracer is not None
        with tracer.activate():
            with tracer.span("pipeline", kind="pipeline"):
                with tracer.span("plan", kind="stage") as item:
                    await asyncio.sleep(0)
                    item.attributes["questions"] = [{"question": "What is the GIL?"}]
        return self.result if self.result is not None else make_result(question)


async def collect(pipeline: FakePipeline, timeout: float = 5.0) -> list[str]:
    return [frame async for frame in stream_run(pipeline, "What is the GIL?", timeout=timeout)]


def parse(frames: list[str]) -> list[tuple[str, dict[str, Any] | None]]:
    events = []
    for frame in frames:
        event = "message"
        data = ""
        for line in frame.strip().split("\n"):
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data += line[5:].strip()
        events.append((event, json.loads(data) if data else None))
    return events


def test_sse_format():
    frame = sse({"type": "ping", "value": 1})
    assert frame.startswith("event: ping\n")
    assert frame.endswith("\n\n")
    assert json.loads(frame.split("data: ", 1)[1]) == {"type": "ping", "value": 1}


def test_span_payload_has_phase_and_safe_attributes():
    tracer = Tracer("test")
    with tracer.activate():
        with tracer.span("plan", kind="stage", note="x") as item:
            item.attributes["questions"] = [{"question": "q"}]
    start = span_payload(item, "start")
    end = span_payload(item, "end")
    assert start["phase"] == "start"
    assert start["duration_ms"] is None
    assert end["duration_ms"] is not None
    assert end["attributes"]["questions"] == [{"question": "q"}]


def test_stream_runs_start_to_done():
    frames = asyncio.run(collect(FakePipeline()))
    events = parse(frames)
    types = [event for event, _ in events]

    assert types[0] == "start"
    assert types[-1] == "done"
    assert events[-1][1] == {"type": "done", "ok": True}

    assert "span" in types
    spans = [payload for event, payload in events if event == "span"]
    assert any(payload["phase"] == "start" for payload in spans)
    plan_end = [p for p in spans if p["phase"] == "end" and p["attributes"].get("questions")]
    assert plan_end and plan_end[0]["attributes"]["questions"][0]["question"] == "What is the GIL?"

    report = next(payload for event, payload in events if event == "report")["data"]
    assert report["sources"][0]["passages"][0]["span"] is not None
    assert report["stats"]["cited_passages"] == 1


def test_run_logs_start_and_outcome(caplog):
    with caplog.at_level("INFO", logger="web.events"):
        asyncio.run(collect(FakePipeline()))

    messages = [record.getMessage() for record in caplog.records]
    assert any("run start" in message for message in messages)
    assert any("run report" in message for message in messages)


def test_result_with_error_sends_error_and_done():
    failed = PipelineResult(question="What is the GIL?", error="planner exploded")
    events = parse(asyncio.run(collect(FakePipeline(failed))))
    types = [event for event, _ in events]
    assert "error" in types
    assert events[-1][1] == {"type": "done", "ok": False}
    error = next(payload for event, payload in events if event == "error")
    assert "planner exploded" in error["message"]


def test_failed_report_does_not_publish_a_payload():
    result = make_result()
    assert result.report is not None
    result.report.errors.append(
        Problem("insufficient_sources", "report cites 1 distinct source; need 2")
    )
    events = parse(asyncio.run(collect(FakePipeline(result))))
    types = [event for event, _ in events]
    assert "report" not in types
    assert "error" in types
    error = next(payload for event, payload in events if event == "error")
    assert "insufficient_sources" in error["message"]
    assert events[-1][1] == {"type": "done", "ok": False}


def test_timeout_cancels_the_run():
    frames = asyncio.run(collect(FakePipeline(delay=5.0), timeout=0.05))
    events = parse(frames)
    error = next(payload for event, payload in events if event == "error")
    assert "cancelled" in error["message"]
    assert "trace" in error
    assert events[-1][1] == {"type": "done", "ok": False}


def test_runner_exception_becomes_an_error_event():
    class Exploding(FakePipeline):
        async def run(self, question: str, *, tracer: Tracer | None = None, **_: Any):
            raise RuntimeError("boom")

    events = parse(asyncio.run(collect(Exploding())))
    error = next(payload for event, payload in events if event == "error")
    assert "RuntimeError" in error["message"]
    assert events[-1][1]["ok"] is False


def test_listener_failure_does_not_break_the_run():
    def bad_listener(phase: str, item) -> None:
        raise RuntimeError("listener bug")

    tracer = Tracer("test", listeners=[bad_listener])
    with tracer.activate():
        with tracer.span("plan", kind="stage"):
            pass
    assert len(tracer.spans) == 1
    assert tracer.spans[0].status == "ok"


@pytest.mark.parametrize("phase", ["start", "end"])
def test_span_payload_keeps_tool_args(phase: str):
    tracer = Tracer("test")
    with tracer.activate():
        with tracer.span("read_source", kind="tool", args='{"query": "gil"}'):
            pass
    payload = span_payload(tracer.spans[0], phase)
    assert json.loads(payload["attributes"]["args"])["query"] == "gil"


# --------------------------------------------------------------------------- #
# Phase 1 redaction and wire safety
# --------------------------------------------------------------------------- #
def test_sse_redacts_secrets_in_the_payload():
    secret = "sk-eventssse123456"
    frame = sse(
        {
            "type": "error",
            "message": f"Authorization: Bearer {secret}",
            "payload": {"api_key": secret, "nested": [f"token={secret}"]},
        }
    )

    assert secret not in frame
    assert "*" * len(secret) in frame
    assert frame.startswith("event: error\n")


def test_span_payload_redacts_name_model_error_and_attributes():
    secret = "sk-eventsspan123456"
    tracer = Tracer("test")
    with tracer.activate():
        with tracer.span(
            f"tool {secret}",
            kind="tool",
            model=f"model {secret}",
            args=f'{{"api_key": "{secret}"}}',
        ) as item:
            item.attributes["authorization"] = f"Bearer {secret}"
            item.attributes["nested"] = {"token": secret}

    item.error = f"RuntimeError: api_key={secret}"
    start = span_payload(item, "start")
    end = span_payload(item, "end")
    rendered = json.dumps([start, end])

    assert secret not in rendered
    assert "*" * len(secret) in rendered
    assert start["name"].startswith("tool ")
    assert end["error"].startswith("RuntimeError:")


def test_stream_run_redacts_the_question_in_events_logs_and_trace_name(caplog):
    secret = "sk-eventsquestion123456"
    question = f"Use Authorization: Bearer {secret} when asking. " + "more words " * 30
    captured: dict[str, Tracer] = {}

    class Capturing(FakePipeline):
        async def run(self, question: str, *, tracer: Tracer | None = None, **_: Any):
            assert tracer is not None
            captured["tracer"] = tracer
            return await super().run(question, tracer=tracer)

    async def scenario():
        return [frame async for frame in stream_run(Capturing(), question, timeout=5.0)]

    with caplog.at_level("INFO", logger="web.events"):
        frames = asyncio.run(scenario())

    events = parse(frames)
    start = events[0][1]
    assert start is not None
    assert "question" in start
    assert secret not in start["question"]
    assert "*" * len(secret) in start["question"]

    tracer = captured["tracer"]
    assert secret not in tracer.name
    assert len(tracer.name) <= 120
    assert secret not in json.dumps(tracer.to_dict())

    for frame in frames:
        assert secret not in frame
    for record in caplog.records:
        assert secret not in record.getMessage()
        assert secret not in str(record.args)


def test_stream_run_redacts_span_failures_and_runner_exceptions(caplog):
    secret = "sk-eventsspanfail123456"

    class FailingSpanPipeline(FakePipeline):
        async def run(self, question: str, *, tracer: Tracer | None = None, **_: Any):
            assert tracer is not None
            with tracer.activate():
                with tracer.span(
                    f"tool {secret}",
                    kind="tool",
                    model=f"model {secret}",
                ) as item:
                    item.attributes["api_key"] = secret
                    raise RuntimeError(f"span failed api_key={secret}")

    async def scenario():
        return [
            frame
            async for frame in stream_run(
                FailingSpanPipeline(), "Why did it fail?", timeout=5.0
            )
        ]

    with caplog.at_level("INFO", logger="web.events"):
        frames = asyncio.run(scenario())
    events = parse(frames)
    error = next(payload for event, payload in events if event == "error")

    assert secret not in json.dumps(events)
    assert "*" * len(secret) in error["message"]
    assert events[-1][1] == {"type": "done", "ok": False}
    for record in caplog.records:
        assert secret not in record.getMessage()
        assert secret not in str(record.args)


def test_stream_run_redacts_failed_report_stage_errors_and_logs(caplog):
    secret = "sk-eventsstage123456"
    result = PipelineResult(
        question="What is the GIL?",
        error=f"planner failed with api_key={secret}",
        stage_errors={"verify": f"Authorization: Bearer {secret}"},
    )

    with caplog.at_level("INFO", logger="web.events"):
        frames = asyncio.run(collect(FakePipeline(result)))
    events = parse(frames)
    error = next(payload for event, payload in events if event == "error")

    assert "report" not in [event for event, _ in events]
    assert secret not in json.dumps(events)
    assert "*" * len(secret) in error["message"]
    assert secret not in json.dumps(error["stage_errors"])
    for record in caplog.records:
        assert secret not in record.getMessage()
        assert secret not in str(record.args)
