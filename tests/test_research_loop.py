from __future__ import annotations

import asyncio
import inspect
import re
from typing import Any

import pytest

import research_agent.research_loop as loop_module
from research_agent.evidence import EvidenceStore
from research_agent.llm import Usage
from research_agent.planning import Plan, SubQuestion
from research_agent.research_loop import (
    MAX_FOLLOWUP_TASKS_HARD_CAP,
    CoverageAssessment,
    FollowUpPlanningOutcome,
    ProposedFollowUp,
    ResearchContext,
    ResearchController,
    ResearchLoopConfig,
    validate_follow_up_tasks,
)
from research_agent.retrieval.limits import current_limits
from research_agent.subagent import FindingModel, ResearchBatch, SubAgentResult
from research_agent.tracing import Tracer
from research_agent.verify import Contradiction, SupportJudgement, VerificationReport


def make_plan() -> Plan:
    return Plan(
        restated="Explain what alpha, beta, and gamma do.",
        sub_questions=[
            SubQuestion(
                question="What does alpha do?",
                search_query="alpha overview features",
                why="explain alpha",
            ),
            SubQuestion(
                question="What does beta do?",
                search_query="beta overview features",
                why="explain beta",
            ),
            SubQuestion(
                question="What does gamma do?",
                search_query="gamma overview features",
                why="explain gamma",
            ),
        ],
    )


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:40] or "page"


def make_result(
    task: SubQuestion,
    *,
    url: str | None = None,
    text: str | None = None,
    claim: str | None = None,
    gaps: tuple[str, ...] | list[str] = (),
    usage: Usage | None = None,
    error: str | None = None,
) -> SubAgentResult:
    if error:
        return SubAgentResult(
            question=task.question,
            search_query=task.search_query,
            error=error,
            usage=usage or Usage(),
        )
    url = url or (
        f"https://docs.python.org/3/library/{_slug(task.question)}.html"
    )
    text = text or f"Official evidence for {task.question}"
    claim = claim or f"{task.question} is documented in the official reference."
    finding = FindingModel(
        claim=claim, quote=text, url=url, confidence="high"
    )
    return SubAgentResult(
        question=task.question,
        search_query=task.search_query,
        findings=[finding],
        gaps=list(gaps),
        source_texts={url: text},
        source_titles={url: "Python Docs"},
        usage=usage or Usage(),
    )


def proposal(
    *,
    parent: str = "sq_1",
    gap: str,
    query: str,
    objective: str,
    reason: str = "gap",
    evidence_id: str | None = None,
    priority: int = 3,
    expected_evidence: str = "independent documentation",
) -> ProposedFollowUp:
    return ProposedFollowUp(
        parent_subquestion=parent,
        objective=objective,
        search_query=query,
        reason=reason,
        gap=gap,
        evidence_id=evidence_id,
        expected_evidence=expected_evidence,
        priority=priority,
    )


class FakeFollowUpPlanner:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[dict[str, Any]] = []

    async def plan(self, **kwargs: Any) -> FollowUpPlanningOutcome:
        self.calls.append(kwargs)
        value = self.handler(**kwargs)
        if inspect.isawaitable(value):
            value = await value
        return value


def install_orchestrator(monkeypatch, handler):
    states: dict[str, Any] = {"calls": []}

    class FakeOrchestrator:
        def __init__(self, client, tools, *, concurrency=2, max_steps=5) -> None:
            self.client = client
            self.tools = tools
            self.concurrency = concurrency
            self.max_steps = max_steps

        async def run(self, tasks, *, on_result=None) -> ResearchBatch:
            states["calls"].append([task.question for task in tasks])
            round_index = len(states["calls"])
            results: list[SubAgentResult] = []
            usage = Usage()
            for task in tasks:
                value = handler(task, round_index)
                if inspect.isawaitable(value):
                    value = await value
                results.append(value)
                usage += value.usage
                if on_result is not None:
                    on_result(value)
            return ResearchBatch(
                results=results,
                usage=usage,
                wall_clock_s=0.01,
                concurrency=self.concurrency,
            )

    monkeypatch.setattr(loop_module, "ResearchOrchestrator", FakeOrchestrator)
    return states


def install_verifier(
    monkeypatch,
    *,
    verdict_by_claim: dict[str, str] | None = None,
    conflict_factory=None,
    judge_usage_factory=None,
):
    verdict_by_claim = verdict_by_claim or {}
    judged: list[list[str]] = []
    scanned: list[list[str]] = []

    async def fake_judge_items(client, items, *, concurrency=4):
        judged.append([item.id for item in items])
        report = VerificationReport()
        for item in items:
            verdict = verdict_by_claim.get(item.claim, "supported")
            report.judgements[item.id] = SupportJudgement(
                verdict=verdict, reason="test judgement"
            )
        if judge_usage_factory is not None:
            report.usage = judge_usage_factory(len(items))
        return report

    async def fake_scan_conflicts(client, items, *, concurrency=4):
        scanned.append([item.id for item in items])
        conflicts = (
            conflict_factory(list(items), len(scanned))
            if conflict_factory is not None
            else []
        )
        return list(conflicts), Usage()

    monkeypatch.setattr(loop_module, "judge_items", fake_judge_items)
    monkeypatch.setattr(loop_module, "scan_conflicts", fake_scan_conflicts)
    return judged, scanned


def build_controller(
    monkeypatch,
    handler,
    *,
    planner_handler=None,
    verdict_by_claim: dict[str, str] | None = None,
    conflict_factory=None,
    judge_usage_factory=None,
    config: ResearchLoopConfig | None = None,
    tracer: Tracer | None = None,
):
    states = install_orchestrator(monkeypatch, handler)
    judged, scanned = install_verifier(
        monkeypatch,
        verdict_by_claim=verdict_by_claim,
        conflict_factory=conflict_factory,
        judge_usage_factory=judge_usage_factory,
    )
    planner = FakeFollowUpPlanner(
        planner_handler
        or (lambda **_: FollowUpPlanningOutcome(proposals=[]))
    )
    controller = ResearchController(
        object(),
        [],
        config=config or ResearchLoopConfig(),
        tracer=tracer,
        followup_planner=planner,
    )
    return controller, states, judged, scanned, planner


