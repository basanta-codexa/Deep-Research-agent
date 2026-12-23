from __future__ import annotations

import asyncio
import json

from evals.harness import write_record
from evals.metrics import RunRecord
from evals.rejudge import (
    SelectionOptions,
    apply_judgements,
    build_selection_plan,
    load_conflict_ids,
    load_records,
    main as rejudge_main,
    missing_cited_ids,
    render_markdown,
    rejudge_records,
    sample_completed_reports,
    summarize_selection,
)
from research_agent.evidence import EvidenceStore
from research_agent.verify import SupportJudgement, VerificationReport


def make_store():
    store = EvidenceStore()
    url = "https://docs.python.org/3/library/asyncio-task.html"
    store.register_source(
        url,
        "Alpha supports the claim. Beta contradicts the claim.",
    )
    alpha = store.add("alpha claim", "Alpha supports the claim.", url)
    beta = store.add("beta claim", "Beta contradicts the claim.", url)
    assert alpha is not None and beta is not None
    return store, alpha, beta


def make_record(**overrides) -> RunRecord:
    payload = {
        "item_id": "q-1",
        "category": "test",
        "question": "A question long enough?",
        "ok": True,
        "report_ok": True,
        "citations": 2,
        "evidence_total": 2,
        "evidence_verified": 2,
        "evidence_citable": 2,
        "support": {"supported": 2},
    }
    payload.update(overrides)
    return RunRecord(**payload)


def test_apply_judgements_replaces_support_and_rescores_cited_claims():
    store, alpha, beta = make_store()
    record = make_record(cited_ids=[alpha.id, beta.id])
    report = VerificationReport(
        judgements={
            alpha.id: SupportJudgement(verdict="supported"),
            beta.id: SupportJudgement(verdict="contradicted"),
        }
    )

    rejudged, verdicts = apply_judgements(record, store, report)

    assert verdicts == {alpha.id: "supported", beta.id: "contradicted"}
    assert rejudged.support == {"supported": 1, "contradicted": 1}
    assert rejudged.unsupported_citations == 1
    # Coverage is a generation-time property; a stricter judge must not make
    # the denominator smaller than the cited set.
    assert rejudged.evidence_citable == 2
    # The original record is not mutated.
    assert record.support == {"supported": 2}


def test_apply_judgements_fails_closed_on_judge_errors():
    store, alpha, beta = make_store()
    record = make_record(cited_ids=[alpha.id, beta.id])
    report = VerificationReport(errors={alpha.id: "RuntimeError: 429"})

    rejudged, verdicts = apply_judgements(record, store, report)

    assert verdicts[alpha.id] == "unjudged"
    assert verdicts[beta.id] == "unjudged"
    assert rejudged.support == {"unjudged": 2}
    assert rejudged.unsupported_citations == 2
    assert rejudged.evidence_citable == 2


def test_apply_judgements_counts_a_missing_cited_id_as_unsupported():
    store, alpha, beta = make_store()
    record = make_record(cited_ids=["ev_missing", alpha.id])
    report = VerificationReport(
        judgements={
            alpha.id: SupportJudgement(verdict="supported"),
            beta.id: SupportJudgement(verdict="supported"),
        }
    )

    rejudged, _ = apply_judgements(record, store, report)

    assert rejudged.unsupported_citations == 1


