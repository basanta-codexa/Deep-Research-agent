from __future__ import annotations

import asyncio

import pytest

import research_agent.pipeline as pipeline_module
from research_agent.llm import LLMResponse, Message, Usage
from research_agent.pipeline import (
    PipelineConfig,
    ResearchPipeline,
    single_agent_plan,
)
from research_agent.planning import Plan, SubQuestion
from research_agent.quality import QualityAssessment
from research_agent.research_loop import (
    CoverageAssessment,
    ResearchContext,
    ResearchLoopResult,
    ResearchRound,
)
from research_agent.retrieval.cache import NullCache
from research_agent.subagent import (
    EXTRACT_PROMPT,
    FindingModel,
    ResearchBatch,
    SubAgentResult,
)
from research_agent.verify import Contradiction, VerificationReport
from research_agent.writer import Problem, Report


class BoomClient:
    name = "boom"
    model = "boom"

    async def chat(self, *args, **kwargs):
        raise RuntimeError("no network")

    async def aclose(self) -> None:
        return None


class FakePlanner:
    def __init__(self, client, *, max_tokens: int = 1200) -> None:
        self.client = client

    async def plan(self, question: str):
        plan = Plan(
            restated=question,
            sub_questions=[
                SubQuestion(
                    question=f"Part {index} of {question}",
                    search_query=f"part {index}",
                    why="test evidence",
                )
                for index in range(3)
            ],
        )
        return plan, 0, 0


class ExplodingPlanner:
    def __init__(self, *args, **kwargs) -> None:
        raise AssertionError("the planner must not run in single-agent mode")


class FakeOrchestrator:
    def __init__(self, client, tools, *, concurrency=2, max_steps=5) -> None:
        self.client = client
        self.tools = tools

    async def run(self, sub_questions, **kwargs):
        results = []
        for q_index, sub_question in enumerate(sub_questions):
            findings = []
            source_texts = {}
            source_titles = {}
            for index in range(3):
                url = f"https://docs.python.org/3/fact-{q_index}-{index}"
                text = f"Fact {q_index}-{index} supports the claim."
                findings.append(
                    FindingModel(
                        claim=f"the claim {q_index}-{index}",
                        quote=text,
                        url=url,
                        confidence="high",
                    )
                )
                source_texts[url] = text
                source_titles[url] = "Python Docs"
            results.append(
                SubAgentResult(
                    question=sub_question.question,
                    search_query=sub_question.search_query,
                    findings=findings,
                    source_texts=source_texts,
                    source_titles=source_titles,
                )
            )
        return ResearchBatch(
            results=results, usage=Usage(), wall_clock_s=0.0, concurrency=1
        )


class FakeWriter:
    def __init__(self, client, *, max_tokens: int = 1800) -> None:
        self.client = client

    async def write(self, *, question, plan, store, gaps, conflicts=()):
        items = store.verified_items
        cited_ids = [item.id for item in items]
        body = " ".join(f"Fact {index} [{item.id}]." for index, item in enumerate(items))
        return Report(
            markdown=f"# Report\n\n{body}",
            body=body,
            cited_ids=cited_ids,
            word_count=len(body.split()),
        )


def fake_stages(monkeypatch):
    monkeypatch.setattr(pipeline_module, "Planner", FakePlanner)
    monkeypatch.setattr(pipeline_module, "ResearchOrchestrator", FakeOrchestrator)
    monkeypatch.setattr(pipeline_module, "ReportWriter", FakeWriter)


def test_plan_failure_is_recorded_not_raised():
    pipeline = ResearchPipeline(BoomClient(), tools=[], config=PipelineConfig())
    result = asyncio.run(pipeline.run("Does a failing planner crash the harness?"))
    assert result.ok is False
    assert result.error is not None and result.error.startswith("plan:")
    assert "RuntimeError" in result.stage_errors["plan"]
    assert result.report is None
    assert result.timings == {}


def test_failed_run_still_reports_the_question():
    pipeline = ResearchPipeline(BoomClient(), tools=[])
    result = asyncio.run(pipeline.run("Another question"))
    assert result.question == "Another question"


class RecordingClient:
    name = "groq"
    model = "openai/gpt-oss-20b"

    def __init__(self, usage: Usage) -> None:
        self.usage = usage
        self.calls = 0

    async def chat(self, messages, **kwargs):
        self.calls += 1
        return LLMResponse(
            message=Message.assistant("ok"),
            model=self.model,
            usage=self.usage,
        )

    async def aclose(self) -> None:
        return None


