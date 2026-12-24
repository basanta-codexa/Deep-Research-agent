from __future__ import annotations

from research_agent.evidence import EvidenceStore
from research_agent.planning import Plan, SubQuestion
from research_agent.quality import QualityAssessment, add_quality_note, assess_quality
from research_agent.writer import Report

DOC = "https://docs.python.org/3/library/asyncio.html"
DOC2 = "https://peps.python.org/pep-0008/"
BLOG = "https://realpython.com/asyncio/"
SO = "https://stackoverflow.com/questions/1"


def make_store():
    store = EvidenceStore()
    for url, text in (
        (DOC, "Alpha sentence is quoted here."),
        (DOC2, "Beta sentence is quoted here."),
        (BLOG, "Gamma sentence is quoted here."),
        (SO, "Delta sentence is quoted here."),
    ):
        store.register_source(url, text)
    a = store.add(
        "Alpha claim",
        "Alpha sentence is quoted here.",
        DOC,
        sub_question="What is alpha?",
    )
    b = store.add(
        "Beta claim",
        "Beta sentence is quoted here.",
        DOC2,
        sub_question="What is beta?",
    )
    c = store.add(
        "Gamma claim",
        "Gamma sentence is quoted here.",
        BLOG,
        sub_question="What is gamma?",
    )
    d = store.add(
        "Delta claim",
        "Delta sentence is quoted here.",
        SO,
        sub_question="What is delta?",
    )
    assert a and b and c and d
    for item in (a, b, c, d):
        item.support = "supported"
    return store, a, b, c, d


def make_report(ids) -> Report:
    return Report(markdown="# T\n\nBody.", body="Body.", cited_ids=list(ids))


def make_plan() -> Plan:
    return Plan.model_construct(
        restated="Explain alpha and beta.",
        sub_questions=[
            SubQuestion(question="What is alpha?", search_query="alpha", why="x"),
            SubQuestion(question="What is beta?", search_query="beta", why="y"),
        ],
        assumptions=[],
    )


def test_quality_gate_fails_when_report_is_source_or_claim_thin():
    store, a, b, _, _ = make_store()
    report = make_report([a.id])
    plan = Plan.model_construct(
        restated="Explain alpha and more.",
        sub_questions=[
            SubQuestion(question="What is alpha?", search_query="alpha", why="x"),
            SubQuestion(question="What is missing one?", search_query="m1", why="y"),
            SubQuestion(question="What is missing two?", search_query="m2", why="z"),
        ],
        assumptions=[],
    )

    quality = assess_quality(report, store, plan=plan)

    assert quality.status == "insufficient"
    assert quality.ok is False
    codes = {issue.code for issue in quality.issues}
    assert "insufficient_sources" in codes
    assert "insufficient_citations" in codes
    assert "insufficient_coverage" in codes


def test_quality_gate_passes_with_multiple_sources_and_coverage():
    store, a, b, _, d = make_store()
    report = make_report([a.id, b.id, d.id])

    quality = assess_quality(report, store, plan=make_plan())

    assert quality.status == "ok"
    assert quality.ok is True
    assert quality.cited_sources == 3
    assert quality.cited_claims == 3
    assert quality.coverage == 1.0


def test_quality_marks_limited_for_weak_or_low_confidence_evidence():
    store, a, b, c, _ = make_store()
    a.support = "partial"
    c.confidence = "low"
    report = make_report([a.id, b.id, c.id])

    quality = assess_quality(report, store, plan=make_plan(), conflicts=1)

    assert quality.status == "limited"
    assert quality.ok is True
    assert quality.limited is True
    assert quality.partial_citations == 1
    assert quality.low_confidence_citations == 1
    assert quality.aggregator_sources == 1
    text = " ".join(quality.notes)
    assert "low confidence" in text
    assert "partially" in text
    assert "conflicting" in text
    assert "aggregator" in text


def test_quality_marks_limited_for_unresolved_single_source_claims():
    store, a, b, d, _ = make_store()
    report = make_report([a.id, b.id, d.id])

    quality = assess_quality(
        report, store, plan=make_plan(), unresolved_multi_source=1
    )

    assert quality.status == "limited"
    assert quality.ok is True
    text = " ".join(quality.notes)
    assert "still cite only one source after repair" in text


def test_quality_marks_limited_when_uncited_paragraphs_were_removed():
    store, a, b, d, _ = make_store()
    report = make_report([a.id, b.id, d.id])

    quality = assess_quality(report, store, plan=make_plan(), removed_uncited=1)

    assert quality.status == "limited"
    assert quality.ok is True
    assert "uncited paragraph(s) were removed after repair" in " ".join(
        quality.notes
    )


def test_quality_limited_note_is_inserted_before_references():
    assessment = QualityAssessment(
        status="limited", notes=["1 cited claim(s) are marked low confidence"]
    )
    markdown = "# Title\n\nBody.\n\n## References\n\n1. Source\n"

    updated = add_quality_note(markdown, assessment)

    assert "Evidence quality: limited evidence" in updated
    assert "low confidence" in updated
    assert updated.index("Evidence quality") < updated.index("## References")
