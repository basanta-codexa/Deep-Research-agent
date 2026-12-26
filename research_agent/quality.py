"""Publication quality gate.

Internal consistency is not enough: a report can cite one real quote from one
blog and pass every existing check while being a thin brief. This gate decides
whether a finished report is publishable and whether it must be explicitly
labelled as limited.

Hard failures block publication:
  * too few distinct sources cited
  * too few cited claims / citable claims
  * too little sub-question coverage

Soft findings do not block publication but make the report explicitly
"limited" in the markdown, payload and UI:
  * partially supported or low-confidence cited claims
  * flagged conflicts between sources
  * only low-authority (aggregator/unknown) sources
  * uncovered sub-questions above the hard minimum
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from urllib.parse import urlsplit

from .authority import source_tier
from .evidence import EvidenceStore
from .planning import Plan
from .writer import Report


@dataclass(slots=True)
class QualityIssue:
    code: str
    detail: str


@dataclass(slots=True)
class QualityAssessment:
    status: str = "ok"  # "ok" | "limited" | "insufficient"
    ok: bool = True
    issues: list[QualityIssue] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    cited_sources: int = 0
    cited_claims: int = 0
    citable_claims: int = 0
    source_domains: int = 0

    subquestions_total: int = 0
    subquestions_covered: int = 0
    coverage: float = 1.0
    uncovered_subquestions: list[str] = field(default_factory=list)

    low_confidence_citations: int = 0
    partial_citations: int = 0
    aggregator_sources: int = 0
    primary_sources: int = 0
    community_sources: int = 0
    unknown_sources: int = 0
    conflicts: int = 0

    @property
    def limited(self) -> bool:
        return self.status == "limited"

    def to_dict(self) -> dict:
        return {
            **asdict(self),
            "limited": self.limited,
            "issues": [
                {"code": issue.code, "detail": issue.detail} for issue in self.issues
            ],
        }


def _host(url: str) -> str:
    return urlsplit(url).netloc.lower().removeprefix("www.")


def assess_quality(
    report: Report,
    store: EvidenceStore,
    *,
    plan: Plan | None = None,
    conflicts: int = 0,
    unresolved_multi_source: int = 0,
    removed_uncited: int = 0,
    min_sources: int = 2,
    min_cited_claims: int = 3,
    min_citable_claims: int = 3,
    min_subquestion_coverage: float = 0.5,
) -> QualityAssessment:
    """Pure assessment of a finished report plus its evidence store."""
    assessment = QualityAssessment()
    citable = store.citable()
    assessment.citable_claims = len(citable)

    cited_items = []
    seen_ids: set[str] = set()
    for evidence_id in report.cited_ids:
        if evidence_id in seen_ids:
            continue
        item = store.get(evidence_id)
        if item is None:
            continue
        seen_ids.add(evidence_id)
        cited_items.append(item)

    assessment.cited_claims = len(cited_items)
    urls = {item.url for item in cited_items}
    assessment.cited_sources = len(urls)
    assessment.source_domains = len({_host(url) for url in urls})

    tiers = [source_tier(url) for url in urls]
    assessment.primary_sources = tiers.count("primary")
    assessment.community_sources = tiers.count("community")
    assessment.aggregator_sources = tiers.count("aggregator")
    assessment.unknown_sources = tiers.count("unknown")

    assessment.low_confidence_citations = sum(
        1 for item in cited_items if item.confidence == "low"
    )
    assessment.partial_citations = sum(
        1 for item in cited_items if item.support == "partial"
    )
    assessment.conflicts = max(0, conflicts)

    if plan is not None and plan.sub_questions:
        assessment.subquestions_total = len(plan.sub_questions)
        covered = {
            sub_question
            for item in citable
            for sub_question in item.sub_questions
        }
        assessment.uncovered_subquestions = [
            sub.question for sub in plan.sub_questions if sub.question not in covered
        ]
        assessment.subquestions_covered = (
            assessment.subquestions_total - len(assessment.uncovered_subquestions)
        )
        assessment.coverage = (
            assessment.subquestions_covered / assessment.subquestions_total
        )

    if assessment.citable_claims < min_citable_claims:
        assessment.issues.append(
            QualityIssue(
                "insufficient_citable_claims",
                f"only {assessment.citable_claims} citable claim(s); "
                f"need at least {min_citable_claims}",
            )
        )
    if assessment.cited_claims < min_cited_claims:
        assessment.issues.append(
            QualityIssue(
                "insufficient_citations",
                f"report cites {assessment.cited_claims} claim(s); "
                f"need at least {min_cited_claims}",
            )
        )
    if assessment.cited_sources < min_sources:
        assessment.issues.append(
            QualityIssue(
                "insufficient_sources",
                f"report cites {assessment.cited_sources} distinct source(s); "
                f"need at least {min_sources}",
            )
        )
    if (
        assessment.subquestions_total
        and assessment.coverage < min_subquestion_coverage
    ):
        assessment.issues.append(
            QualityIssue(
                "insufficient_coverage",
                f"only {assessment.subquestions_covered}/"
                f"{assessment.subquestions_total} sub-questions have citable "
                f"evidence (need {min_subquestion_coverage:.0%})",
            )
        )

    if assessment.uncovered_subquestions:
        assessment.notes.append(
            "no citable evidence for: "
            + "; ".join(assessment.uncovered_subquestions[:4])
        )
    if assessment.low_confidence_citations:
        assessment.notes.append(
            f"{assessment.low_confidence_citations} cited claim(s) are marked "
            "low confidence"
        )
    if assessment.partial_citations:
        assessment.notes.append(
            f"{assessment.partial_citations} cited claim(s) are only partially "
            "supported by their quote"
        )
    if assessment.conflicts:
        assessment.notes.append(
            f"{assessment.conflicts} conflicting source pair(s) were flagged"
        )
    if unresolved_multi_source:
        assessment.notes.append(
            f"{unresolved_multi_source} important claim(s) still cite only "
            "one source after repair"
        )
    if removed_uncited:
        assessment.notes.append(
            f"{removed_uncited} uncited paragraph(s) were removed after repair"
        )
    if assessment.aggregator_sources:
        assessment.notes.append(
            f"{assessment.aggregator_sources} cited source(s) are tutorial "
            "aggregators"
        )
    if (
        assessment.cited_sources
        and assessment.primary_sources == 0
        and assessment.community_sources == 0
    ):
        assessment.notes.append(
            "no cited source is a primary or community source"
        )

    if assessment.issues:
        assessment.status = "insufficient"
        assessment.ok = False
    elif assessment.notes:
        assessment.status = "limited"
    return assessment


def _insert_note_before_references(markdown: str, note: str) -> str:
    marker = "\n## References"
    if marker in markdown:
        head, tail = markdown.split(marker, 1)
        return f"{head}\n\n{note}## References{tail}"
    return f"{markdown}\n\n{note}"


def add_quality_note(markdown: str, assessment: QualityAssessment) -> str:
    """Surface a limited/insufficient assessment in the published markdown."""
    if assessment.status == "ok":
        return markdown
    if assessment.issues:
        reasons = [issue.detail for issue in assessment.issues]
        label = "insufficient evidence"
    else:
        reasons = assessment.notes
        label = "limited evidence"
    note = (
        f"> **Evidence quality: {label}.** "
        + "; ".join(reasons)
        + ".\n\n"
    )
    return _insert_note_before_references(markdown, note)


def add_research_note(markdown: str, detail: str) -> str:
    """Explicitly label a report produced by an incomplete research loop."""
    cleaned = (detail or "").strip().rstrip(".")
    if not cleaned:
        return markdown
    note = f"> **Research incomplete.** {cleaned}.\n\n"
    return _insert_note_before_references(markdown, note)