class ChatPlanner(FakePlanner):
    async def plan(self, question: str):
        response = await self.client.chat([Message.user(question)])
        plan = Plan(
            restated=question,
            sub_questions=[
                SubQuestion(
                    question=f"Part {index} of {question}",
                    search_query=f"part {index}",
                    why="test evidence",
                )
                for index in range(3)
            ],
        )
        return (
            plan,
            response.usage.prompt_tokens,
            response.usage.completion_tokens,
        )


def test_pipeline_enforces_the_configured_token_budget(monkeypatch):
    monkeypatch.setattr(pipeline_module, "Planner", ChatPlanner)
    client = RecordingClient(
        Usage(prompt_tokens=300, completion_tokens=300, total_tokens=600)
    )
    pipeline = ResearchPipeline(
        client,
        tools=[],
        config=PipelineConfig(max_tokens=100),
    )

    result = asyncio.run(pipeline.run("Will the token budget stop the planner?"))

    assert result.ok is False
    assert result.error is not None and result.error.startswith("plan: BudgetExceeded")
    assert client.calls == 1
    assert result.trace is not None
    assert result.trace.budget is not None
    assert result.trace.budget.max_tokens == 100


def test_a_failed_run_still_produces_a_trace():
    pipeline = ResearchPipeline(BoomClient(), tools=[])
    result = asyncio.run(pipeline.run("Trace the failure"))

    assert result.trace is not None
    spans = {item.name: item for item in result.trace.spans}
    assert spans["pipeline"].kind == "pipeline"
    assert spans["plan"].status == "error"
    assert (spans["plan"].error or "").startswith("RuntimeError")
    # The failed model call is still a span, and still an error.
    summary = result.trace.summary()
    assert summary["llm_calls"] >= 1
    assert summary["errors"] >= 1


def test_single_agent_plan_is_deliberately_one_sub_question():
    plan = single_agent_plan("A question that normally needs decomposition?")

    assert plan.restated == "A question that normally needs decomposition?"
    assert len(plan.sub_questions) == 1
    assert plan.sub_questions[0].question == plan.restated


def test_single_agent_skips_the_planner_but_still_writes(monkeypatch):
    fake_stages(monkeypatch)
    monkeypatch.setattr(pipeline_module, "Planner", ExplodingPlanner)
    question = "Does one research thread still produce a cited report?"
    pipeline = ResearchPipeline(
        BoomClient(),
        tools=[],
        config=PipelineConfig(single_agent=True, verify=False),
    )

    result = asyncio.run(pipeline.run(question))

    assert result.ok is True
    assert result.plan is not None
    assert len(result.plan.sub_questions) == 1
    assert result.report is not None and result.report.cited_ids
    assert result.trace is not None
    assert result.trace.attributes["single_agent"] is True
    spans = {item.name: item for item in result.trace.spans}
    assert spans["plan"].attributes["skipped"] is True


def test_verify_can_be_disabled_without_losing_citations(monkeypatch):
    fake_stages(monkeypatch)
    calls: list[bool] = []

    async def must_not_run(*args, **kwargs):
        calls.append(True)
        raise AssertionError("verify_store must not run when verify=False")

    monkeypatch.setattr(pipeline_module, "verify_store", must_not_run)
    pipeline = ResearchPipeline(
        BoomClient(),
        tools=[],
        config=PipelineConfig(verify=False),
    )

    result = asyncio.run(pipeline.run("Can verification be skipped?"))

    assert result.ok is True
    assert result.verification is None
    assert result.report is not None and result.report.cited_ids
    assert calls == []
    assert result.trace is not None
    assert result.trace.attributes["verify"] is False
    spans = {item.name: item for item in result.trace.spans}
    assert spans["verify"].attributes["skipped"] is True
    assert "verify" in result.timings


def test_extractor_prompt_requires_atomic_claims():
    assert "ONE atomic statement" in EXTRACT_PROMPT
    assert "narrower claim" in EXTRACT_PROMPT


def test_publication_quality_gate_blocks_a_thin_report(monkeypatch):
    fake_stages(monkeypatch)
    pipeline = ResearchPipeline(
        BoomClient(),
        tools=[],
        config=PipelineConfig(
            verify=False,
            quality_min_sources=100,
        ),
    )

    result = asyncio.run(pipeline.run("Does the quality gate block thin reports?"))

    assert result.ok is False
    assert result.report is not None and result.report.ok is False
    assert result.quality is not None and result.quality.status == "insufficient"
    codes = {problem.code for problem in result.report.errors}
    assert "insufficient_sources" in codes


