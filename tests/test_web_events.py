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
from web.adaptive_events import adaptive_events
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


# --------------------------------------------------------------------------- #
# Phase 2 adaptive SSE events
# --------------------------------------------------------------------------- #
ADAPTIVE_EVENT_TYPES = {"round", "coverage", "follow_up", "stop"}


def test_adaptive_events_ignore_unrelated_and_malformed_spans():
    assert adaptive_events({"name": "plan", "phase": "end", "attributes": {}}) == []
    assert adaptive_events({"name": "research_round", "phase": "start"}) == []
    assert (
        adaptive_events(
            {
                "name": "research_round",
                "phase": "end",
                "attributes": {"results": -1},
            }
        )
        == []
    )
    # Old one-shot research spans have no adaptive stop attributes.
    assert (
        adaptive_events(
            {
                "name": "research",
                "phase": "end",
                "attributes": {"questions": 3, "findings": 9},
            }
        )
        == []
    )


def test_adaptive_round_event_is_bounded_and_redacted():
    secret = "sk-adaptiveround123456"
    long_gap = "gap " * 200
    event = adaptive_events(
        {
            "name": "research_round",
            "phase": "end",
            "attributes": {
                "round_id": "round_1",
                "round_number": 1,
                "round_kind": "initial",
                "task_count": 2,
                "task_ids": [f"sq_{i}" for i in range(12)],
                "tasks": [
                    {
                        "task_id": f"sq_{i}",
                        "question": f"Question {i} api_key={secret}",
                        "search_query": f"query {i}",
                        "why": "why " * 200,
                        "kind": "initial",
                    }
                    for i in range(12)
                ],
                "status": "completed",
                "terminal_reason": "continued",
                "results": 2,
                "new_sources": 2,
                "new_evidence": 2,
                "coverage_sufficient": False,
                "unresolved_gaps": 1,
                "elapsed_s": 0.4,
                "gaps": [long_gap] * 12,
            },
        }
    )
    assert len(event) == 1
    payload = event[0]
    assert payload["type"] == "round"
    assert payload["phase"] == "end"
    assert payload["round_id"] == "round_1"
    assert payload["round_number"] == 1
    assert payload["kind"] == "initial"
    assert payload["coverage_sufficient"] is False
    assert payload["unresolved_gaps"] == 1
    assert len(payload["task_ids"]) == 8
    assert len(payload["tasks"]) == 8
    assert len(payload["gaps"]) == 8
    assert all(len(gap) <= 240 for gap in payload["gaps"])
    assert all(len(task["why"]) <= 240 for task in payload["tasks"])
    rendered = json.dumps(payload)
    assert secret not in rendered
    assert "*" * len(secret) in rendered


def test_adaptive_coverage_followup_and_stop_events_are_schema_valid():
    coverage = adaptive_events(
        {
            "name": "coverage_assessment",
            "phase": "end",
            "attributes": {
                "round_number": 2,
                "sufficient": False,
                "coverage_ratio": 0.6667,
                "covered_count": 2,
                "total_subquestions": 3,
                "covered_subquestions": ["a", "b"],
                "uncovered_subquestions": ["c"],
                "citable_claims": 4,
                "verified_claims": 5,
                "distinct_sources": 4,
                "distinct_domains": 2,
                "unsupported_claims": 1,
                "partial_claims": 1,
                "open_gaps": ["gap one"],
                "missing_perspectives": ["only one domain covers a"],
                "insufficient_reasons": ["1 open research gap(s)"],
            },
        }
    )
    assert len(coverage) == 1
    assert coverage[0]["type"] == "coverage"
    assert coverage[0]["round_number"] == 2
    assert coverage[0]["sufficient"] is False
    assert coverage[0]["open_gaps"] == ["gap one"]

    follow_up = adaptive_events(
        {
            "name": "follow_up_planning",
            "phase": "end",
            "attributes": {
                "round_number": 1,
                "decision": "continue",
                "proposed": 4,
                "accepted": 2,
                "rejected": 2,
                "duplicates": 1,
                "capped": 0,
                "rejection_reasons": {"duplicate_query": 1, "untraceable_gap": 1},
                "tasks": [
                    {
                        "task_id": f"fu_r1_{i}",
                        "parent_subquestion_id": "sq_1",
                        "parent_subquestion": "What does alpha do?",
                        "objective": f"Investigate gap {i}",
                        "search_query": f"query {i}",
                        "reason": "gap",
                        "gap": f"gap {i}",
                        "expected_evidence": "independent docs",
                        "priority": 20 if i == 0 else 0,
                        "originating_round": 1,
                        "evidence_id": None,
                    }
                    for i in range(10)
                ],
            },
        }
    )
    assert len(follow_up) == 1
    follow_payload = follow_up[0]
    assert follow_payload["type"] == "follow_up"
    assert follow_payload["decision"] == "continue"
    assert follow_payload["accepted"] == 2
    assert follow_payload["rejection_reasons"] == {
        "duplicate_query": 1,
        "untraceable_gap": 1,
    }
    assert len(follow_payload["tasks"]) == 8
    assert follow_payload["tasks"][0]["priority"] == 5
    assert follow_payload["tasks"][1]["priority"] == 1

    stop = adaptive_events(
        {
            "name": "research",
            "phase": "end",
            "attributes": {
                "adaptive": True,
                "stop_reason": "source_limit",
                "stop_label": "unique source limit reached",
                "stop_detail": "unique source limit reached: 30/30",
                "complete": False,
                "partial": True,
                "rounds_executed": 2,
                "retrieval": {
                    "fetches": 30,
                    "unique_sources": 30,
                    "max_sources": 30,
                    "max_fetches": 40,
                    "max_per_domain": 5,
                    "duplicate_urls": 2,
                    "duplicate_content": 1,
                    "blocked_fetches": 3,
                    "limit_hit": "source_limit",
                },
            },
        }
    )
    assert len(stop) == 1
    stop_payload = stop[0]
    assert stop_payload["type"] == "stop"
    assert stop_payload["stop_reason"] == "source_limit"
    assert stop_payload["partial"] is True
    assert stop_payload["rounds_executed"] == 2
    assert stop_payload["unique_sources"] == 30
    assert stop_payload["max_sources"] == 30
    assert stop_payload["blocked_fetches"] == 3
    assert stop_payload["limit_hit"] == "source_limit"