# --------------------------------------------------------------------------- #
# Loop behavior
# --------------------------------------------------------------------------- #
def test_no_gaps_stops_after_the_first_round(monkeypatch):
    plan = make_plan()
    controller, states, judged, scanned, planner = build_controller(
        monkeypatch, lambda task, round_index: make_result(task)
    )

    result = asyncio.run(controller.run("Explain alpha beta gamma.", plan))

    assert result.stop_reason == "coverage_sufficient"
    assert result.complete is True
    assert result.partial is False
    assert len(result.rounds) == 1
    assert len(states["calls"]) == 1
    assert planner.calls == []
    assert len(result.coverage_history) == 1
    assert result.rounds[0].status == "completed"
    assert result.rounds[0].terminal_reason == "coverage_sufficient"
    assert result.rounds[0].kind == "initial"
    assert result.rounds[0].task_ids == ["sq_1", "sq_2", "sq_3"]
    assert len(judged) == 1 and len(scanned) == 1
    assert len(result.store.items) == 3
    assert all(item.support == "supported" for item in result.store.items)


def test_one_valid_gap_runs_and_resolves_a_follow_up(monkeypatch):
    plan = make_plan()
    gap = "what does alpha cost per seat?"
    q1 = plan.sub_questions[0].question
    objective = "Find alpha pricing per seat"

    def handler(task, round_index):
        if round_index == 1 and task.question == q1:
            return make_result(task, gaps=[gap])
        return make_result(task)

    def planner_handler(*, assessment, **kwargs):
        assert assessment.round_number == 1
        assert assessment.sufficient is False
        return FollowUpPlanningOutcome(
            proposals=[
                proposal(
                    parent="sq_1",
                    gap=gap,
                    query="alpha per seat pricing details",
                    objective=objective,
                    reason="gap",
                    priority=1,
                    evidence_id="ev_ignored_for_gap",
                )
            ],
            usage=Usage(total_tokens=5),
        )

    controller, states, judged, scanned, planner = build_controller(
        monkeypatch, handler, planner_handler=planner_handler
    )

    result = asyncio.run(controller.run("Explain alpha beta gamma.", plan))

    assert result.stop_reason == "coverage_sufficient"
    assert result.complete is True and result.partial is False
    assert len(result.rounds) == 2
    assert len(states["calls"]) == 2
    assert states["calls"][1] == [objective]
    assert len(planner.calls) == 1

    first, second = result.rounds
    assert first.kind == "initial"
    assert first.terminal_reason == "continued"
    assert second.kind == "follow_up"
    assert second.task_ids == ["fu_r1_1"]
    assert second.terminal_reason == "coverage_sufficient"
    assert len(second.follow_up_tasks) == 1

    task = result.context.follow_up_tasks[0]
    assert task.task_id == "fu_r1_1"
    assert task.parent_subquestion_id == "sq_1"
    assert task.parent_subquestion == q1
    assert task.reason == "gap"
    assert task.gap == gap
    assert task.originating_round == 1
    assert task.evidence_id is None  # non-claim tasks never keep stray ids
    assert result.context.gaps == []
    assert result.context.resolved_gaps == [gap]
    assert len(judged) == 2
    assert result.context.queries_used[-1] == "alpha per seat pricing details"


def test_multiple_gaps_are_prioritized_and_capped(monkeypatch):
    plan = make_plan()
    q1, q2, q3 = [sub.question for sub in plan.sub_questions]
    gaps = {
        q1: "alpha gap about pricing tiers",
        q2: "beta gap about offline limits",
        q3: "gamma gap about license terms",
    }

    def handler(task, round_index):
        gap = gaps.get(task.question)
        return make_result(task, gaps=[gap] if gap else [])

    proposals = [
        proposal(
            parent="sq_1",
            gap=gaps[q1],
            query="alpha pricing tiers evidence",
            objective="Find alpha pricing tiers",
            priority=3,
        ),
        proposal(
            parent="sq_2",
            gap=gaps[q2],
            query="beta offline limits evidence",
            objective="Find beta offline limits",
            priority=1,
        ),
        proposal(
            parent="sq_3",
            gap=gaps[q3],
            query="gamma license terms evidence",
            objective="Find gamma license terms",
            priority=2,
        ),
    ]

    controller, states, judged, scanned, planner = build_controller(
        monkeypatch,
        handler,
        planner_handler=lambda **_: FollowUpPlanningOutcome(proposals=proposals),
        config=ResearchLoopConfig(max_rounds=2, max_followup_tasks_per_round=2),
    )

    result = asyncio.run(controller.run("Explain alpha beta gamma.", plan))

    assert result.stop_reason == "max_rounds"
    assert result.partial is True
    assert result.context.follow_up_tasks[0].gap == gaps[q2]
    assert result.context.follow_up_tasks[1].gap == gaps[q3]
    assert [task.priority for task in result.context.follow_up_tasks] == [1, 2]
    assert [task.task_id for task in result.context.follow_up_tasks] == [
        "fu_r1_1",
        "fu_r1_2",
    ]
    assert states["calls"][1] == [
        "Find beta offline limits",
        "Find gamma license terms",
    ]
    assert result.context.gaps == [gaps[q1]]
    assert set(result.context.resolved_gaps) == {gaps[q2], gaps[q3]}
    assert "reached 2 round(s)" in result.stop_detail
    assert len(planner.calls) == 1
    assert planner.calls[0]["max_tasks"] == 2
    assert len(result.rounds) == 2


