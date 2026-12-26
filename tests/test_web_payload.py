from __future__ import annotations

import json

import pytest

from research_agent.evidence import EvidenceStore
from research_agent.llm import Usage
from research_agent.pipeline import PipelineResult
from research_agent.quality import QualityAssessment
from research_agent.research_loop import (
    CoverageAssessment,
    ResearchContext,
    ResearchLoopResult,
    ResearchRound,
)
from research_agent.verify import Contradiction, VerificationReport
from research_agent.writer import Report
from web.payload import build_payload

URL = "https://docs.python.org/3/glossary.html#term-global-interpreter-lock"
TEXT = (
    "The global interpreter lock, or GIL, is a mutex that protects access to "
    "Python objects. It prevents multiple threads from executing Python "
    "bytecodes at once. This simplifies memory management at the cost of "
    "CPU-bound parallelism."
)
QUOTE = "It prevents multiple threads from executing Python bytecodes at once."
CLAIM = "The GIL lets only one thread run Python bytecode at a time."


def _result(*, with_span: bool = True) -> tuple[PipelineResult, object]:
    store = EvidenceStore()
    store.register_source(URL, TEXT, "Python Glossary")
    item = store.add(claim=CLAIM, quote=QUOTE, url=URL)
    assert item is not None
    item.support = "supported"
    item.support_reason = "The quote says exactly what the claim says."
    item.trust = "primary"
    if not with_span:
        item.span_start = None
        item.span_end = None
        item.match = "missing"

    body = f"The GIL serializes bytecode execution [{item.id}]."
    report = Report(
        markdown=f"# The GIL\n\n{body}\n",
        body=body,
        cited_ids=[item.id],
        word_count=5,
    )
    result = PipelineResult(question="What is the GIL?", store=store, report=report)
    return result, item


def test_payload_carries_the_exact_span():
    result, item = _result()
    payload = build_payload(result)

    source = payload["sources"][0]
    passage = source["passages"][0]

    assert source["number"] == 1
    assert source["url"] == URL
    assert passage["span"]["start"] == item.span_start
    assert passage["span"]["end"] == item.span_end
    assert source["text"][passage["span"]["start"] : passage["span"]["end"]] == QUOTE
    assert passage["quote"] == QUOTE
    assert passage["support"] == "supported"
    assert passage["trust"] == "primary"


def test_html_uses_the_same_numbering_as_the_payload():
    result, _ = _result()
    payload = build_payload(result)
    assert 'data-refs="1"' in payload["html"]
    assert payload["stats"]["cited_passages"] == 1
    assert payload["stats"]["cited_sources"] == 1


def test_missing_stored_span_is_relocated_from_the_quote():
    result, _ = _result(with_span=False)
    payload = build_payload(result)
    passage = payload["sources"][0]["passages"][0]
    assert passage["span"] is not None
    text = payload["sources"][0]["text"]
    assert text[passage["span"]["start"] : passage["span"]["end"]] == QUOTE


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (-1, 10),
        (0, len(TEXT) + 50),
        (10, 10),
        (30, 5),
        (None, 10),
        (0, None),
        ("0", 10),
    ],
)
def test_invalid_stored_spans_are_relocated_never_clamped(start, end):
    result, item = _result()
    item.span_start = start
    item.span_end = end

    payload = build_payload(result)
    passage = payload["sources"][0]["passages"][0]
    text = payload["sources"][0]["text"]
    expected_start = TEXT.index(QUOTE)

    assert passage["span"] == {
        "start": expected_start,
        "end": expected_start + len(QUOTE),
        "length": len(QUOTE),
    }
    assert text[passage["span"]["start"] : passage["span"]["end"]] == QUOTE


