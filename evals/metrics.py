"""Metrics. Pure functions, no model, no network.

The rule that keeps this honest: **a metric that cannot disagree with you is not
a metric.** `citation_precision` is 1.0 by construction (the writer can only cite
ids that passed the gates), so it is reported as an *invariant*, not as a score.
It catches regressions, it does not measure quality. The numbers that can move
are support rate, coverage, keyword recall, cost and latency.

Averages are macro (per question, then averaged) so one 4,000-token outlier
cannot hide ten short failures.
"""

from __future__ import annotations

import random
from dataclasses import asdict, dataclass, field
from typing import Callable

from research_agent.redaction import redact_value

JUDGED_VERDICTS = ("supported", "partial", "unsupported", "contradicted")
BAD_SUPPORT = ("unsupported", "contradicted", "unjudged")


@dataclass(slots=True)
class RunRecord:
    item_id: str
    category: str
    question: str
    ok: bool = False
    error: str | None = None
    duration_s: float = 0.0
    stage_errors: dict[str, str] = field(default_factory=dict)

    evidence_total: int = 0
    evidence_verified: int = 0
    evidence_citable: int = 0
    evidence_cited: int = 0
    evidence_unused: int = 0
    support: dict[str, int] = field(default_factory=dict)
    contradictions: int = 0

    citations: int = 0
    # Persisted so an offline re-judge can re-score exactly the claims that
    # made it into the report, not only the whole evidence store.
    cited_ids: list[str] = field(default_factory=list)
    unsupported_citations: int = 0
    words: int = 0
    report_ok: bool = False
    writer_repaired: bool | None = None
    writer_errors: list[str] = field(default_factory=list)

    keyword_hits: list[str] = field(default_factory=list)
    keyword_misses: list[str] = field(default_factory=list)
    misconception_hits: list[str] = field(default_factory=list)

    tokens_prompt: int = 0
    tokens_completion: int = 0
    tokens_total: int = 0
    # None means "not measured"; a free tier is 0.0. Do not conflate the two.
    cost_usd: float | None = None
    unpriced_models: list[str] = field(default_factory=list)
    timings: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return redact_value(asdict(self))

    @classmethod
    def from_dict(cls, payload: dict) -> "RunRecord":
        known = {f for f in cls.__slots__}
        return cls(**{key: value for key, value in payload.items() if key in known})


# --------------------------------------------------------------------------- #
# per-run metrics
# --------------------------------------------------------------------------- #
def judged(record: RunRecord) -> int:
    return sum(record.support.get(verdict, 0) for verdict in JUDGED_VERDICTS)


def support_rate(record: RunRecord) -> float:
    """Lenient support: partial counts as support, because it is not a rejection."""
    total = judged(record)
    if total == 0:
        return 0.0
    return (
        record.support.get("supported", 0) + record.support.get("partial", 0)
    ) / total


def strict_support_rate(record: RunRecord) -> float:
    """Strict support: only `supported` counts. Partial is not a pass.

    This is the number to quote when the claim is "the quote states what the
    report says". The lenient rate answers a weaker question: "is it at least
    related and not contradicted?"
    """
    total = judged(record)
    if total == 0:
        return 0.0
    return record.support.get("supported", 0) / total


def verified_rate(record: RunRecord) -> float:
    if record.evidence_total == 0:
        return 0.0
    return record.evidence_verified / record.evidence_total


def citation_precision(record: RunRecord) -> float:
    """Share of cited records that were citable. An invariant, not a score."""
    if record.citations == 0:
        return 0.0
    return (record.citations - record.unsupported_citations) / record.citations


def citation_coverage(record: RunRecord) -> float:
    """Share of citable evidence the writer actually used."""
    if record.evidence_citable == 0:
        return 0.0
    return record.evidence_cited / record.evidence_citable


def keyword_recall(record: RunRecord) -> float:
    total = len(record.keyword_hits) + len(record.keyword_misses)
    if total == 0:
        return 0.0
    return len(record.keyword_hits) / total