def test_config_caps_followup_tasks_at_the_hard_cap():
    config = ResearchLoopConfig(max_followup_tasks_per_round=99)
    assert config.max_followup_tasks_per_round == MAX_FOLLOWUP_TASKS_HARD_CAP == 5


def test_duplicate_followup_queries_and_tasks_are_deduplicated():
    plan = make_plan()
    q1 = plan.sub_questions[0].question
    gap_one = "gap one needs details"
    gap_two = "gap two needs details"
    context = ResearchContext(question="Explain alpha beta gamma.", plan=plan)
    context.gap_parents = {gap_one: q1, gap_two: q1}
    context.queries_used = ["previously searched words"]
    assessment = CoverageAssessment(round_number=1)
    assessment.open_gaps = [gap_one, gap_two]
    store = EvidenceStore()

    proposals = [
        proposal(
            parent="sq_1",
            gap=gap_one,
            query="first unique investigation query",
            objective="Find alpha evidence detail",
            reason="gap",
        ),
        # Same objective (different gap/query): duplicate task.
        proposal(
            parent="sq_1",
            gap=gap_two,
            query="second unique investigation query",
            objective="Find alpha evidence detail",
            reason="gap",
        ),
        # Same query as the first accepted proposal: duplicate query.
        proposal(
            parent="sq_1",
            gap=gap_two,
            query="first unique investigation query",
            objective="Find beta evidence detail",
            reason="gap",
        ),
        # Repeats a query already used by research: duplicate query.
        proposal(
            parent="sq_1",
            gap=gap_two,
            query="previously searched words",
            objective="Find gamma evidence detail",
            reason="gap",
        ),
    ]

    validation = validate_follow_up_tasks(
        proposals,
        assessment=assessment,
        context=context,
        store=store,
        round_number=1,
        max_tasks=5,
    )

    assert [task.objective for task in validation.tasks] == [
        "Find alpha evidence detail"
    ]
    assert validation.duplicates == 3
    reasons = [item["reason"] for item in validation.rejected]
    assert reasons == ["duplicate_task", "duplicate_query", "duplicate_query"]


def test_more_valid_tasks_than_the_cap_are_counted_not_accepted():
    plan = make_plan()
    q1, q2, q3 = [sub.question for sub in plan.sub_questions]
    gaps = [f"distinct recorded gap number {index}" for index in range(7)]
    parents = [q1, q2, q3, q1, q2, q3, q1]
    context = ResearchContext(question="q", plan=plan)
    context.gap_parents = {
        gap: parent for gap, parent in zip(gaps, parents)
    }
    assessment = CoverageAssessment(round_number=1)
    assessment.open_gaps = list(gaps)
    store = EvidenceStore()
    proposals = [
        proposal(
            parent=f"sq_{(index % 3) + 1}",
            gap=gap,
            query=f"zebra{index} quartz{index} distinct evidence phrase",
            objective=f"Investigate distinct gap number {index}",
            reason="gap",
            priority=index % 5 + 1,
        )
        for index, gap in enumerate(gaps)
    ]

    validation = validate_follow_up_tasks(
        proposals,
        assessment=assessment,
        context=context,
        store=store,
        round_number=1,
        max_tasks=99,
    )

    assert len(validation.tasks) == 5
    assert validation.capped == 2
    assert validation.rejected == []
    assert [task.priority for task in validation.tasks] == sorted(
        task.priority for task in validation.tasks
    )


def test_followup_query_cannot_contain_urls_or_search_operators():
    plan = make_plan()
    q1 = plan.sub_questions[0].question
    gap = "recorded gap needing search"
    context = ResearchContext(question="q", plan=plan)
    context.gap_parents = {gap: q1}
    assessment = CoverageAssessment(round_number=1)
    assessment.open_gaps = [gap]
    store = EvidenceStore()

    bad_queries = [
        "https://evil.example/research",
        "www.evil.example/research",
        "site:evil.example alpha research",
        "alpha NOT beta research",
        "alpha -beta research",
    ]
    proposals = [
        proposal(
            parent="sq_1",
            gap=gap,
            query=query,
            objective=f"Investigate query variant {index}",
            reason="gap",
        )
        for index, query in enumerate(bad_queries)
    ]
    proposals.append(
        proposal(
            parent="sq_1",
            gap=gap,
            query="alpha objective url check",
            objective="Read https://evil.example/page directly",
            reason="gap",
        )
    )

    validation = validate_follow_up_tasks(
        proposals,
        assessment=assessment,
        context=context,
        store=store,
        round_number=1,
        max_tasks=5,
    )

    assert validation.tasks == []
    reasons = [item["reason"] for item in validation.rejected]
    assert reasons == ["invalid_query"] * len(bad_queries) + ["invalid_objective"]


def test_planner_rejections_stop_with_no_useful_followups(monkeypatch):
    plan = make_plan()
    gap = "alpha gap with no useful search"
    q1 = plan.sub_questions[0].question

    def handler(task, round_index):
        if task.question == q1:
            return make_result(task, gaps=[gap])
        return make_result(task)

    def planner_handler(**kwargs):
        return FollowUpPlanningOutcome(
            proposals=[
                proposal(
                    parent="sq_1",
                    gap=gap,
                    query="alpha overview features",  # repeats the initial query
                    objective="Find alpha gap details",
                    reason="gap",
                )
            ]
        )

    tracer = Tracer("loop-rejected")
    controller, states, judged, scanned, planner = build_controller(
        monkeypatch,
        handler,
        planner_handler=planner_handler,
        tracer=tracer,
    )

    result = asyncio.run(controller.run("Explain alpha beta gamma.", plan))

    assert result.stop_reason == "no_useful_followups"
    assert result.partial is True
    assert "duplicate_query" in result.stop_detail
    assert len(result.rounds) == 1
    assert result.rounds[0].status == "completed"
    assert len(planner.calls) == 1
    assert len(states["calls"]) == 1
    planning_span = next(
        item for item in tracer.spans if item.name == "follow_up_planning"
    )
    assert planning_span.attributes["decision"] == "no_useful_followups"
    assert planning_span.attributes["proposed"] == 1
    assert planning_span.attributes["accepted"] == 0
    assert planning_span.attributes["rejected"] == 1
    assert planning_span.attributes["rejection_reasons"] == {
        "duplicate_query": 1
    }