def test_adaptive_sse_events_follow_their_spans_in_order():
    class AdaptivePipeline(FakePipeline):
        async def run(self, question: str, *, tracer: Tracer | None = None, **_: Any):
            assert tracer is not None
            with tracer.activate():
                with tracer.span("pipeline", kind="pipeline"):
                    with tracer.span("research", kind="stage") as research:
                        with tracer.span(
                            "research_round",
                            kind="stage",
                            round_id="round_1",
                            round_number=1,
                            round_kind="initial",
                            task_count=1,
                            task_ids=["sq_1"],
                            tasks=[
                                {
                                    "task_id": "sq_1",
                                    "question": "What is the GIL?",
                                    "search_query": "gil definition",
                                    "why": "definition",
                                    "kind": "initial",
                                }
                            ],
                        ) as round_span:
                            with tracer.span(
                                "coverage_assessment", kind="stage", round_number=1
                            ) as coverage:
                                coverage.attributes.update(
                                    {
                                        "round_number": 1,
                                        "sufficient": True,
                                        "coverage_ratio": 1.0,
                                        "covered_count": 1,
                                        "total_subquestions": 1,
                                        "covered_subquestions": ["What is the GIL?"],
                                        "citable_claims": 1,
                                    }
                                )
                            with tracer.span(
                                "follow_up_planning",
                                kind="stage",
                                round_number=1,
                                max_tasks=3,
                            ) as planning:
                                planning.attributes.update(
                                    {
                                        "decision": "no_useful_followups",
                                        "proposed": 0,
                                        "accepted": 0,
                                        "rejected": 0,
                                    }
                                )
                            round_span.attributes.update(
                                {
                                    "status": "completed",
                                    "terminal_reason": "coverage_sufficient",
                                    "results": 1,
                                    "new_sources": 1,
                                    "new_evidence": 1,
                                }
                            )
                        research.attributes.update(
                            {
                                "adaptive": True,
                                "rounds": 1,
                                "rounds_executed": 1,
                                "stop_reason": "coverage_sufficient",
                                "stop_label": "coverage sufficient",
                                "complete": True,
                                "partial": False,
                                "retrieval": {
                                    "fetches": 1,
                                    "unique_sources": 1,
                                    "max_sources": 30,
                                    "max_fetches": 40,
                                    "max_per_domain": 5,
                                },
                            }
                        )
            return make_result(question)

    frames = asyncio.run(collect(AdaptivePipeline()))
    events = parse(frames)
    types = [event for event, _ in events]
    for adaptive_type in ADAPTIVE_EVENT_TYPES:
        assert adaptive_type in types

    # Each adaptive event immediately follows its matching span event.
    expected_span = {
        "round": ("research_round", {"start", "end"}),
        "coverage": ("coverage_assessment", {"end"}),
        "follow_up": ("follow_up_planning", {"end"}),
        "stop": ("research", {"end"}),
    }
    adaptive_indexes = [
        index
        for index, (event, _) in enumerate(events)
        if event in ADAPTIVE_EVENT_TYPES
    ]
    assert [events[index][0] for index in adaptive_indexes] == [
        "round",
        "coverage",
        "follow_up",
        "round",
        "stop",
    ]
    for index in adaptive_indexes:
        event, payload = events[index]
        span_event, span = events[index - 1]
        assert span_event == "span"
        expected_name, expected_phases = expected_span[event]
        assert span["name"] == expected_name
        assert span["phase"] in expected_phases
        assert payload["type"] == event

    round_starts = [
        payload
        for event, payload in events
        if event == "round" and payload["phase"] == "start"
    ]
    assert len(round_starts) == 1
    assert round_starts[0]["round_id"] == "round_1"
    round_ends = [
        payload
        for event, payload in events
        if event == "round" and payload["phase"] == "end"
    ]
    assert round_ends[0]["terminal_reason"] == "coverage_sufficient"
    stop = next(payload for event, payload in events if event == "stop")
    assert stop["stop_reason"] == "coverage_sufficient"
    assert stop["complete"] is True

    plain_frames = asyncio.run(collect(FakePipeline()))
    plain_types = {event for event, _ in parse(plain_frames)}
    assert plain_types.isdisjoint(ADAPTIVE_EVENT_TYPES)
