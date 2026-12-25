from __future__ import annotations

import asyncio

import pytest

import research_agent.subagent as subagent_module
from research_agent.llm import Usage
from research_agent.planning import SubQuestion
from research_agent.subagent import ResearchOrchestrator, SubAgentResult


def questions(count: int) -> list[SubQuestion]:
    return [
        SubQuestion(
            question=f"Question {index}?",
            search_query=f"query {index}",
            why="test concurrency",
        )
        for index in range(count)
    ]


def result_for(sub_question: SubQuestion, tokens: int = 2) -> SubAgentResult:
    return SubAgentResult(
        question=sub_question.question,
        search_query=sub_question.search_query,
        answer=sub_question.question,
        usage=Usage(
            prompt_tokens=tokens // 2,
            completion_tokens=tokens - tokens // 2,
            total_tokens=tokens,
        ),
        steps=1,
    )


def test_orchestrator_bounds_concurrency_and_preserves_result_order(monkeypatch):
    active = 0
    peak = 0

    async def fake_run(self, sub_question):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.02)
            return result_for(sub_question)
        finally:
            active -= 1

    monkeypatch.setattr(subagent_module.SubAgent, "run", fake_run)
    seen: list[str] = []
    orchestrator = ResearchOrchestrator(object(), tools=[], concurrency=2)

    batch = asyncio.run(
        orchestrator.run(questions(5), on_result=lambda r: seen.append(r.question))
    )

    assert peak == 2
    assert active == 0
    assert batch.concurrency == 2
    assert [item.question for item in batch.results] == [
        f"Question {index}?" for index in range(5)
    ]
    assert sorted(seen) == [f"Question {index}?" for index in range(5)]
    assert batch.usage.total_tokens == 10
    assert batch.hard_failures == []


def test_orchestrator_releases_semaphore_after_a_subagent_exception(monkeypatch):
    active = 0
    peak = 0

    async def flaky_run(self, sub_question):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.01)
            if sub_question.question == "Question 0?":
                raise RuntimeError("sub-agent bug")
            return result_for(sub_question)
        finally:
            active -= 1

    monkeypatch.setattr(subagent_module.SubAgent, "run", flaky_run)
    orchestrator = ResearchOrchestrator(object(), tools=[], concurrency=1)

    batch = asyncio.run(orchestrator.run(questions(4)))

    assert peak == 1
    assert active == 0
    assert [item.question for item in batch.results] == [
        "Question 1?",
        "Question 2?",
        "Question 3?",
    ]
    assert batch.usage.total_tokens == 6


def test_orchestrator_cancellation_propagates_and_cleans_up_children(monkeypatch):
    started = asyncio.Event()
    cleaned = [0]

    async def slow_run(self, sub_question):
        started.set()
        try:
            await asyncio.sleep(10)
            return result_for(sub_question)
        finally:
            cleaned[0] += 1

    monkeypatch.setattr(subagent_module.SubAgent, "run", slow_run)
    orchestrator = ResearchOrchestrator(object(), tools=[], concurrency=2)

    async def scenario():
        task = asyncio.create_task(orchestrator.run(questions(2)))
        await started.wait()
        await asyncio.sleep(0)  # let the second semaphore slot start too
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())

    assert cleaned[0] == 2