def test_contradiction_creates_a_targeted_follow_up(monkeypatch):
    plan = make_plan()

    def conflict_factory(items, call_number):
        if call_number != 1 or len(items) < 2:
            return []
        return [
            Contradiction(
                ids=[items[0].id, items[1].id],
                why="the two sources disagree",
            )
        ]

    def planner_handler(*, assessment, **kwargs):
        assert len(assessment.contradictions) == 1
        evidence_id = assessment.contradictions[0]["ids"][0]
        return FollowUpPlanningOutcome(
            proposals=[
                proposal(
                    parent="sq_1",
                    gap="sources disagree about alpha behavior",
                    query="alpha independent conflict evidence",
                    objective="Resolve the alpha contradiction",
                    reason="unresolved_conflict",
                    evidence_id=evidence_id,
                    priority=1,
                )
            ]
        )

    controller, states, judged, scanned, planner = build_controller(
        monkeypatch,
        lambda task, round_index: make_result(task),
        planner_handler=planner_handler,
        conflict_factory=conflict_factory,
    )

    result = asyncio.run(controller.run("Explain alpha beta gamma.", plan))

    assert result.stop_reason == "coverage_sufficient"
    assert len(result.rounds) == 2
    conflict_task = result.context.follow_up_tasks[0]
    assert conflict_task.reason == "unresolved_conflict"
    assert conflict_task.evidence_id is not None
    assert conflict_task.parent_subquestion_id == "sq_1"
    assert conflict_task.evidence_id in result.rounds[0].coverage.contradictions[0]["ids"]
    assert result.rounds[0].terminal_reason == "continued"
    assert result.rounds[1].kind == "follow_up"
    assert result.rounds[1].terminal_reason == "coverage_sufficient"
    assert scanned[0] and len(scanned[0]) == 3
    assert len(scanned[1]) == 4


def test_unsupported_and_partial_claims_target_followups_without_changing_verdicts(
    monkeypatch,
):
    plan = make_plan()
    q1, q2, q3 = [sub.question for sub in plan.sub_questions]
    claims = {
        q1: "Alpha requires manual tuning.",
        q2: "Beta works only offline.",
        q3: "Gamma is always enabled.",
    }

    def handler(task, round_index):
        if round_index == 1:
            return make_result(task, claim=claims[task.question])
        return make_result(task)

    def planner_handler(*, store, **kwargs):
        by_claim = {item.claim: item for item in store.items}
        unsupported = by_claim[claims[q1]]
        partial = by_claim[claims[q2]]
        assert unsupported.support == "unsupported"
        assert partial.support == "partial"
        return FollowUpPlanningOutcome(
            proposals=[
                proposal(
                    parent="sq_1",
                    gap="alpha tuning claim is unsupported",
                    query="alpha manual tuning independent benchmark",
                    objective="Find independent evidence on alpha tuning",
                    reason="unsupported_claim",
                    evidence_id=unsupported.id,
                    priority=1,
                ),
                proposal(
                    parent="sq_2",
                    gap="beta offline claim is only partially supported",
                    query="beta offline operation independent analysis",
                    objective="Find independent evidence on beta offline use",
                    reason="partial_claim",
                    evidence_id=partial.id,
                    priority=2,
                ),
            ]
        )

    controller, states, judged, scanned, planner = build_controller(
        monkeypatch,
        handler,
        planner_handler=planner_handler,
        verdict_by_claim={
            claims[q1]: "unsupported",
            claims[q2]: "partial",
        },
    )

    result = asyncio.run(controller.run("Explain alpha beta gamma.", plan))

    assert result.stop_reason == "max_rounds"
    assert result.partial is True
    assert len(result.rounds) == 2
    assert [task.reason for task in result.context.follow_up_tasks] == [
        "unsupported_claim",
        "partial_claim",
    ]
    old_alpha_id = result.context.follow_up_tasks[0].evidence_id
    old_beta_id = result.context.follow_up_tasks[1].evidence_id
    assert old_alpha_id is not None and old_beta_id is not None
    assert result.store.get(old_alpha_id).support == "unsupported"
    assert result.store.get(old_beta_id).support == "partial"
    assert old_alpha_id in result.latest_coverage.unsupported_claims
    assert old_beta_id in result.latest_coverage.partial_claims
    citable_ids = {item.id for item in result.store.citable()}
    assert old_alpha_id not in citable_ids
    # A partial claim stays citable (the writer hedges it) and its verdict is
    # never rewritten by the follow-up round.
    assert old_beta_id in citable_ids
    assert result.store.get(old_beta_id).support == "partial"
    round_one_ids = set(judged[0])
    new_items = [
        item for item in result.store.items if item.id not in round_one_ids
    ]
    assert len(new_items) == 2
    assert all(item.support == "supported" for item in new_items)
    assert states["calls"][1] == [
        "Find independent evidence on alpha tuning",
        "Find independent evidence on beta offline use",
    ]
    assert len(judged) == 2
    assert len(scanned) == 2