def test_pipeline_passes_verification_conflicts_to_the_writer(monkeypatch):
    fake_stages(monkeypatch)
    seen: list[list[Contradiction]] = []

    class CapturingWriter(FakeWriter):
        async def write(self, *, question, plan, store, gaps, conflicts=()):
            seen.append(list(conflicts))
            return await super().write(
                question=question,
                plan=plan,
                store=store,
                gaps=gaps,
                conflicts=conflicts,
            )

    async def fake_verify_store(client, store, **kwargs):
        items = store.verified_items
        for item in items:
            item.support = "supported"
            item.trust = "primary"
        return VerificationReport(
            contradictions=[
                Contradiction(
                    ids=[items[0].id, items[1].id], why="They assert opposites."
                )
            ]
        )

    monkeypatch.setattr(pipeline_module, "ReportWriter", CapturingWriter)
    monkeypatch.setattr(pipeline_module, "verify_store", fake_verify_store)
    pipeline = ResearchPipeline(
        BoomClient(), tools=[], config=PipelineConfig(verify=True)
    )

    result = asyncio.run(pipeline.run("Do the sources disagree?"))

    assert result.ok is True
    assert len(seen) == 1 and len(seen[0]) == 1
    assert seen[0][0].why == "They assert opposites."
    assert result.quality is not None and result.quality.conflicts == 1
    assert result.quality.limited is True


def test_pipeline_surfaces_a_limited_quality_note(monkeypatch):
    fake_stages(monkeypatch)
    quality = QualityAssessment(
        status="limited",
        ok=True,
        notes=["1 cited claim(s) are marked low confidence"],
    )
    monkeypatch.setattr(pipeline_module, "assess_quality", lambda *a, **k: quality)
    pipeline = ResearchPipeline(
        BoomClient(), tools=[], config=PipelineConfig(verify=False)
    )

    result = asyncio.run(pipeline.run("Will limited evidence be labelled?"))

    assert result.ok is True
    assert result.quality is quality
    assert result.report is not None
    assert "Evidence quality: limited evidence" in result.report.markdown
    assert any(w.code == "limited_evidence" for w in result.report.warnings)


def test_pipeline_labels_unresolved_multi_source_as_limited(monkeypatch):
    fake_stages(monkeypatch)

    class SingleSourceWriter(FakeWriter):
        async def write(self, *, question, plan, store, gaps, conflicts=()):
            report = await super().write(
                question=question,
                plan=plan,
                store=store,
                gaps=gaps,
                conflicts=conflicts,
            )
            report.warnings.append(
                Problem(
                    "multi_source_required",
                    "comparative claim cites 1 independent source domain(s)",
                    severity="warning",
                )
            )
            return report

    monkeypatch.setattr(pipeline_module, "ReportWriter", SingleSourceWriter)
    pipeline = ResearchPipeline(
        BoomClient(), tools=[], config=PipelineConfig(verify=False)
    )

    result = asyncio.run(
        pipeline.run("Will a single-source claim still publish as limited?")
    )

    assert result.ok is True
    assert result.quality is not None and result.quality.status == "limited"
    assert any(
        "still cite only one source after repair" in note
        for note in result.quality.notes
    )
    assert result.report is not None
    assert "Evidence quality: limited evidence" in result.report.markdown


def test_pipeline_labels_removed_uncited_paragraph_as_limited(monkeypatch):
    fake_stages(monkeypatch)

    class CleanedWriter(FakeWriter):
        async def write(self, *, question, plan, store, gaps, conflicts=()):
            report = await super().write(
                question=question,
                plan=plan,
                store=store,
                gaps=gaps,
                conflicts=conflicts,
            )
            report.warnings.append(
                Problem(
                    "uncited_paragraph_removed",
                    "removed an uncited paragraph after repair",
                    severity="warning",
                )
            )
            return report

    monkeypatch.setattr(pipeline_module, "ReportWriter", CleanedWriter)
    pipeline = ResearchPipeline(
        BoomClient(), tools=[], config=PipelineConfig(verify=False)
    )

    result = asyncio.run(
        pipeline.run("Will a cleaned draft publish as limited evidence?")
    )

    assert result.ok is True
    assert result.quality is not None and result.quality.status == "limited"
    assert any(
        "uncited paragraph(s) were removed after repair" in note
        for note in result.quality.notes
    )
    assert result.report is not None
    assert "Evidence quality: limited evidence" in result.report.markdown