def test_in_bounds_stale_span_with_wrong_text_is_relocated():
    result, _ = _result()
    result.store.register_source(URL, "prefix text. " + TEXT)
    item = result.store.items[0]
    item.span_start = 0
    item.span_end = 12

    payload = build_payload(result)
    source = payload["sources"][0]
    passage = source["passages"][0]

    assert passage["span"]["start"] == source["text"].index(QUOTE)
    assert source["text"][passage["span"]["start"] : passage["span"]["end"]] == QUOTE


@pytest.mark.parametrize("stored", [(0, len(TEXT)), (-5, -1), (None, None)])
def test_unlocatable_quote_has_no_span_instead_of_a_fabricated_highlight(stored):
    result, item = _result()
    item.quote = "This sentence is nowhere in the fetched source text."
    item.span_start, item.span_end = stored

    payload = build_payload(result)
    passage = payload["sources"][0]["passages"][0]

    assert passage["span"] is None
    assert passage["quote"] == item.quote


def test_secret_redaction_preserves_text_length_and_span_offsets():
    secret = "sk-payloadleak987654"
    quote = f"Send Authorization: Bearer {secret} to the endpoint."
    text = f"Intro api_key={secret}. {quote} Closing words."

    store = EvidenceStore()
    store.register_source(URL, text, "Python Glossary")
    item = store.add(claim=f"Using {secret} works.", quote=quote, url=URL)
    assert item is not None
    item.support = "supported"
    body = f"The page shows the header [{item.id}]."
    report = Report(
        markdown=f"# Header\n\n{body}\n",
        body=body,
        cited_ids=[item.id],
        word_count=4,
    )
    payload = build_payload(PipelineResult(question=f"Does {secret} work?", store=store, report=report))

    rendered = json.dumps(payload)
    source = payload["sources"][0]
    span = source["passages"][0]["span"]

    assert secret not in rendered
    assert len(source["text"]) == len(text)
    assert span["start"] == item.span_start
    assert span["end"] == item.span_end
    snippet = source["text"][span["start"] : span["end"]]
    assert len(snippet) == len(quote)
    assert secret not in snippet
    assert "*" * len(secret) in snippet


def test_only_cited_sources_are_sent():
    result, item = _result()
    other = result.store.add(
        claim="CPython uses reference counting for most memory management.",
        quote="This simplifies memory management",
        url="https://example.com/other",
    )
    assert other is not None
    result.store.register_source("https://example.com/other", "This simplifies memory management.")

    payload = build_payload(result)
    assert [source["number"] for source in payload["sources"]] == [1]
    assert all("example.com" not in source["url"] for source in payload["sources"])


def test_cost_is_none_when_no_trace_was_recorded():
    result, _ = _result()
    payload = build_payload(result)
    assert payload["cost_usd"] is None
    assert payload["trace"] == {}


def test_verdicts_are_zero_filled():
    result, _ = _result()
    payload = build_payload(result)
    assert payload["verdicts"] == {
        "supported": 0,
        "partial": 0,
        "unsupported": 0,
        "contradicted": 0,
    }


def test_payload_includes_conflict_details_for_the_ui():
    result, item = _result()
    other_url = "https://example.com/conflict"
    other_quote = "Reference counting frees objects promptly."
    result.store.register_source(other_url, other_quote)
    other = result.store.add(
        claim="CPython relies on reference counting.",
        quote=other_quote,
        url=other_url,
    )
    assert other is not None
    other.support = "supported"
    result.verification = VerificationReport(
        contradictions=[
            Contradiction(ids=[item.id, other.id], why="The claims disagree.")
        ]
    )

    payload = build_payload(result)

    assert payload["stats"]["contradictions"] == 1
    conflict = payload["conflicts"][0]
    assert conflict["ids"] == [item.id, other.id]
    assert conflict["why"] == "The claims disagree."
    assert conflict["sides"][0]["claim"] == CLAIM
    assert conflict["sides"][0]["domain"] == "docs.python.org"
    assert conflict["sides"][0]["number"] == 1
    assert conflict["sides"][1]["claim"] == "CPython relies on reference counting."
    assert conflict["sides"][1]["domain"] == "example.com"