def test_validation_rejects_untraceable_and_mismatched_followups():
    plan = make_plan()
    q1, q2, q3 = [sub.question for sub in plan.sub_questions]
    store = EvidenceStore()

    url1 = "https://docs.python.org/3/library/alpha.html"
    text1 = "Supported alpha reference text."
    store.register_source(url1, text1)
    supported = store.add(
        claim="Alpha is supported.", quote=text1, url=url1, sub_question=q1
    )
    assert supported is not None
    supported.support = "supported"

    url2 = "https://docs.python.org/3/library/alpha-extra.html"
    text2 = "Unsupported alpha reference text."
    store.register_source(url2, text2)
    unsupported = store.add(
        claim="Alpha claim lacks support.",
        quote=text2,
        url=url2,
        sub_question=q1,
    )
    assert unsupported is not None
    unsupported.support = "unsupported"

    url3 = "https://docs.python.org/3/library/beta.html"
    text3 = "Partial beta reference text."
    store.register_source(url3, text3)
    partial = store.add(
        claim="Beta claim is partly supported.",
        quote=text3,
        url=url3,
        sub_question=q2,
    )
    assert partial is not None
    partial.support = "partial"

    context = ResearchContext(question="q", plan=plan)
    context.gap_parents = {"recorded gap about alpha": q1}
    assessment = CoverageAssessment(round_number=1)
    assessment.open_gaps = ["recorded gap about alpha"]
    assessment.missing_perspectives = [
        f"only one source domain (docs.python.org) covers: {q1}"
    ]
    assessment.contradictions = [
        {"ids": [supported.id, unsupported.id], "why": "they disagree"}
    ]

    proposals = [
        proposal(
            parent="sq_1",
            gap="invented gap that was never recorded",
            query="zebra invented gap search",
            objective="Investigate invented gap",
            reason="gap",
        ),
        proposal(
            parent="sq_1",
            gap="claim lacks support",
            query="quartz missing evidence query",
            objective="Investigate missing evidence",
            reason="unsupported_claim",
        ),
        proposal(
            parent="sq_1",
            gap="claim lacks support",
            query="mango unknown evidence query",
            objective="Investigate unknown evidence",
            reason="unsupported_claim",
            evidence_id="ev_missing",
        ),
        proposal(
            parent="sq_1",
            gap="claim lacks support",
            query="velvet supported claim query",
            objective="Investigate supported claim",
            reason="unsupported_claim",
            evidence_id=supported.id,
        ),
        proposal(
            parent="sq_1",
            gap="claim is partial",
            query="harbor partial parent mismatch",
            objective="Investigate mismatched partial parent",
            reason="partial_claim",
            evidence_id=partial.id,
        ),
        proposal(
            parent="sq_2",
            gap="claim lacks support",
            query="canyon unsupported parent mismatch",
            objective="Investigate mismatched unsupported parent",
            reason="unsupported_claim",
            evidence_id=unsupported.id,
        ),
        proposal(
            parent="sq_1",
            gap="conflict between claims",
            query="glacier conflict evidence query",
            objective="Investigate outside conflict",
            reason="unresolved_conflict",
            evidence_id=partial.id,
        ),
        proposal(
            parent="sq_1",
            gap="conflict between claims",
            query="meadow conflict identifier query",
            objective="Investigate missing conflict id",
            reason="unresolved_conflict",
        ),
        proposal(
            parent="sq_2",
            gap="recorded gap about alpha",
            query="forest gap parent mismatch",
            objective="Investigate mismatched gap parent",
            reason="gap",
        ),
        proposal(
            parent="sq_9",
            gap="recorded gap about alpha",
            query="island unknown parent query",
            objective="Investigate unknown parent",
            reason="gap",
        ),
        proposal(
            parent="sq_2",
            gap="not a recorded missing perspective",
            query="desert missing perspective gap",
            objective="Investigate unknown perspective",
            reason="missing_perspective",
        ),
    ]

    validation = validate_follow_up_tasks(
        proposals,
        assessment=assessment,
        context=context,
        store=store,
        round_number=1,
        max_tasks=5,
    )

    assert validation.tasks == []
    by_index = {item["index"]: item["reason"] for item in validation.rejected}
    assert by_index == {
        "0": "untraceable_gap",
        "1": "missing_evidence_id",
        "2": "unknown_evidence",
        "3": "claim_not_unsupported",
        "4": "parent_mismatch",
        "5": "parent_mismatch",
        "6": "missing_conflict_evidence",
        "7": "missing_conflict_evidence",
        "8": "parent_mismatch",
        "9": "unknown_parent",
        "10": "untraceable_gap",
    }


def test_validation_accepts_uncovered_subquestion_and_missing_perspective():
    plan = make_plan()
    q1, q2 = [sub.question for sub in plan.sub_questions[:2]]
    context = ResearchContext(question="q", plan=plan)
    assessment = CoverageAssessment(round_number=1)
    assessment.uncovered_subquestions = [q2]
    assessment.missing_perspectives = [
        f"only one source domain (docs.python.org) covers: {q1}"
    ]
    store = EvidenceStore()
    proposals = [
        proposal(
            parent="sq_2",
            gap=q2,
            query="beta independent coverage search",
            objective="Find beta coverage evidence",
            reason="uncovered_subquestion",
        ),
        proposal(
            parent="sq_1",
            gap=assessment.missing_perspectives[0],
            query="alpha second perspective research",
            objective="Find a second alpha source",
            reason="missing_perspective",
        ),
    ]

    validation = validate_follow_up_tasks(
        proposals,
        assessment=assessment,
        context=context,
        store=store,
        round_number=1,
        max_tasks=5,
    )

    assert [task.reason for task in validation.tasks] == [
        "uncovered_subquestion",
        "missing_perspective",
    ]
    assert [task.parent_subquestion_id for task in validation.tasks] == [
        "sq_2",
        "sq_1",
    ]
    assert validation.tasks[1].gap == assessment.missing_perspectives[0]