def test_null_cache_never_stores_anything():
    async def check() -> None:
        cache = NullCache()
        await cache.aset("key", {"value": 1})
        assert await cache.aget("key") is None
        stats = cache.stats()
        assert stats["enabled"] is False
        assert stats["lookups"] == 1
        assert stats["hits"] == 0
        assert stats["misses"] == 1
        assert stats["sets"] == 1
        assert stats["hit_rate"] is None

    asyncio.run(check())


def test_pipeline_cancellation_propagates_and_keeps_partial_trace(monkeypatch):
    started = asyncio.Event()

    class SlowPlanner:
        def __init__(self, client, *, max_tokens: int = 1200) -> None:
            pass

        async def plan(self, question: str):
            started.set()
            await asyncio.sleep(10)
            raise AssertionError("cancelled planner must not return")

    monkeypatch.setattr(pipeline_module, "Planner", SlowPlanner)
    pipeline = ResearchPipeline(BoomClient(), tools=[])

    async def scenario():
        task = asyncio.create_task(pipeline.run("Cancel this run"))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())

    assert pipeline.last_trace is not None
    spans = {item.name: item for item in pipeline.last_trace.spans}
    assert spans["pipeline"].status == "error"
    assert spans["plan"].status == "error"
    assert "CancelledError" in (spans["plan"].error or "")


# --------------------------------------------------------------------------- #
# Adaptive research controller wiring (Phase 2)
# --------------------------------------------------------------------------- #
ADAPTIVE_URLS = (
    "https://docs.python.org/3/library/adaptive-a.html",
    "https://example.com/adaptive-b",
    "https://www.python.org/adaptive-c",
)


def install_adaptive(monkeypatch, builder):
    captured: dict[str, list] = {"configs": [], "tracers": []}

    class FakeAdaptiveController:
        def __init__(
            self,
            client,
            tools,
            *,
            judge_client=None,
            config=None,
            tracer=None,
        ) -> None:
            self.client = client
            self.tools = tools
            self.judge_client = judge_client
            self.config = config
            self.tracer = tracer
            captured["configs"].append(config)
            captured["tracers"].append(tracer)

        async def run(self, question, plan, store=None):
            assert store is not None
            return builder(question, plan, store)

    monkeypatch.setattr(pipeline_module, "ResearchController", FakeAdaptiveController)
    return captured


def make_adaptive_loop(
    question: str,
    plan: Plan,
    store,
    *,
    stop_reason: str = "coverage_sufficient",
    stop_detail: str = "",
    round_count: int = 2,
    usage: Usage | None = None,
    gaps: list[str] | None = None,
    populate: bool = True,
) -> ResearchLoopResult:
    if populate:
        for index, sub in enumerate(plan.sub_questions):
            url = ADAPTIVE_URLS[index % len(ADAPTIVE_URLS)]
            text = f"Verified adaptive text {index} for {sub.question}."
            store.register_source(url, text, "Adaptive Source")
            item = store.add(
                claim=f"Adaptive claim {index} about {sub.question}.",
                quote=text,
                url=url,
                sub_question=sub.question,
            )
            assert item is not None
            item.support = "supported"
            item.trust = "primary"

    results = []
    rounds = []
    for round_index in range(1, round_count + 1):
        round_results = []
        tasks = list(plan.sub_questions) if round_index == 1 else [
            plan.sub_questions[0]
        ]
        for sub in tasks:
            round_results.append(
                SubAgentResult(
                    question=sub.question,
                    search_query=sub.search_query,
                    source_texts={ADAPTIVE_URLS[0]: "text"},
                    usage=Usage(total_tokens=5),
                )
            )
        results.extend(round_results)
        rounds.append(
            ResearchRound(
                round_id=f"round_{round_index}",
                number=round_index,
                kind="initial" if round_index == 1 else "follow_up",
                started_at="2026-01-01T00:00:00+00:00",
                ended_at="2026-01-01T00:00:01+00:00",
                task_ids=[f"sq_{i + 1}" for i in range(len(tasks))],
                tasks=list(tasks),
                results=round_results,
                elapsed_s=0.5,
                status="completed",
                terminal_reason=(
                    stop_reason if round_index == round_count else "continued"
                ),
            )
        )
    coverage = CoverageAssessment(
        round_number=round_count,
        subquestion_coverage={sub.question: 1 for sub in plan.sub_questions},
        covered_subquestions=[sub.question for sub in plan.sub_questions],
        coverage_ratio=1.0,
        citable_claims=3 if populate else 0,
        distinct_sources=3 if populate else 0,
        distinct_domains=3 if populate else 0,
        sufficient=stop_reason == "coverage_sufficient",
    )
    context = ResearchContext(
        question=question,
        plan=plan,
        sub_questions=list(plan.sub_questions),
        task_ids=[sub.question for sub in plan.sub_questions],
        gaps=list(gaps or []),
    )
    return ResearchLoopResult(
        rounds=rounds,
        store=store,
        context=context,
        coverage_history=[coverage],
        stop_reason=stop_reason,
        stop_detail=stop_detail,
        usage=usage or Usage(
            prompt_tokens=20,
            completion_tokens=20,
            total_tokens=40,
            cost_usd=0.01,
        ),
        retrieval={
            "fetches": 3,
            "unique_sources": 3,
            "max_sources": 30,
            "max_fetches": 40,
            "max_per_domain": 5,
            "duplicate_urls": 0,
            "duplicate_content": 0,
            "blocked_fetches": 0,
            "limit_hit": None,
        },
        verification=VerificationReport(),
    )