def test_payload_surfaces_quality_status_for_the_ui():
    result, _ = _result()
    result.quality = QualityAssessment(
        status="limited",
        notes=["1 cited claim(s) are marked low confidence"],
        low_confidence_citations=1,
        subquestions_total=2,
        subquestions_covered=1,
        coverage=0.5,
    )
    payload = build_payload(result)

    assert payload["quality"]["status"] == "limited"
    assert payload["quality"]["limited"] is True
    assert payload["quality"]["low_confidence_citations"] == 1
    assert payload["stats"]["quality_status"] == "limited"
    assert payload["stats"]["quality_limited"] is True
    assert payload["stats"]["low_confidence_citations"] == 1
    assert payload["stats"]["subquestion_coverage"] == 0.5


def _attach_adaptive_research(result: PipelineResult) -> None:
    from research_agent.planning import Plan, SubQuestion

    plan = Plan(
        restated=result.question,
        sub_questions=[
            SubQuestion(
                question=f"Sub-question {index} about the GIL?",
                search_query=f"gil question {index}",
                why="test",
            )
            for index in range(3)
        ],
    )
    coverage = CoverageAssessment(
        round_number=2,
        subquestion_coverage={"Sub-question 0 about the GIL?": 1},
        covered_subquestions=["Sub-question 0 about the GIL?"],
        coverage_ratio=1.0,
        citable_claims=1,
        verified_claims=1,
        distinct_sources=1,
        distinct_domains=1,
        open_gaps=["alpha gap"],
        insufficient_reasons=["1 open research gap(s): alpha gap"],
        sufficient=False,
    )
    research_round = ResearchRound(
        round_id="round_2",
        number=2,
        kind="follow_up",
        started_at="2026-01-01T00:00:01+00:00",
        ended_at="2026-01-01T00:00:02+00:00",
        task_ids=["fu_r1_1"],
        elapsed_s=0.2,
        new_sources=1,
        new_evidence=1,
        coverage=coverage,
        status="completed",
        terminal_reason="max_rounds",
    )
    context = ResearchContext(
        question=result.question,
        plan=plan,
        gaps=["alpha gap"],
    )
    result.research = ResearchLoopResult(
        rounds=[research_round],
        store=result.store,
        context=context,
        coverage_history=[coverage],
        stop_reason="max_rounds",
        stop_detail="reached 2 round(s); 1 open research gap(s): alpha gap",
        usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        retrieval={"fetches": 2, "unique_sources": 1},
    )


def test_payload_reports_one_shot_and_adaptive_summaries():
    plain, _ = _result()
    plain_payload = build_payload(plain)
    assert plain_payload["research"] is None
    assert plain_payload["stats"]["adaptive_research"] is False
    assert plain_payload["stats"]["research_stop_reason"] is None
    assert plain_payload["stats"]["research_complete"] is True
    assert plain_payload["stats"]["research_rounds"] == 0

    adaptive, _ = _result()
    _attach_adaptive_research(adaptive)
    payload = build_payload(adaptive)

    research = payload["research"]
    assert research is not None
    assert research["stop_reason"] == "max_rounds"
    assert research["partial"] is True
    assert research["complete"] is False
    assert research["rounds_executed"] == 1
    assert research["rounds"][0]["round_id"] == "round_2"
    assert research["rounds"][0]["kind"] == "follow_up"
    assert research["rounds"][0]["terminal_reason"] == "max_rounds"
    assert research["latest_coverage"]["sufficient"] is False
    assert research["latest_coverage"]["open_gaps"] == ["alpha gap"]
    assert research["usage"]["total"] == 15
    assert research["retrieval"]["unique_sources"] == 1

    assert payload["stats"]["adaptive_research"] is True
    assert payload["stats"]["research_stop_reason"] == "max_rounds"
    assert payload["stats"]["research_complete"] is False
    assert payload["stats"]["research_rounds"] == 1
