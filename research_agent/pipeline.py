"""The end-to-end pipeline, as one callable.

Until now the full chain (plan -> research -> verify -> write) only existed inside
`examples/step9_verify.py`. An eval harness cannot import an example, and copying
the wiring would guarantee the two drift apart. So the pipeline moves here and the
examples become thin demos of it.

Failure policy: a stage failure is recorded on the result, not raised. A 30-question
eval where question 7 times out must still return 29 measurements — dropping the
whole run because one sub-agent stalled is how evals get abandoned.

Tracing policy: every run gets a tracer, and the clients are wrapped once so that
*every* model call (planner, reader, extractor, judge, writer) lands in the trace
without a single instrumentation line in those modules.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, Sequence

from .evidence import EvidenceStore
from .llm import LLMClient, Usage
from .planning import Plan, Planner, SubQuestion
from .pricing import RunBudget
from .quality import (
    QualityAssessment,
    add_quality_note,
    add_research_note,
    assess_quality,
)
from .redaction import redact_text
from .research_loop import (
    ResearchController,
    ResearchLoopConfig,
    ResearchLoopResult,
)
from .retrieval.cache import CacheBackend
from .retrieval.limits import (
    DEFAULT_MAX_FETCHES,
    DEFAULT_MAX_PER_DOMAIN,
    DEFAULT_MAX_SOURCES,
)
from .subagent import ResearchBatch, ResearchOrchestrator
from .tools.registry import Tool
from .tracing import Tracer, TraceLLMClient
from .verify import VerificationReport, verify_store
from .writer import Problem, Report, ReportWriter, WriterError


@dataclass(slots=True)
class PipelineConfig:
    concurrency: int = 2
    max_steps: int = 5
    plan_max_tokens: int = 1200
    writer_max_tokens: int = 1800
    judge_concurrency: int = 4
    check_conflicts: bool = True
    # Publication quality gate. Below these minimums a report is not published;
    # soft issues (partial/low-confidence claims, conflicts, weak sources) still
    # publish but are explicitly labelled limited.
    quality_min_sources: int = 2
    quality_min_cited_claims: int = 3
    quality_min_citable_claims: int = 3
    quality_min_subquestion_coverage: float = 0.5
    # Per-run spending limits, enforced after every model call. None = unlimited.
    max_tokens: int | None = None
    max_cost_usd: float | None = None
    # Ablations. Defaults preserve the full plan -> research -> verify -> write
    # pipeline; the eval flags flip these deliberately.
    verify: bool = True
    single_agent: bool = False
    # Adaptive research controller (Phase 2). Off by default: the existing
    # one-pass pipeline stays the compatibility path until adaptive mode has
    # been measured. Limits are global for the whole run.
    adaptive_research: bool = False
    research_max_rounds: int = 2
    research_max_followup_tasks_per_round: int = 3
    research_max_sources: int = DEFAULT_MAX_SOURCES
    research_max_fetches: int = DEFAULT_MAX_FETCHES
    research_max_per_domain: int = DEFAULT_MAX_PER_DOMAIN
    research_time_budget_s: float | None = None
    research_followup_max_tokens: int = 900


def single_agent_plan(question: str) -> Plan:
    """The ablation's plan: one objective, no decomposition.

    `Plan` normally requires 3-5 sub-questions. Constructing it directly keeps
    that contract strict for the real planner while representing a deliberate
    one-thread variant, instead of weakening the schema for everyone.
    """
    return Plan.model_construct(
        restated=question,
        sub_questions=[
            SubQuestion(
                question=question,
                search_query=question,
                why="Single-agent ablation: answer the original question directly.",
            )
        ],
        assumptions=[],
    )


@dataclass(slots=True)
class PipelineResult:
    question: str
    plan: Plan | None = None
    batch: ResearchBatch | None = None
    store: EvidenceStore = field(default_factory=EvidenceStore)
    verification: VerificationReport | None = None
    report: Report | None = None
    quality: QualityAssessment | None = None
    research: ResearchLoopResult | None = None
    error: str | None = None
    stage_errors: dict[str, str] = field(default_factory=dict)
    usage: Usage = field(default_factory=Usage)
    timings: dict[str, float] = field(default_factory=dict)
    trace: Tracer | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.report is not None and self.report.ok


def _combine_rounds(
    loop: ResearchLoopResult, concurrency: int
) -> ResearchBatch:
    """Flatten all round results into the legacy `ResearchBatch` shape."""
    results = [
        sub_result
        for research_round in loop.rounds
        for sub_result in research_round.results
    ]
    usage = Usage()
    for sub_result in results:
        usage += sub_result.usage
    return ResearchBatch(
        results=results,
        usage=usage,
        wall_clock_s=sum(item.elapsed_s for item in loop.rounds),
        concurrency=concurrency,
    )


class ResearchPipeline:
    """One question in, one cited report out, with every stage measured."""

    def __init__(
        self,
        client: LLMClient,
        tools: Sequence[Tool],
        *,
        judge_client: LLMClient | None = None,
        config: PipelineConfig | None = None,
        cache: CacheBackend | None = None,
    ) -> None:
        self.tools = tools
        self.config = config or PipelineConfig()
        # A run-scoped resource, not a setting: the eval reads its counters at
        # the end to explain a `--no-cache` delta.
        self.cache = cache
        self.last_trace: Tracer | None = None
        # Wrap once: the wrapper reads the *current* tracer from a ContextVar,
        # so the same wrapper serves every run in a process.
        self.client = TraceLLMClient(client)
        if judge_client is None or judge_client is client:
            self.judge_client = self.client
        else:
            self.judge_client = TraceLLMClient(judge_client)

    async def run(
        self,
        question: str,
        *,
        on_stage: Callable[[str, str], None] | None = None,
        tracer: Tracer | None = None,
    ) -> PipelineResult:
        meta = {
            "provider": self.client.name,
            "model": self.client.model,
            "judge_model": self.judge_client.model,
            "concurrency": self.config.concurrency,
            "max_steps": self.config.max_steps,
            "verify": self.config.verify,
            "single_agent": self.config.single_agent,
            "adaptive_research": self.config.adaptive_research,
            "research_max_rounds": self.config.research_max_rounds,
            "quality_min_sources": self.config.quality_min_sources,
            "quality_min_cited_claims": self.config.quality_min_cited_claims,
            "quality_min_citable_claims": self.config.quality_min_citable_claims,
            "quality_min_subquestion_coverage": (
                self.config.quality_min_subquestion_coverage
            ),
        }
        budget = RunBudget(
            max_tokens=self.config.max_tokens,
            max_cost_usd=self.config.max_cost_usd,
        )
        if tracer is None:
            tracer = Tracer(
                question[:120],
                attributes=meta,
                budget=budget if budget.enabled else None,
            )
        else:
            # A caller-supplied tracer (the web UI) already has listeners; fill
            # in the run metadata without overwriting anything it set.
            tracer.attributes = {**meta, **tracer.attributes}
            if budget.enabled and tracer.budget is None:
                tracer.budget = budget
        # A cancelled run (timeout) never returns a result, so the eval needs a
        # handle on the partial trace to explain where the time went.
        self.last_trace = tracer
        result = PipelineResult(question=question, trace=tracer)

        with tracer.activate():
            with tracer.span("pipeline", kind="pipeline"):
                try:
                    return await self._run(question, result, tracer, on_stage)
                except Exception as exc:  # a bug must not escape without a trace
                    return self._fail(tracer, result, "pipeline", exc)

    async def _run(
        self,
        question: str,
        result: PipelineResult,
        tracer: Tracer,
        on_stage: Callable[[str, str], None] | None,
    ) -> PipelineResult:
        cfg = self.config

        def stage(name: str, state: str) -> None:
            if on_stage is not None:
                on_stage(name, state)

        # ---- plan ---------------------------------------------------------- #
        stage("plan", "start")
        started = time.perf_counter()
        with tracer.span("plan", kind="stage") as stage_span:
            if cfg.single_agent:
                plan = single_agent_plan(question)
                stage_span.attributes["skipped"] = True
            else:
                try:
                    plan, prompt_tokens, completion_tokens = await Planner(
                        self.client, max_tokens=cfg.plan_max_tokens
                    ).plan(question)
                except Exception as exc:
                    return self._fail(tracer, result, "plan", exc)
                result.usage += Usage(
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=prompt_tokens + completion_tokens,
                )
            result.plan = plan
            stage_span.attributes.update(
                {
                    "restated": plan.restated,
                    "questions": [
                        {
                            "question": sub.question,
                            "search_query": sub.search_query,
                        }
                        for sub in plan.sub_questions
                    ],
                }
            )
        result.timings["plan"] = time.perf_counter() - started
        stage("plan", "done")

        # ---- research ------------------------------------------------------ #
        stage("research", "start")
        started = time.perf_counter()
        with tracer.span("research", kind="stage") as stage_span:
            if cfg.adaptive_research:
                try:
                    research_loop = await ResearchController(
                        self.client,
                        self.tools,
                        judge_client=self.judge_client,
                        config=ResearchLoopConfig(
                            max_rounds=cfg.research_max_rounds,
                            max_followup_tasks_per_round=(
                                cfg.research_max_followup_tasks_per_round
                            ),
                            max_sources=cfg.research_max_sources,
                            max_fetches=cfg.research_max_fetches,
                            max_per_domain=cfg.research_max_per_domain,
                            time_budget_s=cfg.research_time_budget_s,
                            max_tokens=cfg.max_tokens,
                            max_cost_usd=cfg.max_cost_usd,
                            verify=cfg.verify,
                            check_conflicts=cfg.check_conflicts,
                            judge_concurrency=cfg.judge_concurrency,
                            concurrency=cfg.concurrency,
                            max_steps=cfg.max_steps,
                            followup_max_tokens=cfg.research_followup_max_tokens,
                            min_sources=cfg.quality_min_sources,
                            min_citable_claims=cfg.quality_min_citable_claims,
                        ),
                        tracer=tracer,
                    ).run(question, plan, store=result.store)
                except Exception as exc:
                    return self._fail(tracer, result, "research", exc)
                result.research = research_loop
                batch = _combine_rounds(research_loop, cfg.concurrency)
                result.batch = batch
                result.usage += research_loop.usage
                result.verification = research_loop.verification
                stage_span.attributes.update(
                    {
                        "adaptive": True,
                        "rounds": len(research_loop.rounds),
                        "rounds_executed": len(research_loop.rounds),
                        "stop_reason": research_loop.stop_reason,
                        "stop_label": research_loop.stop_label(),
                        "stop_detail": research_loop.stop_detail[:300],
                        "complete": research_loop.complete,
                        "partial": research_loop.partial,
                        "findings": len(batch.findings),
                        "sources": len(
                            {
                                url
                                for sub_result in batch.results
                                for url in sub_result.source_texts
                            }
                        ),
                        "retrieval": research_loop.retrieval,
                    }
                )
            else:
                try:
                    batch = await ResearchOrchestrator(
                        self.client,
                        self.tools,
                        concurrency=cfg.concurrency,
                        max_steps=cfg.max_steps,
                    ).run(plan.sub_questions)
                except Exception as exc:
                    return self._fail(tracer, result, "research", exc)
                result.batch = batch
                result.usage += batch.usage
                stage_span.attributes.update(
                    {
                        "questions": len(plan.sub_questions),
                        "findings": len(batch.findings),
                        "sources": len(
                            {
                                url
                                for sub_result in batch.results
                                for url in sub_result.source_texts
                            }
                        ),
                    }
                )
        result.timings["research"] = time.perf_counter() - started
        stage("research", "done")

        # ---- evidence ------------------------------------------------------ #
        stage("evidence", "start")
        started = time.perf_counter()
        with tracer.span("evidence", kind="stage") as stage_span:
            if result.research is not None:
                # The adaptive controller already merged every round into the
                # shared store. It must contain citable, verified evidence or
                # the run fails with the explicit research stop reason.
                if not result.store.verified_items:
                    loop = result.research
                    detail = loop.stop_detail or loop.stop_reason
                    return self._fail(
                        tracer,
                        result,
                        "evidence",
                        RuntimeError(
                            "no verified evidence after adaptive research "
                            f"({loop.stop_label()}: {detail})"
                        ),
                    )
                stage_span.attributes["adaptive"] = True
                stage_span.attributes.update(result.store.stats())
            else:
                for sub_result in batch.results:
                    for url, text in sub_result.source_texts.items():
                        result.store.register_source(
                            url, text, sub_result.source_titles.get(url, "")
                        )
                result.store.extend_from_results(batch.results)
                if not result.store.verified_items:
                    return self._fail(
                        tracer,
                        result,
                        "evidence",
                        RuntimeError(
                            f"{len(result.store)} finding(s), none traceable to a fetched page"
                        ),
                    )
                stage_span.attributes.update(result.store.stats())
        result.timings["evidence"] = time.perf_counter() - started
        stage("evidence", "done")

        # ---- verify -------------------------------------------------------- #
        stage("verify", "start")
        started = time.perf_counter()
        with tracer.span("verify", kind="stage") as stage_span:
            if result.research is not None:
                # Adaptive research verifies each round's new evidence as it
                # lands and rescans conflicts over the accumulated verified
                # set; doing it again here would double-charge the run.
                if not cfg.verify:
                    stage_span.attributes["skipped"] = True
                    stage_span.attributes["reason"] = "verify disabled"
                else:
                    verification = result.verification
                    stage_span.attributes["incremental"] = True
                    if verification is not None:
                        stage_span.attributes.update(
                            {
                                "verdicts": verification.counts(),
                                "contradictions": len(
                                    verification.contradictions
                                ),
                                "judge_errors": len(verification.errors),
                            }
                        )
            elif not cfg.verify:
                # The quote-in-page gate already ran above. Skipping only the
                # support judge leaves citable, but unjudged, evidence: the
                # writer still cannot invent a citation, and an offline rejudge
                # can score the same claims later.
                stage_span.attributes["skipped"] = True
                stage_span.attributes["reason"] = "verify disabled"
            else:
                try:
                    result.verification = await verify_store(
                        self.judge_client,
                        result.store,
                        check_conflicts=cfg.check_conflicts,
                        concurrency=cfg.judge_concurrency,
                    )
                except Exception as exc:
                    return self._fail(tracer, result, "verify", exc)
                result.usage += result.verification.usage
                stage_span.attributes.update(
                    {
                        "verdicts": result.verification.counts(),
                        "contradictions": len(result.verification.contradictions),
                        "judge_errors": len(result.verification.errors),
                    }
                )
        result.timings["verify"] = time.perf_counter() - started
        stage("verify", "done")

        # ---- write --------------------------------------------------------- #
        stage("write", "start")
        started = time.perf_counter()
        if result.research is not None:
            gaps = list(result.research.context.gaps)
        else:
            gaps = [gap for sub_result in batch.results for gap in sub_result.gaps]
        with tracer.span("write", kind="stage") as stage_span:
            try:
                result.report = await ReportWriter(
                    self.client, max_tokens=cfg.writer_max_tokens
                ).write(
                    question=question,
                    plan=plan,
                    store=result.store,
                    gaps=gaps,
                    conflicts=(
                        result.verification.contradictions
                        if result.verification is not None
                        else ()
                    ),
                )
            except WriterError as exc:
                return self._fail(tracer, result, "write", exc)
            except Exception as exc:
                return self._fail(tracer, result, "write", exc)
            result.usage += result.report.usage
            cited_sources = {
                cited.url
                for evidence_id in result.report.cited_ids
                if (cited := result.store.get(evidence_id)) is not None
            }
            unresolved_multi_source = sum(
                1
                for warning in result.report.warnings
                if warning.code == "multi_source_required"
            )
            removed_uncited = sum(
                1
                for warning in result.report.warnings
                if warning.code == "uncited_paragraph_removed"
            )
            quality = assess_quality(
                result.report,
                result.store,
                plan=plan,
                conflicts=(
                    len(result.verification.contradictions)
                    if result.verification is not None
                    else 0
                ),
                unresolved_multi_source=unresolved_multi_source,
                removed_uncited=removed_uncited,
                min_sources=cfg.quality_min_sources,
                min_cited_claims=cfg.quality_min_cited_claims,
                min_citable_claims=cfg.quality_min_citable_claims,
                min_subquestion_coverage=cfg.quality_min_subquestion_coverage,
            )
            result.quality = quality
            for issue in quality.issues:
                result.report.errors.append(Problem(issue.code, issue.detail))
            partial_research = (
                result.research is not None and result.research.partial
            )
            if partial_research:
                partial_detail = result.research.partial_note()
                result.report.warnings.append(
                    Problem(
                        "research_incomplete",
                        partial_detail,
                        severity="warning",
                    )
                )
                if quality.status == "ok":
                    quality.status = "limited"
                note = f"research stopped early: {partial_detail}"
                if note not in quality.notes:
                    quality.notes.append(note)
            if quality.limited:
                result.report.warnings.append(
                    Problem(
                        "limited_evidence",
                        "; ".join(quality.notes),
                        severity="warning",
                    )
                )
            markdown = add_quality_note(result.report.markdown, quality)
            if partial_research:
                markdown = add_research_note(
                    markdown, result.research.partial_note()
                )
            result.report.markdown = markdown
            stage_span.attributes.update(
                {
                    "words": result.report.word_count,
                    "citations": len(result.report.cited_ids),
                    "cited_sources": len(cited_sources),
                    "repaired": result.report.repaired,
                    "quality": quality.status,
                    "quality_notes": len(quality.notes),
                    "partial_research": partial_research,
                }
            )
        result.timings["write"] = time.perf_counter() - started
        stage("write", "done")
        # The planner returns raw token counts, so rebuild the cost from the one
        # place that saw every call. Unpriced calls contribute 0 here; the trace
        # summary is what flags them, and the eval refuses a total that hides them.
        result.usage.cost_usd = tracer.usage().cost_usd
        return result

    @staticmethod
    def _fail(
        tracer: Tracer, result: PipelineResult, stage: str, exc: Exception
    ) -> PipelineResult:
        message = redact_text(f"{type(exc).__name__}: {exc}")
        result.stage_errors[stage] = message
        result.error = redact_text(f"{stage}: {message}")
        # Inside the stage's `with` block, so this is the span that failed.
        current = tracer.current_span()
        if current is not None:
            current.status = "error"
            current.error = message[:300]
        return result