def successful(record: RunRecord) -> bool:
    return record.ok and record.report_ok and record.citations > 0


# --------------------------------------------------------------------------- #
# failure taxonomy
# --------------------------------------------------------------------------- #
# Order matters: the first matching bucket wins. `empty_draft` precedes
# `no_citations` because an empty draft also reports "no citations", and the
# empty draft is the cause, not the symptom.
FAILURE_KINDS = (
    "provider_unavailable",
    "timeout",
    "empty_draft",
    "no_citations",
    "uncited_prose",
    "quality_gate",
    "writer_contract",
    "stage_error",
    "pipeline_error",
    "unknown",
)

# Same account-level signals the eval runner uses to abort a batch. Kept here
# so the classifier and the fail-fast path cannot disagree.
PROVIDER_MARKERS = (
    "http 401",
    "http 402",
    "http 403",
    "http 429",
    "insufficient credits",
    "free-models-per-day",
    "rate limit",
    "payment required",
    "unauthorized",
)


def failure_text(record: RunRecord) -> str:
    parts = [record.error or "", *record.stage_errors.values(), *record.writer_errors]
    return " ".join(parts).lower()


def provider_unavailable(record: RunRecord) -> bool:
    text = failure_text(record)
    return any(marker in text for marker in PROVIDER_MARKERS)


def classify_failure(record: RunRecord) -> str | None:
    """Name why a record failed, using only what the artifact already stores.

    The string is a bucket, not a root cause: `provider_unavailable` says the
    account or quota failed, not which upstream returned what. The raw message
    stays in `record.error` and `writer_errors`.
    """
    if successful(record):
        return None

    if provider_unavailable(record):
        return "provider_unavailable"
    text = failure_text(record)
    if "timeout" in text or "timed out" in text:
        return "timeout"

    codes = [error.split(":", 1)[0].strip() for error in record.writer_errors]
    if "empty_draft" in codes:
        return "empty_draft"
    if "no_citations" in codes:
        return "no_citations"
    if "uncited_paragraph" in codes:
        return "uncited_prose"
    quality_codes = {
        "insufficient_sources",
        "insufficient_citations",
        "insufficient_citable_claims",
        "insufficient_coverage",
    }
    if any(code in quality_codes for code in codes):
        return "quality_gate"
    if record.writer_errors:
        return "writer_contract"

    if record.stage_errors:
        return "stage_error"
    if record.error:
        return "pipeline_error"
    if record.citations == 0 and not record.report_ok:
        return "no_citations"
    return "unknown"


def failure_counts(records: list[RunRecord]) -> dict[str, int]:
    """Only observed kinds, in a stable order. Empty means no failures."""
    counts: dict[str, int] = {}
    for record in records:
        kind = classify_failure(record)
        if kind is not None:
            counts[kind] = counts.get(kind, 0) + 1
    return {kind: counts[kind] for kind in FAILURE_KINDS if kind in counts}