def test_load_records_prefers_the_per_question_copy(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    from_summary = make_record(cited_ids=[])
    (run / "summary.json").write_text(
        json.dumps({"records": [from_summary.to_dict()]}), encoding="utf-8"
    )
    detailed = make_record(cited_ids=["ev_1"])
    write_record(run / detailed.item_id, detailed)

    loaded = load_records(run)

    assert len(loaded) == 1
    assert loaded[0].cited_ids == ["ev_1"]


class FakeVerifier:
    async def verify_items(self, items):
        return VerificationReport(
            judgements={
                item.id: SupportJudgement(verdict="supported") for item in items
            }
        )


class RecordingVerifier:
    def __init__(self) -> None:
        self.batches: list[list[str]] = []

    async def verify_items(self, items):
        self.batches.append([item.id for item in items])
        return VerificationReport(
            judgements={
                item.id: SupportJudgement(verdict="supported") for item in items
            }
        )


def make_targeted_store():
    store = EvidenceStore()
    url = "https://docs.python.org/3/library/asyncio-task.html"
    text = (
        "Low confidence quote here. Conflict A quote here. "
        "Conflict B quote here. Normal quote here."
    )
    store.register_source(url, text)
    low = store.add(
        "Caching always speeds up repeated requests",
        "Low confidence quote here.",
        url,
        confidence="low",
    )
    conflict_a = store.add(
        "Threads share one interpreter state",
        "Conflict A quote here.",
        url,
        confidence="high",
    )
    conflict_b = store.add(
        "Processes each own separate memory",
        "Conflict B quote here.",
        url,
        confidence="high",
    )
    normal = store.add(
        "The default timeout is five seconds",
        "Normal quote here.",
        url,
        confidence="high",
    )
    assert low and conflict_a and conflict_b and normal
    low.support = "partial"
    conflict_a.support = "supported"
    conflict_b.support = "partial"
    normal.support = "partial"
    return store, low, conflict_a, conflict_b, normal


def test_targeted_rejudge_selects_low_confidence_and_conflicts_only(tmp_path):
    run = tmp_path / "run"
    item_dir = run / "q-1"
    item_dir.mkdir(parents=True)
    store, low, conflict_a, conflict_b, normal = make_targeted_store()
    store.save(item_dir / "evidence.json")
    (item_dir / "conflicts.json").write_text(
        json.dumps(
            [{"ids": [conflict_a.id, conflict_b.id], "why": "They disagree."}]
        ),
        encoding="utf-8",
    )
    record = make_record(
        citations=4,
        cited_ids=[low.id, conflict_a.id, conflict_b.id, normal.id],
        support={"supported": 1, "partial": 3},
    )
    verifier = RecordingVerifier()
    options = SelectionOptions(mode="targeted", sample_reports=0)

    rejudged, details, errors, _ = asyncio.run(
        rejudge_records(run, [record], verifier, options=options)
    )

    assert errors == {}
    assert verifier.batches == [[low.id, conflict_a.id, conflict_b.id]]
    assert normal.id not in details["q-1"]["verdicts"]
    assert details["q-1"]["selection"]["reasons"][low.id] == ["low_confidence"]
    assert details["q-1"]["selection"]["reasons"][conflict_a.id] == ["conflict"]
    assert details["q-1"]["selection"]["selected_claims"] == 3
    assert details["q-1"]["selection"]["verified_claims"] == 4
    # Untouched normal claim keeps its original partial verdict.
    assert rejudged[0].support == {"supported": 3, "partial": 1}
    assert rejudged[0].unsupported_citations == 0

    selection = summarize_selection(details, options)
    assert selection["partial"] is True
    assert selection["claims_selected"] == 3
    assert selection["claims_total"] == 4
    assert selection["coverage"] == 0.75
    assert selection["reasons"] == {"conflict": 2, "low_confidence": 1}
    assert selection["untouched_verdicts_preserved"] is True


def test_conflict_record_falls_back_to_all_claims_when_ids_are_missing(tmp_path):
    run = tmp_path / "run"
    item_dir = run / "q-1"
    item_dir.mkdir(parents=True)
    store, _, _, _, normal = make_targeted_store()
    store.save(item_dir / "evidence.json")
    record = make_record(contradictions=2)

    plans = build_selection_plan(
        run,
        [record],
        SelectionOptions(mode="targeted", sample_reports=0),
    )

    plan = plans[0]
    assert plan.conflict_fallback is True
    assert plan.selected_ids == [item.id for item in store.verified_items]
    assert "conflict_record" in plan.reasons[normal.id]
    assert plan.skipped is None


def test_load_conflict_ids_reads_optional_artifacts_and_ignores_unknown_ids(
    tmp_path,
):
    store, low, conflict_a, conflict_b, _ = make_targeted_store()
    (tmp_path / "conflicts.json").write_text(
        json.dumps(
            {
                "conflicts": [
                    {
                        "ids": [conflict_a.id, "ev_deadbeef", conflict_b.id],
                        "why": "x",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    assert load_conflict_ids(tmp_path, store) == [conflict_a.id, conflict_b.id]


def test_sample_completed_reports_is_deterministic_and_skips_failures():
    records = [
        make_record(item_id=f"q-{index}") for index in range(5)
    ]
    failed = make_record(item_id="failed", ok=False, report_ok=False)

    first = sample_completed_reports(records + [failed], 2, seed=7)
    second = sample_completed_reports(
        list(reversed(records + [failed])), 2, seed=7
    )

    assert first == second
    assert len(first) == 2
    assert "failed" not in first
    assert sample_completed_reports(records, 0, seed=7) == set()


def test_sampled_report_selects_all_its_claims(tmp_path):
    run = tmp_path / "run"
    records = []
    for item_id in ("a", "b", "c"):
        item_dir = run / item_id
        item_dir.mkdir(parents=True)
        store = EvidenceStore()
        url = "https://docs.python.org/3/library/time.html"
        store.register_source(url, "A normal medium confidence quote.")
        item = store.add("claim", "A normal medium confidence quote.", url)
        assert item is not None
        item.support = "supported"
        store.save(item_dir / "evidence.json")
        records.append(
            make_record(
                item_id=item_id,
                citations=1,
                cited_ids=[item.id],
                support={"supported": 1},
            )
        )

    expected = sample_completed_reports(records, 1, seed=7)
    plans = build_selection_plan(
        run,
        records,
        SelectionOptions(mode="targeted", sample_reports=1, seed=7),
    )

    selected = [plan.record.item_id for plan in plans if plan.selected_ids]
    assert selected == sorted(expected)
    chosen = next(plan for plan in plans if plan.selected_ids)
    assert chosen.reasons[chosen.selected_ids[0]] == ["sampled_report"]


def test_max_claims_caps_selection_and_prioritises_conflicts(tmp_path):
    run = tmp_path / "run"
    item_dir = run / "q-1"
    item_dir.mkdir(parents=True)
    store, low, conflict_a, conflict_b, _ = make_targeted_store()
    store.save(item_dir / "evidence.json")
    (item_dir / "conflicts.json").write_text(
        json.dumps([{"ids": [conflict_a.id, conflict_b.id], "why": "x"}]),
        encoding="utf-8",
    )
    record = make_record(citations=4)

    options = SelectionOptions(
        mode="targeted", sample_reports=0, max_claims=1
    )
    plans = build_selection_plan(run, [record], options)
    plan = plans[0]

    assert plan.considered_claims == 3
    assert plan.selected_ids == [conflict_a.id]
    # The capped selection is reported as truncated, not as full coverage.
    details = {
        "q-1": {
            "selection": {
                "verified_claims": plan.verified_claims,
                "selected_claims": len(plan.selected_ids),
                "considered_claims": plan.considered_claims,
                "reason_counts": {"conflict": 1},
            }
        }
    }
    summary = summarize_selection(details, options)
    assert summary["truncated_claims"] == 2
    assert summary["claims_selected"] == 1
    assert summary["partial"] is True
    assert low.id not in plan.selected_ids


def test_rejudge_records_replays_only_the_saved_evidence(tmp_path):
    run = tmp_path / "run"
    item_dir = run / "q-1"
    item_dir.mkdir(parents=True)
    store, alpha, beta = make_store()
    store.save(item_dir / "evidence.json")
    record = make_record(cited_ids=[alpha.id, beta.id])

    rejudged, details, errors, usage = asyncio.run(
        rejudge_records(run, [record], FakeVerifier())
    )

    assert errors == {}
    assert usage.total_tokens == 0
    assert rejudged[0].support == {"supported": 2}
    assert rejudged[0].unsupported_citations == 0
    assert details["q-1"]["verdicts"][alpha.id]["verdict"] == "supported"


def test_rejudge_records_skips_missing_evidence_without_dropping_the_record(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    record = make_record(item_id="timed-out", support={}, citations=0)

    rejudged, details, errors, usage = asyncio.run(
        rejudge_records(run, [record], FakeVerifier())
    )

    assert len(rejudged) == 1
    assert rejudged[0].support == {}
    assert "missing evidence" in errors["timed-out"]["evidence"]
    assert details["timed-out"]["skipped"] == "missing evidence"
    assert usage.total_tokens == 0


def test_rejudge_markdown_reports_an_unjudged_original_as_na():
    summary = {
        "n": 1,
        "total_tokens": 1,
        "total_seconds": 1.0,
        "judge_model": "judge",
        "support_rate": 0.5,
        "strict_support_rate": 0.5,
        "verdicts": {"supported": 1},
    }
    original = {
        "judge_model": "",
        "support_rate": None,
        "strict_support_rate": None,
        "verdicts": {},
    }

    text = render_markdown(summary, original)

    assert "n/a" in text
    assert "| support rate (supported + partial) | n/a | 50.0% |" in text


def test_rejudge_dry_run_does_not_need_a_client(tmp_path, capsys):
    run = tmp_path / "run"
    run.mkdir()
    record = make_record()
    (run / "summary.json").write_text(
        json.dumps({"records": [record.to_dict()]}), encoding="utf-8"
    )

    assert rejudge_main([str(run), "--dry-run"]) == 0
    assert "q-1" in capsys.readouterr().out


def test_targeted_dry_run_discloses_selected_claims_and_reasons(tmp_path, capsys):
    run = tmp_path / "run"
    item_dir = run / "q-1"
    item_dir.mkdir(parents=True)
    store, _, conflict_a, conflict_b, _ = make_targeted_store()
    store.save(item_dir / "evidence.json")
    (item_dir / "conflicts.json").write_text(
        json.dumps([{"ids": [conflict_a.id, conflict_b.id], "why": "x"}]),
        encoding="utf-8",
    )
    record = make_record(citations=4)
    (run / "summary.json").write_text(
        json.dumps({"records": [record.to_dict()]}), encoding="utf-8"
    )

    assert (
        rejudge_main([str(run), "--dry-run", "--sample-reports", "0"]) == 0
    )
    output = capsys.readouterr().out

    assert "selected=3/4" in output
    assert "conflict=2" in output
    assert "low_confidence=1" in output
    assert "selected 3/4 verified claims in targeted mode" in output


def test_rejudge_markdown_discloses_partial_coverage_and_mixed_verdicts():
    summary = {
        "n": 1,
        "total_tokens": 1,
        "total_seconds": 1.0,
        "judge_model": "judge",
        "support_rate": 0.5,
        "strict_support_rate": 0.25,
        "verdicts": {"supported": 1, "partial": 2, "unjudged": 1},
        "rejudge_selection": {
            "mode": "targeted",
            "claims_selected": 3,
            "claims_total": 4,
            "coverage": 0.75,
            "partial": True,
            "reasons": {"conflict": 2, "low_confidence": 1},
        },
    }
    original = {
        "judge_model": "original-judge",
        "support_rate": 0.75,
        "strict_support_rate": 0.5,
        "verdicts": {"supported": 2, "partial": 1, "unjudged": 1},
    }

    text = render_markdown(summary, original)

    assert "Coverage: **partial** — 3/4 verified claims re-judged (75.0%)" in text
    assert "`targeted` mode" in text
    assert "Unselected claims keep their original verdicts" in text
    assert "mixes independent and original judgments" in text
    assert "Selection reasons: conflict 2, low_confidence 1" in text


def test_rejudge_markdown_omits_partial_warning_for_full_coverage():
    summary = {
        "n": 1,
        "total_tokens": 1,
        "total_seconds": 1.0,
        "judge_model": "judge",
        "support_rate": 1.0,
        "strict_support_rate": 1.0,
        "verdicts": {"supported": 4},
        "rejudge_selection": {
            "mode": "all",
            "claims_selected": 4,
            "claims_total": 4,
            "coverage": 1.0,
            "partial": False,
            "reasons": {"all": 4},
        },
    }
    original = {
        "judge_model": "original-judge",
        "support_rate": 1.0,
        "strict_support_rate": 1.0,
        "verdicts": {"supported": 4},
    }

    text = render_markdown(summary, original)

    assert "Coverage: 4/4 verified claims re-judged (100.0%) in `all` mode." in text
    assert "Coverage: **partial**" not in text
    assert "Unselected claims keep their original verdicts" not in text


def test_missing_cited_ids_distinguishes_old_runs_from_empty_reports(tmp_path):
    old = make_record(item_id="old", cited_ids=[])
    new_failed = make_record(item_id="new-failed", cited_ids=[])
    write_record(tmp_path / new_failed.item_id, new_failed)

    assert missing_cited_ids(tmp_path, [old, new_failed]) == ["old"]


def test_load_records_falls_back_to_the_summary_for_old_runs(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    record = make_record(cited_ids=[])
    (run / "summary.json").write_text(
        json.dumps({"records": [record.to_dict()]}), encoding="utf-8"
    )

    loaded = load_records(run)

    assert loaded == [record]