# --------------------------------------------------------------------------- #
# Evidence accumulation and verification
# --------------------------------------------------------------------------- #
def test_duplicate_urls_and_findings_are_not_new_independent_evidence(monkeypatch):
    plan = make_plan()
    q1, q3 = plan.sub_questions[0].question, plan.sub_questions[2].question
    shared_url = "https://docs.python.org/3/library/shared.html"
    shared_text = "Shared evidence text used by more than one task."
    shared_claim = "Shared evidence supports both tasks."
    gap = "gamma has no documentation yet"
    objective = "Find gamma documentation"

    def handler(task, round_index):
        if task.question == objective:
            # Same URL and quote as round one: must not become new evidence.
            return make_result(
                task,
                url=shared_url,
                text=shared_text,
                claim=shared_claim,
                gaps=[gap],
            )
        if task.question == q1:
            return make_result(
                task, url=shared_url, text=shared_text, claim=shared_claim
            )
        if task.question == q3:
            return SubAgentResult(
                question=task.question,
                search_query=task.search_query,
                gaps=[gap],
            )
        # Second task repeats the exact same finding and source URL.
        return make_result(
            task, url=shared_url, text=shared_text, claim=shared_claim
        )

    def planner_handler(**kwargs):
        return FollowUpPlanningOutcome(
            proposals=[
                proposal(
                    parent="sq_3",
                    gap=gap,
                    query="gamma documentation missing coverage",
                    objective=objective,
                    reason="gap",
                )
            ]
        )

    controller, states, judged, scanned, planner = build_controller(
        monkeypatch,
        handler,
        planner_handler=planner_handler,
    )

    result = asyncio.run(controller.run("Explain alpha beta gamma.", plan))

    assert len(result.rounds) == 2
    first, second = result.rounds
    assert first.new_sources == 1
    assert first.new_evidence == 1
    assert first.duplicate_findings == 1
    assert first.duplicate_sources == 1
    assert second.new_sources == 0
    assert second.new_evidence == 0
    assert second.duplicate_sources >= 1
    assert result.stop_reason == "max_rounds"
    assert result.partial is True
    assert len(result.store.items) == 1
    stats = result.store.stats()
    assert stats["evidence_kept"] == 1
    assert stats["duplicates_exact"] == 2
    assert len(judged) == 1  # duplicate evidence never gets re-judged
    assert gap in result.context.gaps
    assert result.context.resolved_gaps == []
    assert planner.calls


def test_incremental_verification_judges_only_new_items_and_ids_are_unique(
    monkeypatch,
):
    plan = make_plan()
    q1 = plan.sub_questions[0].question
    gap = "alpha needs a second source"
    objective = "Find a second alpha source"

    def handler(task, round_index):
        worker_usage = Usage(total_tokens=10)
        if round_index == 1 and task.question == q1:
            return make_result(task, gaps=[gap], usage=worker_usage)
        return make_result(task, usage=worker_usage)

    def planner_handler(**kwargs):
        return FollowUpPlanningOutcome(
            proposals=[
                proposal(
                    parent="sq_1",
                    gap=gap,
                    query="alpha second source evidence",
                    objective=objective,
                    reason="gap",
                )
            ],
            usage=Usage(total_tokens=5),
        )

    controller, states, judged, scanned, planner = build_controller(
        monkeypatch,
        handler,
        planner_handler=planner_handler,
        judge_usage_factory=lambda count: Usage(total_tokens=count),
    )

    result = asyncio.run(controller.run("Explain alpha beta gamma.", plan))

    assert len(result.rounds) == 2
    assert len(judged) == 2
    assert len(judged[0]) == 3
    assert len(judged[1]) == 1
    assert set(judged[0]).isdisjoint(judged[1])
    all_ids = [item.id for item in result.store.items]
    assert len(all_ids) == 4
    assert len(set(all_ids)) == 4
    assert set(all_ids) == set(judged[0]) | set(judged[1])
    assert set(judged[1]) == set(all_ids) - set(judged[0])
    # Conflict scan sees the accumulated verified evidence.
    assert [len(call) for call in scanned] == [3, 4]
    assert set(scanned[1]) == set(all_ids)
    assert set(result.verification.judgements) == set(all_ids)
    assert result.verification.errors == {}
    # Usage includes worker, judge, conflict and follow-up planner calls.
    assert result.usage.total_tokens == 3 * 10 + 3 + 5 + 10 + 1
    assert len(planner.calls) == 1


def test_gap_is_not_resolved_without_new_verified_evidence(monkeypatch):
    plan = make_plan()
    q1 = plan.sub_questions[0].question
    gap = "alpha gap still open"
    objective = "Find alpha open gap evidence"

    def handler(task, round_index):
        if round_index == 1 and task.question == q1:
            return make_result(task, gaps=[gap])
        if task.question == objective:
            return make_result(
                task,
                claim="Alpha gap claim remains unsupported.",
            )
        return make_result(task)

    def planner_handler(**kwargs):
        return FollowUpPlanningOutcome(
            proposals=[
                proposal(
                    parent="sq_1",
                    gap=gap,
                    query="alpha still open gap research",
                    objective=objective,
                    reason="gap",
                )
            ]
        )

    controller, states, judged, scanned, planner = build_controller(
        monkeypatch,
        handler,
        planner_handler=planner_handler,
        verdict_by_claim={"Alpha gap claim remains unsupported.": "unsupported"},
    )

    result = asyncio.run(controller.run("Explain alpha beta gamma.", plan))

    assert result.stop_reason == "max_rounds"
    assert result.partial is True
    assert len(result.rounds) == 2
    assert gap in result.context.gaps
    assert result.context.resolved_gaps == []
    assert result.latest_coverage.open_gaps == [gap]
    assert gap in result.stop_detail