# --------------------------------------------------------------------------- #
# aggregate
# --------------------------------------------------------------------------- #
def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _percentile(values: list[float], q: float) -> float:
    """Linear-interpolated percentile, q in [0, 1]."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = q * (len(ordered) - 1)
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    weight = position - low
    return ordered[low] * (1 - weight) + ordered[high] * weight


def _rate(records: list[RunRecord], fn) -> float:
    return _mean([1.0 if fn(record) else 0.0 for record in records])


def _repair_rate(records: list[RunRecord]) -> float | None:
    """None when the run predates the field: unknown is not 0%."""
    known = [record for record in records if record.writer_repaired is not None]
    if not known:
        return None
    return _mean([1.0 if record.writer_repaired else 0.0 for record in known])


def _precision(records: list[RunRecord]) -> float | None:
    citations = sum(record.citations for record in records)
    if citations == 0:
        return None
    bad = sum(record.unsupported_citations for record in records)
    return (citations - bad) / citations


# --------------------------------------------------------------------------- #
# uncertainty
# --------------------------------------------------------------------------- #
# The question is the sampling unit. Claims inside one report are correlated:
# a bad page can produce five bad claims at once, so resampling claims would
# pretend the run contains more independent evidence than it does.
CI_METRICS: dict[str, Callable[[list[RunRecord]], float | None]] = {
    "success_rate": lambda rows: _rate(rows, successful),
    "support_rate": lambda rows: _mean([support_rate(record) for record in rows]),
    "strict_support_rate": lambda rows: _mean(
        [strict_support_rate(record) for record in rows]
    ),
    "verified_rate": lambda rows: _mean([verified_rate(record) for record in rows]),
    "citation_precision": _precision,
    "citation_coverage": lambda rows: _mean(
        [citation_coverage(record) for record in rows]
    ),
    "keyword_recall": lambda rows: _mean([keyword_recall(record) for record in rows]),
    "misconception_rate": lambda rows: _rate(
        rows, lambda record: bool(record.misconception_hits)
    ),
    "mean_tokens": lambda rows: _mean(
        [float(record.tokens_total) for record in rows]
    ),
    "mean_seconds": lambda rows: _mean([record.duration_s for record in rows]),
}


def bootstrap_ci(
    records: list[RunRecord],
    metric: Callable[[list[RunRecord]], float | None],
    *,
    iterations: int = 2000,
    seed: int = 7,
    level: float = 0.95,
) -> tuple[float, float] | None:
    """Percentile cluster-bootstrap interval over questions.

    `None` means the metric was undefined for every resample (for example,
    citation precision when the report cited nothing). An undefined value is
    not zero, and it is not a confidence interval either.
    """
    if not records or iterations <= 0:
        return None
    rng = random.Random(seed)
    count = len(records)
    values: list[float] = []
    for _ in range(iterations):
        sample = [records[rng.randrange(count)] for _ in range(count)]
        value = metric(sample)
        if value is not None:
            values.append(float(value))
    if not values:
        return None
    alpha = (1.0 - level) / 2.0
    return (_percentile(values, alpha), _percentile(values, 1.0 - alpha))


def _bootstrap_cis(
    records: list[RunRecord], *, iterations: int, seed: int, level: float
) -> dict[str, list[float]]:
    intervals: dict[str, list[float]] = {}
    for key, metric in CI_METRICS.items():
        interval = bootstrap_ci(
            records, metric, iterations=iterations, seed=seed, level=level
        )
        if interval is not None:
            intervals[key] = [round(interval[0], 4), round(interval[1], 4)]
    return intervals


def summarize(
    records: list[RunRecord],
    *,
    bootstrap: bool = True,
    iterations: int = 2000,
    seed: int = 7,
    level: float = 0.95,
) -> dict:
    tokens = [float(record.tokens_total) for record in records]
    seconds = [record.duration_s for record in records]
    # A cost total is only a number if every record has a known price. One
    # unpriced model or one unmeasured record makes it "n/a", never a cheap lie.
    unpriced = sorted(
        {model for record in records for model in record.unpriced_models}
    )
    costs = [record.cost_usd for record in records]
    if unpriced or any(cost is None for cost in costs):
        total_cost = None
        mean_cost = None
    else:
        known = [cost for cost in costs if cost is not None]
        total_cost = round(sum(known), 6)
        mean_cost = _mean(known)
    judged_total = sum(judged(record) for record in records)
    summary = {
        "n": len(records),
        "success_rate": _rate(records, successful),
        "error_rate": _rate(records, lambda r: not r.ok),
        # A run with verification disabled has no support verdicts. That is
        # unknown, not 0%: the strict/lenient keys become n/a until a rejudge.
        "support_rate": (
            _mean([support_rate(record) for record in records])
            if judged_total
            else None
        ),
        "strict_support_rate": (
            _mean([strict_support_rate(record) for record in records])
            if judged_total
            else None
        ),
        "verified_rate": _mean([verified_rate(record) for record in records]),
        # Micro-averaged on purpose. Precision is a property of the citations,
        # not of the questions: a report that cited nothing has no precision,
        # and averaging a 0.0 for it would report a broken invariant that did
        # not break. Missing citations are visible in success_rate instead.
        "citation_precision": _precision(records),
        "citation_coverage": _mean(
            [citation_coverage(record) for record in records]
        ),
        "keyword_recall": _mean([keyword_recall(record) for record in records]),
        "misconception_rate": _rate(records, lambda r: bool(r.misconception_hits)),
        "repair_rate": _repair_rate(records),
        "mean_words": _mean([float(record.words) for record in records]),
        "mean_tokens": _mean(tokens),
        "p50_tokens": _percentile(tokens, 0.5),
        "p90_tokens": _percentile(tokens, 0.9),
        "mean_seconds": _mean(seconds),
        "total_tokens": int(sum(tokens)),
        "total_seconds": round(sum(seconds), 1),
        "total_cost_usd": total_cost,
        "mean_cost_usd": mean_cost,
        "unpriced_models": unpriced,
        "unsupported_citations": sum(r.unsupported_citations for r in records),
        "contradictions": sum(r.contradictions for r in records),
        "verdicts": {
            verdict: sum(r.support.get(verdict, 0) for r in records)
            for verdict in (
                "supported",
                "partial",
                "unsupported",
                "contradicted",
                "unjudged",
            )
        },
        "failures": failure_counts(records),
        "by_category": _by_category(records),
    }
    if bootstrap:
        intervals = _bootstrap_cis(
            records, iterations=iterations, seed=seed, level=level
        )
        for key in ("support_rate", "strict_support_rate"):
            if summary.get(key) is None:
                intervals.pop(key, None)
        summary["ci95"] = intervals
        summary["ci"] = {
            "method": "cluster bootstrap over questions",
            "level": level,
            "iterations": iterations,
            "seed": seed,
        }
    return summary


def _by_category(records: list[RunRecord]) -> dict[str, dict]:
    groups: dict[str, list[RunRecord]] = {}
    for record in records:
        groups.setdefault(record.category, []).append(record)
    result: dict[str, dict] = {}
    for category, group in sorted(groups.items()):
        has_judged = any(judged(record) for record in group)
        result[category] = {
            "n": len(group),
            "success_rate": _rate(group, successful),
            "support_rate": (
                _mean([support_rate(record) for record in group])
                if has_judged
                else None
            ),
            "strict_support_rate": (
                _mean([strict_support_rate(record) for record in group])
                if has_judged
                else None
            ),
            "mean_tokens": _mean([float(record.tokens_total) for record in group]),
        }
    return result


# --------------------------------------------------------------------------- #
# regression comparison (step 12 uses this)
# --------------------------------------------------------------------------- #
COMPARED = (
    "success_rate",
    "support_rate",
    "strict_support_rate",
    "verified_rate",
    "citation_coverage",
    "keyword_recall",
    "mean_tokens",
    "mean_seconds",
)


def compare(baseline: dict, candidate: dict) -> dict:
    """Diff two summaries and name the regressions, not just the numbers."""
    rows = []
    for key in COMPARED:
        before = baseline.get(key)
        after = candidate.get(key)
        if before is None or after is None:
            rows.append(
                {
                    "metric": key,
                    "baseline": None,
                    "candidate": None,
                    "delta": None,
                }
            )
            continue
        rows.append(
            {
                "metric": key,
                "baseline": round(float(before), 4),
                "candidate": round(float(after), 4),
                "delta": round(float(after) - float(before), 4),
            }
        )

    regressions: list[str] = []
    if candidate.get("unsupported_citations", 0) > 0:
        regressions.append(
            "unsupported citations appeared "
            f"({candidate['unsupported_citations']}): the citation invariant broke"
        )
    if baseline.get("citation_precision", 1.0) is not None and baseline.get(
        "citation_precision", 1.0
    ) >= 0.999 and (candidate.get("citation_precision") or 0.0) < 0.999:
        regressions.append("citation precision fell below 1.0")
    if baseline.get("success_rate", 0) - candidate.get("success_rate", 0) > 0.05:
        regressions.append(
            f"success rate dropped {baseline['success_rate']:.0%} -> "
            f"{candidate['success_rate']:.0%}"
        )
    before_support = baseline.get("support_rate")
    after_support = candidate.get("support_rate")
    if (
        before_support is not None
        and after_support is not None
        and before_support - after_support > 0.03
    ):
        regressions.append(
            f"support rate dropped {before_support:.0%} -> {after_support:.0%}"
        )
    return {"rows": rows, "regressions": regressions}


SUMMARY_METRICS = (
    ("success_rate", "success rate", "pct"),
    ("support_rate", "claim support (supported + partial)", "pct"),
    ("strict_support_rate", "strict claim support (supported only)", "pct"),
    ("keyword_recall", "keyword recall", "pct"),
    ("citation_coverage", "citation coverage", "pct"),
    ("citation_precision", "citation precision (invariant)", "pct"),
    ("misconception_rate", "misconception hits", "pct"),
    ("repair_rate", "writer repair turns", "pct"),
    ("mean_words", "words / report", "num"),
    ("mean_tokens", "tokens / question", "num"),
    ("mean_seconds", "seconds / question", "num"),
    ("mean_cost_usd", "cost / question", "money"),
)


def to_markdown(summary: dict, title: str = "Eval summary") -> str:
    lines = [f"# {title}", ""]
    lines.append(f"- questions: **{summary['n']}**")
    if summary.get("model"):
        lines.append(
            f"- model: `{summary['model']}` (judge: `{summary.get('judge_model', '')}`)"
        )
    lines.append(f"- total tokens: **{summary['total_tokens']:,}**")
    lines.append(f"- total time: **{summary['total_seconds']}s**")
    lines.append("")
    lines.append("| metric | value | 95% CI |")
    lines.append("| --- | --- | --- |")
    for key, label, kind in SUMMARY_METRICS:
        value = summary.get(key, 0)
        if value is None:
            lines.append(f"| {label} | n/a | - |")
            continue
        if kind == "pct":
            rendered = f"{value:.1%}"
        elif kind == "money":
            rendered = f"${value:.4f}"
        else:
            rendered = f"{value:.1f}"
        interval = (summary.get("ci95") or {}).get(key)
        if interval is None:
            ci = "-"
        else:
            low, high = interval
            if kind == "pct":
                ci = f"{low:.1%}-{high:.1%}"
            elif kind == "money":
                ci = f"${low:.4f}-${high:.4f}"
            else:
                ci = f"{low:.1f}-{high:.1f}"
        lines.append(f"| {label} | {rendered} | {ci} |")

    method = summary.get("ci") or {}
    if method:
        lines.append("")
        lines.append(
            f"CI: {method['method']} ({method['iterations']} resamples, "
            f"seed {method['seed']}, {method['level']:.0%})."
        )

    unpriced = summary.get("unpriced_models") or []
    if unpriced:
        lines.append("")
        lines.append(
            "cost excludes unpriced models: " + ", ".join(f"`{m}`" for m in unpriced)
        )
    elif summary.get("mean_cost_usd") is None:
        lines.append("")
        lines.append("cost was not measured in this run (no pricing at the time)")
    lines.append("")
    verdicts = summary.get("verdicts", {})
    if verdicts:
        lines.append(
            "judged claims: "
            + ", ".join(f"{name} {count}" for name, count in verdicts.items())
        )
        lines.append("")
    failures = summary.get("failures") or {}
    if failures:
        lines.append(
            "failures: "
            + ", ".join(f"{kind} {count}" for kind, count in failures.items())
        )
        lines.append("")
    lines.append("| category | n | success | support | tokens |")
    lines.append("| --- | --- | --- | --- | --- |")
    for category, row in summary.get("by_category", {}).items():
        support = row.get("support_rate")
        support_text = f"{support:.0%}" if support is not None else "n/a"
        lines.append(
            f"| {category} | {row['n']} | {row['success_rate']:.0%} | "
            f"{support_text} | {row['mean_tokens']:.0f} |"
        )
    return "\n".join(lines)
