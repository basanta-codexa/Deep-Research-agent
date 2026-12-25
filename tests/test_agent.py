from __future__ import annotations

import asyncio
import time

import pytest

from research_agent.agent import Agent
from research_agent.llm import LLMResponse, Message, ToolCall, Usage
from research_agent.pricing import BudgetExceeded, RunBudget
from research_agent.tools.registry import Tool
from research_agent.tracing import Tracer


class ToolCallingClient:
    """One tool call, then a plain answer if the agent ever asks again."""

    name = "fake"
    model = "fake"

    def __init__(self, name: str) -> None:
        self.tool_name = name
        self.calls = 0

    async def chat(self, messages, **kwargs):
        self.calls += 1
        if self.calls == 1:
            message = Message.assistant(
                "",
                [ToolCall(id="call_1", name=self.tool_name, arguments={"seconds": 10})],
            )
        else:
            message = Message.assistant("done")
        return LLMResponse(
            message=message,
            model="fake",
            usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
        )

    async def aclose(self) -> None:
        return None


async def hang(seconds: float) -> str:
    """Wait for the requested time.

    Args:
        seconds: How long to sleep.
    """
    await asyncio.sleep(seconds)
    return "finished"


def test_a_hung_tool_becomes_a_readable_error_instead_of_blocking_the_agent():
    agent = Agent(None, [Tool.from_function(hang)], tool_timeout=0.05)

    started = time.perf_counter()
    output = asyncio.run(
        agent._execute(
            ToolCall(id="call_1", name="hang", arguments={"seconds": 10})
        )
    )

    assert output.startswith("ERROR:")
    assert "timed out" in output
    assert time.perf_counter() - started < 2.0


def test_a_timed_out_tool_does_not_block_parallel_tool_calls():
    async def quick(value: str) -> str:
        """Return the value unchanged.

        Args:
            value: Text to return.
        """
        return value

    agent = Agent(
        None,
        [Tool.from_function(hang), Tool.from_function(quick)],
        tool_timeout=0.05,
    )

    async def scenario():
        return await asyncio.gather(
            agent._execute(
                ToolCall(id="slow", name="hang", arguments={"seconds": 10})
            ),
            agent._execute(
                ToolCall(id="fast", name="quick", arguments={"value": "ok"})
            ),
        )

    slow, fast = asyncio.run(scenario())

    assert slow.startswith("ERROR:") and "timed out" in slow
    assert fast == "ok"


def test_tool_budget_precheck_blocks_the_tool_function():
    called: list[bool] = []

    async def ping(seconds: float = 0) -> str:
        """Ping once.

        Args:
            seconds: Unused delay.
        """
        called.append(True)
        return "pong"

    agent = Agent(None, [Tool.from_function(ping)])
    tracer = Tracer("tool budget", budget=RunBudget(max_tokens=50))
    with tracer.activate():
        with tracer.span("prior-llm", kind="llm") as prior:
            prior.usage = Usage(prompt_tokens=100, completion_tokens=0, total_tokens=100)
        with pytest.raises(BudgetExceeded):
            asyncio.run(
                agent._execute(
                    ToolCall(id="call_1", name="ping", arguments={"seconds": 0})
                )
            )

    assert called == []
    tool_span = next(item for item in tracer.spans if item.kind == "tool")
    assert tool_span.status == "error"


def test_cancellation_propagates_and_releases_nested_tool_resources():
    started = asyncio.Event()
    cleaned = asyncio.Event()

    async def slow(seconds: float) -> str:
        """Wait for a while.

        Args:
            seconds: How long to sleep.
        """
        started.set()
        try:
            await asyncio.sleep(seconds)
        finally:
            cleaned.set()
        return "finished"

    agent = Agent(
        ToolCallingClient("slow"),
        [Tool.from_function(slow)],
        tool_timeout=60,
    )

    async def scenario():
        task = asyncio.create_task(agent.run("cancel me"))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())

    assert cleaned.is_set()


def test_tool_failure_output_and_span_error_are_redacted():
    secret = "sk-toolfailure123456"

    async def fail(seconds: float = 0) -> str:
        """Always fail.

        Args:
            seconds: Unused delay.
        """
        raise RuntimeError(f"request failed with api_key={secret}")

    agent = Agent(None, [Tool.from_function(fail)])
    tracer = Tracer("tool error")
    with tracer.activate():
        output = asyncio.run(
            agent._execute(
                ToolCall(id="call_1", name="fail", arguments={"seconds": 0})
            )
        )

    assert secret not in output
    assert "*" * len(secret) in output
    tool_span = next(item for item in tracer.spans if item.kind == "tool")
    assert tool_span.status == "error"
    assert secret not in (tool_span.error or "")