# --------------------------------------------------------------------------- #
# Stopping policy and budgets
# --------------------------------------------------------------------------- #
def test_max_rounds_stop_reason_and_one_round_configuration(monkeypatch):
    plan = make_plan()
    q1 = plan.sub_questions[0].question
    gap_one = "first gap needing evidence"
    gap_two = "second gap needing evidence"
    objective = "Find evidence for first gap"

    def handler(task, round_index):
        if round_index == 1 and task.question == q1:
            return make_result(task, gaps=[gap_one])
        if task.question == objective:
            return make_result(task, gaps=[gap_two])
        return make_result(task)

    def planner_handler(**kwargs):
        return FollowUpPlanningOutcome(
            proposals=[
                proposal(
                    parent="sq_1",
                    gap=gap_one,
                    query="first gap evidence search words",
                    objective=objective,
                    reason="gap",
                )
            ]
        )

    controller, states, judged, scanned, planner = build_controller(
        monkeypatch,
        handler,
        planner_handler=planner_handler,
        config=ResearchLoopConfig(max_rounds=2),
    )

    result = asyncio.run(controller.run("Explain alpha beta gamma.", plan))

    assert result.stop_reason == "max_rounds"
    assert result.complete is False and result.partial is True
    assert len(result.rounds) == 2
    assert result.rounds[1].terminal_reason == "max_rounds"
    assert result.context.resolved_gaps == [gap_one]
    assert result.context.gaps == [gap_two]
    assert len(planner.calls) == 1
    assert "reached 2 round(s)" in result.stop_detail

    # Configuring max_rounds=1 reproduces the one-pass lifecycle: no follow-up
    # planning even when coverage is insufficient.
    one_round_controller, states_one, _, _, planner_one = build_controller(
        monkeypatch,
        handler,
        planner_handler=planner_handler,
        config=ResearchLoopConfig(max_rounds=1),
    )
    one_round = asyncio.run(
        one_round_controller.run("Explain alpha beta gamma.", plan)
    )
    assert one_round.stop_reason == "max_rounds"
    assert len(one_round.rounds) == 1
    assert planner_one.calls == []
    assert len(states_one["calls"]) == 1


@pytest.mark.parametrize(
    "config,usage,expected_reason,detail_part",
    [
        (
            ResearchLoopConfig(max_tokens=50),
            Usage(prompt_tokens=50, completion_tokens=50, total_tokens=100),
            "token_budget",
            "cap 50",
        ),
        (
            ResearchLoopConfig(max_cost_usd=0.01),
            Usage(prompt_tokens=10, completion_tokens=10, total_tokens=20, cost_usd=0.02),
            "cost_budget",
            "exceeds cap",
        ),
    ],
)
def test_token_and_cost_budgets_stop_partially(
    monkeypatch, config, usage, expected_reason, detail_part
):
    plan = make_plan()
    controller, states, judged, scanned, planner = build_controller(
        monkeypatch,
        lambda task, round_index: make_result(task, usage=usage),
        config=config,
    )

    result = asyncio.run(controller.run("Explain alpha beta gamma.", plan))

    assert result.stop_reason == expected_reason
    assert result.partial is True
    assert result.complete is False
    assert len(result.rounds) == 1
    assert result.rounds[0].status == "budget_exhausted"
    assert result.rounds[0].terminal_reason == expected_reason
    assert detail_part in result.stop_detail
    assert len(result.store.citable()) == 3
    assert planner.calls == []


@pytest.mark.parametrize(
    "config,expected_reason,expected_detail",
    [
        (
            ResearchLoopConfig(
                max_sources=1, max_fetches=10, max_per_domain=10
            ),
            "source_limit",
            "unique source limit reached",
        ),
        (
            ResearchLoopConfig(
                max_sources=10, max_fetches=1, max_per_domain=10
            ),
            "fetch_limit",
            "fetch limit reached",
        ),
    ],
)
def test_source_and_fetch_limits_stop_mid_round(
    monkeypatch, config, expected_reason, expected_detail
):
    plan = make_plan()

    def handler(task, round_index):
        limits = current_limits()
        assert limits is not None
        url = f"https://docs.python.org/3/library/{_slug(task.question)}.html"
        check = limits.begin_fetch(url)
        if check.allowed:
            limits.complete_fetch(
                check.canonical_url,
                final_url=url,
                text=f"Page text for {task.question}",
            )
        return make_result(task, url=url)

    controller, states, judged, scanned, planner = build_controller(
        monkeypatch, handler, config=config
    )

    result = asyncio.run(controller.run("Explain alpha beta gamma.", plan))

    assert result.stop_reason == expected_reason
    assert result.partial is True
    assert len(result.rounds) == 1
    assert result.rounds[0].status == "budget_exhausted"
    assert result.rounds[0].terminal_reason == expected_reason
    assert expected_detail in result.stop_detail
    assert result.retrieval["fetches"] == 1
    assert result.retrieval["unique_sources"] == 1
    assert result.retrieval["blocked_fetches"] == 2
    assert result.retrieval["limit_hit"] == expected_reason
    assert planner.calls == []


def test_time_budget_cancels_round_and_keeps_partial_results_unjudged(monkeypatch):
    plan = make_plan()
    first_question = plan.sub_questions[0].question

    async def handler(task, round_index):
        if task.question == first_question:
            return make_result(task)
        await asyncio.sleep(10)
        return make_result(task)

    controller, states, judged, scanned, planner = build_controller(
        monkeypatch,
        handler,
        config=ResearchLoopConfig(time_budget_s=0.05),
    )

    result = asyncio.run(controller.run("Explain alpha beta gamma.", plan))

    assert result.stop_reason == "time_budget"
    assert result.partial is True
    assert result.complete is False
    assert len(result.rounds) == 1
    round_obj = result.rounds[0]
    assert round_obj.status == "budget_exhausted"
    assert round_obj.terminal_reason == "time_budget"
    assert len(round_obj.results) == 1  # completed worker result retained
    assert "time budget" in result.stop_detail
    assert judged == []  # no judge call past the deadline
    assert scanned == []
    assert planner.calls == []
    assert len(states["calls"]) == 1
    assert len(result.store.items) == 1
    item = result.store.items[0]
    assert item.support == "unjudged"
    assert result.store.citable() == []
    assert result.latest_coverage.unjudged_claims == [item.id]