def test_adaptive_mode_is_off_by_default_and_keeps_one_shot(monkeypatch):
    fake_stages(monkeypatch)

    class ExplodingController:
        def __init__(self, *args, **kwargs) -> None:
            raise AssertionError("adaptive controller must not run by default")

    monkeypatch.setattr(pipeline_module, "ResearchController", ExplodingController)
    pipeline = ResearchPipeline(
        BoomClient(), tools=[], config=PipelineConfig(verify=False)
    )

    result = asyncio.run(pipeline.run("Does adaptive mode stay off by default?"))

    assert pipeline.config.adaptive_research is False
    assert result.research is None
    assert result.batch is not None and len(result.batch.results) == 3
    assert result.trace is not None
    assert result.trace.attributes["adaptive_research"] is False


def test_adaptive_pipeline_flattens_rounds_accumulates_usage_and_reuses_verification(
    monkeypatch,
):
    fake_stages(monkeypatch)
    captured = install_adaptive(
        monkeypatch,
        lambda question, plan, store: make_adaptive_loop(
            question,
            plan,
            store,
            usage=Usage(
                prompt_tokens=20,
                completion_tokens=20,
                total_tokens=40,
                cost_usd=0.01,
            ),
        ),
    )

    async def must_not_run(*args, **kwargs):
        raise AssertionError("verify_store must not rerun for adaptive research")

    monkeypatch.setattr(pipeline_module, "verify_store", must_not_run)
    config = PipelineConfig(
        adaptive_research=True,
        research_max_rounds=3,
        research_max_followup_tasks_per_round=2,
        research_max_sources=12,
        research_max_fetches=20,
        research_max_per_domain=4,
        research_time_budget_s=7.5,
        research_followup_max_tokens=500,
        max_tokens=1234,
        max_cost_usd=0.5,
    )
    pipeline = ResearchPipeline(BoomClient(), tools=[], config=config)

    result = asyncio.run(pipeline.run("Does adaptive research wire through?"))

    assert result.ok is True
    assert result.research is not None
    assert result.research.complete is True
    assert result.verification is result.research.verification
    # Two rounds of 3 + 1 results are flattened into the legacy batch shape.
    assert result.batch is not None
    assert len(result.batch.results) == 4
    assert result.batch.usage.total_tokens == 20
    assert result.batch.wall_clock_s == pytest.approx(1.0)
    # Loop usage (worker + judge + planner calls) is carried on the result.
    assert result.usage.total_tokens == 40
    assert result.usage.prompt_tokens == 20
    assert result.usage.completion_tokens == 20
    assert len(captured["configs"]) == 1
    loop_config = captured["configs"][0]
    assert loop_config.max_rounds == 3
    assert loop_config.max_followup_tasks_per_round == 2
    assert loop_config.max_sources == 12
    assert loop_config.max_fetches == 20
    assert loop_config.max_per_domain == 4
    assert loop_config.time_budget_s == 7.5
    assert loop_config.followup_max_tokens == 500
    assert loop_config.max_tokens == 1234
    assert loop_config.max_cost_usd == 0.5
    assert captured["tracers"][0] is result.trace

    assert result.trace is not None
    spans = {item.name: item for item in result.trace.spans}
    research_span = spans["research"]
    assert research_span.attributes["adaptive"] is True
    assert research_span.attributes["rounds"] == 2
    assert research_span.attributes["stop_reason"] == "coverage_sufficient"
    assert research_span.attributes["complete"] is True
    assert research_span.attributes["partial"] is False
    assert research_span.attributes["retrieval"]["unique_sources"] == 3
    assert spans["evidence"].attributes["adaptive"] is True
    assert spans["verify"].attributes["incremental"] is True
    assert spans["write"].attributes["partial_research"] is False
    assert not any(
        warning.code == "research_incomplete" for warning in result.report.warnings
    )
    assert "> **Research incomplete.**" not in result.report.markdown


