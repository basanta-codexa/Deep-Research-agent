"""Schema-validated SSE events derived from adaptive research spans.

The existing stream sends generic ``span`` events. Adaptive research adds four
optional, backward-compatible event types derived from the controller's trace
attributes:

    round     research round started/completed (tasks, deltas, terminal reason)
    coverage  deterministic coverage assessment for a round
    follow_up follow-up planning decision and accepted/rejected counts
    stop      final research-loop stop reason and completion status

Older clients ignore unknown event types. Payloads are bounded, redacted, and
validated by Pydantic models; a malformed span is skipped rather than breaking
the stream.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from research_agent.redaction import redact_text


def _clip(value: Any, limit: int) -> str:
    if value is None:
        return ""
    return redact_text(str(value))[:limit]


def _int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    return default


def _float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    return default


def _bool_or_none(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _clip_list(value: Any, limit: int, max_items: int) -> list[str]:
    if not isinstance(value, list):
        return []
    return [_clip(item, limit) for item in value[:max_items]]


def _int_map(value: Any, max_items: int = 12) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    result: dict[str, int] = {}
    for key, item in list(value.items())[:max_items]:
        if isinstance(item, (int, float)) and not isinstance(item, bool):
            result[_clip(key, 60)] = int(item)
    return result


class RoundTaskEvent(BaseModel):
    task_id: str = Field(default="", max_length=64)
    question: str = Field(default="", max_length=300)
    search_query: str = Field(default="", max_length=240)
    why: str = Field(default="", max_length=240)
    kind: str = Field(default="", max_length=32)


class RoundEvent(BaseModel):
    type: Literal["round"] = "round"
    phase: Literal["start", "end"]
    round_id: str = Field(default="", max_length=64)
    round_number: int = Field(default=0, ge=0)
    kind: str = Field(default="", max_length=32)
    task_count: int = Field(default=0, ge=0)
    task_ids: list[str] = Field(default_factory=list, max_length=8)
    tasks: list[RoundTaskEvent] = Field(default_factory=list, max_length=8)
    status: str = Field(default="", max_length=32)
    terminal_reason: str = Field(default="", max_length=64)
    stop_detail: str = Field(default="", max_length=400)
    results: int = Field(default=0, ge=0)
    failed_results: int = Field(default=0, ge=0)
    new_sources: int = Field(default=0, ge=0)
    duplicate_sources: int = Field(default=0, ge=0)
    new_evidence: int = Field(default=0, ge=0)
    duplicate_findings: int = Field(default=0, ge=0)
    requests: int = Field(default=0, ge=0)
    tool_calls: int = Field(default=0, ge=0)
    tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0.0)
    elapsed_s: float | None = None
    coverage_sufficient: bool | None = None
    unresolved_gaps: int | None = None
    new_gaps: list[str] = Field(default_factory=list, max_length=8)
    gaps: list[str] = Field(default_factory=list, max_length=8)


class CoverageEvent(BaseModel):
    type: Literal["coverage"] = "coverage"
    round_number: int = Field(default=0, ge=0)
    sufficient: bool = False
    coverage_ratio: float = 0.0
    covered_count: int = Field(default=0, ge=0)
    total_subquestions: int = Field(default=0, ge=0)
    covered_subquestions: list[str] = Field(default_factory=list, max_length=8)
    uncovered_subquestions: list[str] = Field(default_factory=list, max_length=8)
    citable_claims: int = Field(default=0, ge=0)
    verified_claims: int = Field(default=0, ge=0)
    distinct_sources: int = Field(default=0, ge=0)
    distinct_domains: int = Field(default=0, ge=0)
    unresolved_claims: int = Field(default=0, ge=0)
    unsupported_claims: int = Field(default=0, ge=0)
    partial_claims: int = Field(default=0, ge=0)
    unjudged_claims: int = Field(default=0, ge=0)
    contradictions: int = Field(default=0, ge=0)
    open_gaps: list[str] = Field(default_factory=list, max_length=10)
    missing_perspectives: list[str] = Field(default_factory=list, max_length=10)
    insufficient_reasons: list[str] = Field(default_factory=list, max_length=10)


class FollowUpTaskEvent(BaseModel):
    task_id: str = Field(default="", max_length=64)
    parent_subquestion_id: str = Field(default="", max_length=64)
    parent_subquestion: str = Field(default="", max_length=300)
    objective: str = Field(default="", max_length=300)
    search_query: str = Field(default="", max_length=240)
    reason: str = Field(default="", max_length=64)
    gap: str = Field(default="", max_length=400)
    expected_evidence: str = Field(default="", max_length=240)
    priority: int = Field(default=3, ge=1, le=5)
    originating_round: int = Field(default=1, ge=0)
    evidence_id: str | None = Field(default=None, max_length=64)


class FollowUpEvent(BaseModel):
    type: Literal["follow_up"] = "follow_up"
    round_number: int = Field(default=0, ge=0)
    decision: str = Field(default="", max_length=64)
    proposed: int = Field(default=0, ge=0)
    accepted: int = Field(default=0, ge=0)
    rejected: int = Field(default=0, ge=0)
    duplicates: int = Field(default=0, ge=0)
    capped: int = Field(default=0, ge=0)
    rejection_reasons: dict[str, int] = Field(default_factory=dict)
    tasks: list[FollowUpTaskEvent] = Field(default_factory=list, max_length=8)
    error: str = Field(default="", max_length=400)


class StopEvent(BaseModel):
    type: Literal["stop"] = "stop"
    stop_reason: str = Field(max_length=64)
    stop_label: str = Field(default="", max_length=120)
    stop_detail: str = Field(default="", max_length=400)
    complete: bool = False
    partial: bool = True
    rounds_executed: int = Field(default=0, ge=0)
    fetches: int = Field(default=0, ge=0)
    unique_sources: int = Field(default=0, ge=0)
    max_sources: int | None = None
    max_fetches: int | None = None
    max_per_domain: int | None = None
    duplicate_urls: int = Field(default=0, ge=0)
    duplicate_content: int = Field(default=0, ge=0)
    blocked_fetches: int = Field(default=0, ge=0)
    limit_hit: str | None = Field(default=None, max_length=64)


def _round_event(phase: str, attrs: dict[str, Any]) -> dict[str, Any]:
    tasks: list[dict[str, Any]] = []
    raw_tasks = attrs.get("tasks")
    if isinstance(raw_tasks, list):
        for raw in raw_tasks[:8]:
            if not isinstance(raw, dict):
                continue
            tasks.append(
                {
                    "task_id": _clip(raw.get("task_id"), 64),
                    "question": _clip(raw.get("question"), 300),
                    "search_query": _clip(raw.get("search_query"), 240),
                    "why": _clip(raw.get("why"), 240),
                    "kind": _clip(raw.get("kind"), 32),
                }
            )
    elapsed = attrs.get("elapsed_s")
    return {
        "phase": phase,
        "round_id": _clip(attrs.get("round_id"), 64),
        "round_number": _int(attrs.get("round_number")),
        "kind": _clip(attrs.get("round_kind"), 32),
        "task_count": _int(attrs.get("task_count"), len(tasks)),
        "task_ids": _clip_list(attrs.get("task_ids"), 64, 8),
        "tasks": tasks,
        "status": _clip(attrs.get("status"), 32),
        "terminal_reason": _clip(attrs.get("terminal_reason"), 64),
        "stop_detail": _clip(attrs.get("stop_detail"), 400),
        "results": _int(attrs.get("results")),
        "failed_results": _int(attrs.get("failed_results")),
        "new_sources": _int(attrs.get("new_sources")),
        "duplicate_sources": _int(attrs.get("duplicate_sources")),
        "new_evidence": _int(attrs.get("new_evidence")),
        "duplicate_findings": _int(attrs.get("duplicate_findings")),
        "requests": _int(attrs.get("requests")),
        "tool_calls": _int(attrs.get("tool_calls")),
        "tokens": _int(attrs.get("tokens")),
        "cost_usd": max(0.0, _float(attrs.get("cost_usd"))),
        "elapsed_s": _float(elapsed) if isinstance(elapsed, (int, float)) else None,
        "coverage_sufficient": _bool_or_none(attrs.get("coverage_sufficient")),
        "unresolved_gaps": (
            _int(attrs.get("unresolved_gaps"))
            if attrs.get("unresolved_gaps") is not None
            else None
        ),
        "new_gaps": _clip_list(attrs.get("new_gaps"), 240, 8),
        "gaps": _clip_list(attrs.get("gaps"), 240, 8),
    }


def _coverage_event(attrs: dict[str, Any]) -> dict[str, Any]:
    return {
        "round_number": _int(attrs.get("round_number")),
        "sufficient": bool(attrs.get("sufficient", False)),
        "coverage_ratio": _float(attrs.get("coverage_ratio")),
        "covered_count": _int(attrs.get("covered_count")),
        "total_subquestions": _int(attrs.get("total_subquestions")),
        "covered_subquestions": _clip_list(
            attrs.get("covered_subquestions"), 300, 8
        ),
        "uncovered_subquestions": _clip_list(
            attrs.get("uncovered_subquestions"), 300, 8
        ),
        "citable_claims": _int(attrs.get("citable_claims")),
        "verified_claims": _int(attrs.get("verified_claims")),
        "distinct_sources": _int(attrs.get("distinct_sources")),
        "distinct_domains": _int(attrs.get("distinct_domains")),
        "unresolved_claims": _int(attrs.get("unresolved_claims")),
        "unsupported_claims": _int(attrs.get("unsupported_claims")),
        "partial_claims": _int(attrs.get("partial_claims")),
        "unjudged_claims": _int(attrs.get("unjudged_claims")),
        "contradictions": _int(attrs.get("contradictions")),
        "open_gaps": _clip_list(attrs.get("open_gaps"), 300, 10),
        "missing_perspectives": _clip_list(
            attrs.get("missing_perspectives"), 300, 10
        ),
        "insufficient_reasons": _clip_list(
            attrs.get("insufficient_reasons"), 240, 10
        ),
    }


def _follow_up_event(attrs: dict[str, Any]) -> dict[str, Any]:
    tasks: list[dict[str, Any]] = []
    raw_tasks = attrs.get("tasks")
    if isinstance(raw_tasks, list):
        for raw in raw_tasks[:8]:
            if not isinstance(raw, dict):
                continue
            priority = _int(raw.get("priority"), 3)
            tasks.append(
                {
                    "task_id": _clip(raw.get("task_id"), 64),
                    "parent_subquestion_id": _clip(
                        raw.get("parent_subquestion_id"), 64
                    ),
                    "parent_subquestion": _clip(
                        raw.get("parent_subquestion"), 300
                    ),
                    "objective": _clip(raw.get("objective"), 300),
                    "search_query": _clip(raw.get("search_query"), 240),
                    "reason": _clip(raw.get("reason"), 64),
                    "gap": _clip(raw.get("gap"), 400),
                    "expected_evidence": _clip(
                        raw.get("expected_evidence"), 240
                    ),
                    "priority": min(5, max(1, priority)),
                    "originating_round": max(
                        0, _int(raw.get("originating_round"), 1)
                    ),
                    "evidence_id": (
                        _clip(raw.get("evidence_id"), 64)
                        if raw.get("evidence_id")
                        else None
                    ),
                }
            )
    return {
        "round_number": _int(attrs.get("round_number")),
        "decision": _clip(attrs.get("decision"), 64),
        "proposed": _int(attrs.get("proposed")),
        "accepted": _int(attrs.get("accepted")),
        "rejected": _int(attrs.get("rejected")),
        "duplicates": _int(attrs.get("duplicates")),
        "capped": _int(attrs.get("capped")),
        "rejection_reasons": _int_map(attrs.get("rejection_reasons")),
        "tasks": tasks,
        "error": _clip(attrs.get("error"), 400),
    }


def _stop_event(attrs: dict[str, Any]) -> dict[str, Any]:
    retrieval = attrs.get("retrieval")
    if not isinstance(retrieval, dict):
        retrieval = {}
    return {
        "stop_reason": _clip(attrs.get("stop_reason"), 64),
        "stop_label": _clip(attrs.get("stop_label"), 120),
        "stop_detail": _clip(attrs.get("stop_detail"), 400),
        "complete": bool(attrs.get("complete", False)),
        "partial": bool(attrs.get("partial", True)),
        "rounds_executed": _int(attrs.get("rounds_executed")),
        "fetches": _int(retrieval.get("fetches")),
        "unique_sources": _int(retrieval.get("unique_sources")),
        "max_sources": (
            _int(retrieval.get("max_sources"))
            if retrieval.get("max_sources") is not None
            else None
        ),
        "max_fetches": (
            _int(retrieval.get("max_fetches"))
            if retrieval.get("max_fetches") is not None
            else None
        ),
        "max_per_domain": (
            _int(retrieval.get("max_per_domain"))
            if retrieval.get("max_per_domain") is not None
            else None
        ),
        "duplicate_urls": _int(retrieval.get("duplicate_urls")),
        "duplicate_content": _int(retrieval.get("duplicate_content")),
        "blocked_fetches": _int(retrieval.get("blocked_fetches")),
        "limit_hit": (
            _clip(retrieval.get("limit_hit"), 64)
            if retrieval.get("limit_hit")
            else None
        ),
    }


def adaptive_events(span: dict[str, Any]) -> list[dict[str, Any]]:
    """Derive optional adaptive SSE events from one span payload."""
    name = span.get("name")
    phase = span.get("phase")
    attrs = span.get("attributes")
    if not isinstance(attrs, dict):
        return []
    try:
        if name == "research_round" and phase in {"start", "end"}:
            event = RoundEvent.model_validate(
                _round_event(phase, attrs)
            ).model_dump(mode="json")
        elif name == "coverage_assessment" and phase == "end":
            event = CoverageEvent.model_validate(
                _coverage_event(attrs)
            ).model_dump(mode="json")
        elif name == "follow_up_planning" and phase == "end":
            event = FollowUpEvent.model_validate(
                _follow_up_event(attrs)
            ).model_dump(mode="json")
        elif (
            name == "research"
            and phase == "end"
            and attrs.get("adaptive")
            and attrs.get("stop_reason")
        ):
            event = StopEvent.model_validate(
                _stop_event(attrs)
            ).model_dump(mode="json")
        else:
            return []
    except ValidationError:
        return []
    return [event]