def test_all_task_provider_errors_stop_with_provider_unavailable(monkeypatch):
    plan = make_plan()
    controller, states, judged, scanned, planner = build_controller(
        monkeypatch,
        lambda task, round_index: make_result(
            task, error="RuntimeError: provider 503"
        ),
    )

    result = asyncio.run(controller.run("Explain alpha beta gamma.", plan))

    assert result.stop_reason == "provider_unavailable"
    assert result.partial is True
    assert len(result.rounds) == 1
    assert result.rounds[0].status == "provider_error"
    assert result.rounds[0].terminal_reason == "provider_unavailable"
    assert "all 3 round task(s) failed" in result.stop_detail
    assert "RuntimeError: provider 503" in result.stop_detail
    assert len(result.store.items) == 0
    assert judged == [] and scanned == []
    assert planner.calls == []


@pytest.mark.parametrize(
    "mode,expected_reason,detail_part",
    [
        ("provider_outcome", "provider_unavailable", "follow-up planning failed"),
        ("planner_exception", "provider_unavailable", "RuntimeError: provider down"),
        ("invalid_plan", "followup_planning_failed", "invalid follow-up plan"),
    ],
)
def test_follow_up_planning_failures_are_explicit_and_bounded(
    monkeypatch, mode, expected_reason, detail_part
):
    plan = make_plan()
    q1 = plan.sub_questions[0].question
    gap = "alpha gap that needs planning"

    def handler(task, round_index):
        if task.question == q1:
            return make_result(task, gaps=[gap])
        return make_result(task)

    def planner_handler(**kwargs):
        if mode == "planner_exception":
            raise RuntimeError("provider down")
        if mode == "provider_outcome":
            return FollowUpPlanningOutcome(
                error="provider returned 503", provider_error=True
            )
        return FollowUpPlanningOutcome(
            error="model returned malformed JSON", provider_error=False
        )

    controller, states, judged, scanned, planner = build_controller(
        monkeypatch,
        handler,
        planner_handler=planner_handler,
    )

    result = asyncio.run(controller.run("Explain alpha beta gamma.", plan))

    assert result.stop_reason == expected_reason
    assert result.partial is True
    assert len(result.rounds) == 1
    assert result.rounds[0].status == "provider_error"
    assert result.rounds[0].terminal_reason == expected_reason
    assert detail_part in result.stop_detail
    assert len(planner.calls) == 1
    assert len(states["calls"]) == 1


# --------------------------------------------------------------------------- #
# Observability
# --------------------------------------------------------------------------- #
def test_adaptive_trace_spans_record_rounds_coverage_and_planning(monkeypatch):
    plan = make_plan()
    q1 = plan.sub_questions[0].question
    gap = "alpha has an open pricing question"
    objective = "Find alpha pricing detail"

    def handler(task, round_index):
        if round_index == 1 and task.question == q1:
            return make_result(task, gaps=[gap])
        return make_result(task)

    def planner_handler(**kwargs):
        return FollowUpPlanningOutcome(
            proposals=[
                proposal(
                    parent="sq_1",
                    gap=gap,
                    query="alpha pricing detail research",
                    objective=objective,
                    reason="gap",
                    priority=2,
                )
            ]
        )

    tracer = Tracer("loop-trace")
    controller, states, judged, scanned, planner = build_controller(
        monkeypatch,
        handler,
        planner_handler=planner_handler,
        tracer=tracer,
    )

    result = asyncio.run(controller.run("Explain alpha beta gamma.", plan))
    assert result.stop_reason == "coverage_sufficient"

    names = [item.name for item in tracer.spans]
    assert names.count("research_round") == 2
    assert names.count("coverage_assessment") == 2
    assert names.count("follow_up_planning") == 1

    round_spans = [item for item in tracer.spans if item.name == "research_round"]
    first, second = round_spans
    assert first.attributes["round_id"] == "round_1"
    assert first.attributes["round_number"] == 1
    assert first.attributes["round_kind"] == "initial"
    assert first.attributes["task_count"] == 3
    assert first.attributes["task_ids"] == ["sq_1", "sq_2", "sq_3"]
    assert first.attributes["status"] == "completed"
    assert first.attributes["terminal_reason"] == "continued"
    assert first.attributes["results"] == 3
    assert first.attributes["new_sources"] == 3
    assert first.attributes["new_evidence"] == 3
    assert first.attributes["unresolved_gaps"] == 1
    assert first.attributes["elapsed_s"] >= 0
    assert second.attributes["round_id"] == "round_2"
    assert second.attributes["round_kind"] == "follow_up"
    assert second.attributes["task_ids"] == ["fu_r1_1"]
    assert second.attributes["terminal_reason"] == "coverage_sufficient"
    assert second.attributes["new_sources"] == 1

    coverage_spans = [
        item for item in tracer.spans if item.name == "coverage_assessment"
    ]
    assert coverage_spans[0].attributes["round_number"] == 1
    assert coverage_spans[0].attributes["sufficient"] is False
    assert coverage_spans[0].attributes["open_gaps"] == [gap]
    assert coverage_spans[1].attributes["sufficient"] is True

    planning = next(
        item for item in tracer.spans if item.name == "follow_up_planning"
    )
    assert planning.attributes["decision"] == "continue"
    assert planning.attributes["proposed"] == 1
    assert planning.attributes["accepted"] == 1
    assert planning.attributes["rejected"] == 0
    assert planning.attributes["tasks"][0]["task_id"] == "fu_r1_1"
    assert planning.attributes["tasks"][0]["reason"] == "gap"