def test_partial_adaptive_report_is_explicitly_labelled(monkeypatch):
    fake_stages(monkeypatch)

    class ReferencesWriter(FakeWriter):
        async def write(self, *, question, plan, store, gaps, conflicts=()):
            report = await super().write(
                question=question,
                plan=plan,
                store=store,
                gaps=gaps,
                conflicts=conflicts,
            )
            report.markdown += "\n\n## References\n\n[1] Adaptive Source"
            return report

    monkeypatch.setattr(pipeline_module, "ReportWriter", ReferencesWriter)
    install_adaptive(
        monkeypatch,
        lambda question, plan, store: make_adaptive_loop(
            question,
            plan,
            store,
            stop_reason="max_rounds",
            stop_detail="reached 2 round(s); 1 open research gap(s): alpha gap",
            gaps=["alpha gap"],
        ),
    )
    pipeline = ResearchPipeline(
        BoomClient(), tools=[], config=PipelineConfig(adaptive_research=True)
    )

    result = asyncio.run(pipeline.run("Will partial adaptive research be labelled?"))

    assert result.ok is True
    assert result.research is not None and result.research.partial is True
    assert result.quality is not None
    assert result.quality.status == "limited"
    assert result.quality.ok is True
    assert any(
        "research stopped early" in note for note in result.quality.notes
    )
    codes = [warning.code for warning in result.report.warnings]
    assert "research_incomplete" in codes
    assert "limited_evidence" in codes
    warning = next(
        item
        for item in result.report.warnings
        if item.code == "research_incomplete"
    )
    assert "maximum research rounds reached after 2 round(s)" in warning.detail
    markdown = result.report.markdown
    assert "> **Research incomplete.**" in markdown
    assert markdown.index("> **Research incomplete.**") < markdown.index(
        "## References"
    )
    assert result.trace is not None
    spans = {item.name: item for item in result.trace.spans}
    assert spans["research"].attributes["partial"] is True
    assert spans["research"].attributes["stop_reason"] == "max_rounds"
    assert spans["write"].attributes["partial_research"] is True
    assert spans["write"].attributes["quality"] == "limited"
    assert result.quality.to_dict()["status"] == "limited"


def test_adaptive_failure_without_verified_evidence_is_explicit(monkeypatch):
    fake_stages(monkeypatch)
    install_adaptive(
        monkeypatch,
        lambda question, plan, store: make_adaptive_loop(
            question,
            plan,
            store,
            stop_reason="provider_unavailable",
            stop_detail="all 3 round task(s) failed: RuntimeError: provider 503",
            round_count=1,
            populate=False,
        ),
    )
    pipeline = ResearchPipeline(
        BoomClient(), tools=[], config=PipelineConfig(adaptive_research=True)
    )

    result = asyncio.run(pipeline.run("Will empty adaptive research fail closed?"))

    assert result.ok is False
    assert result.report is None
    assert result.research is not None
    assert result.research.stop_reason == "provider_unavailable"
    assert result.error is not None
    assert result.error.startswith("evidence:")
    assert "no verified evidence after adaptive research" in result.error
    assert "provider unavailable" in result.error
    assert "RuntimeError: provider 503" in result.error
    assert result.stage_errors["evidence"].startswith("RuntimeError")
    assert result.trace is not None
    spans = {item.name: item for item in result.trace.spans}
    assert spans["evidence"].status == "error"
    assert spans["research"].attributes["stop_reason"] == "provider_unavailable"
    assert spans["research"].attributes["partial"] is True
