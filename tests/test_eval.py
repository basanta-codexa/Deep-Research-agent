from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import evals.run as eval_run
from evals.dataset import DEFAULT_PATH, EvalItem, category_counts, load_dataset
from evals.harness import (
    _write_json,
    load_record,
    mentions,
    record_from_result,
    run_item,
    write_artifacts,
    write_item,
    write_record,
)
from evals.run import reusable_record
from evals.recompute import recompute
from evals.metrics import (
    RunRecord,
    citation_coverage,
    citation_precision,
    classify_failure,
    compare,
    failure_counts,
    keyword_recall,
    provider_unavailable,
    strict_support_rate,
    support_rate,
    summarize,
    successful,
    to_markdown,
)
from research_agent.config import Settings
from research_agent.evidence import EvidenceStore
from research_agent.llm import LLMResponse, Message, Usage
from research_agent.pipeline import PipelineResult
from research_agent.planning import Plan, SubQuestion
from research_agent.retrieval.cache import Cache, NullCache
from research_agent.tracing import Tracer
from research_agent.verify import Contradiction, VerificationReport

# --------------------------------------------------------------------------- #
# dataset
# --------------------------------------------------------------------------- #
def test_parse_args_exposes_the_ablation_switches():
    args = eval_run.parse_args(
        [
            "--no-verify",
            "--single-agent",
            "--no-cache",
            "--model",
            "generation-model",
            "--judge-model",
            "judge-model",
        ]
    )

    assert args.no_verify is True
    assert args.single_agent is True
    assert args.no_cache is True
    assert args.model == "generation-model"
    assert args.judge_model == "judge-model"


def test_explicit_id_selection_is_not_truncated_by_the_quick_run_default():
    items = load_dataset(DEFAULT_PATH)
    ids = [item.id for item in items[:4]]

    chosen = eval_run.select_items(
        items,
        SimpleNamespace(
            id=ids, category=None, sample=0, all=False, limit=None
        ),
    )

    assert [item.id for item in chosen] == ids


def test_a_bare_run_still_defaults_to_three_questions():
    items = load_dataset(DEFAULT_PATH)

    chosen = eval_run.select_items(
        items,
        SimpleNamespace(
            id=[], category=None, sample=0, all=False, limit=None
        ),
    )

    assert len(chosen) == 3


def test_explicit_limit_still_wins_over_an_explicit_selector():
    items = load_dataset(DEFAULT_PATH)
    ids = [item.id for item in items[:4]]

    chosen = eval_run.select_items(
        items,
        SimpleNamespace(
            id=ids, category=None, sample=0, all=False, limit=2
        ),
    )

    assert [item.id for item in chosen] == ids[:2]


def test_model_overrides_do_not_mutate_the_loaded_settings():
    original = Settings(provider="groq", model="old", judge_model="old-judge")
    args = eval_run.parse_args(
        ["--model", "new", "--judge-model", "new-judge"]
    )

    changed = eval_run.apply_settings_overrides(original, args)

    assert changed.model == "new"
    assert changed.judge_model == "new-judge"
    assert original.model == "old"
    assert original.judge_model == "old-judge"


class InertClient:
    name = "inert"
    model = "inert"

    async def chat(self, *args, **kwargs):
        raise RuntimeError("not used in this test")

    async def aclose(self) -> None:
        return None


def test_make_pipeline_wires_ablation_flags(monkeypatch):
    captured: dict[str, object] = {}
    monkeypatch.setattr(eval_run, "create_client", lambda settings: InertClient())

    def fake_tools(settings, *, cache=None):
        captured["cache"] = cache
        return []

    monkeypatch.setattr(eval_run, "make_subagent_tools", fake_tools)
    args = eval_run.parse_args(
        ["--no-cache", "--no-verify", "--single-agent"]
    )
    settings = Settings(provider="groq", model="m", judge_model="j")

    pipeline = eval_run.make_pipeline(settings, args)

    assert isinstance(captured["cache"], NullCache)
    assert pipeline.cache is captured["cache"]
    assert pipeline.config.verify is False
    assert pipeline.config.single_agent is True


class PreflightClient:
    name = "fake"
    model = "fake"

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls = 0
        self.closed = False

    async def chat(self, *args, **kwargs):
        self.calls += 1
        if self.fail:
            raise RuntimeError("HTTP 402: insufficient credits")
        return LLMResponse(message=Message.assistant("ok"), model=self.model)

    async def aclose(self) -> None:
        self.closed = True


def test_preflight_checks_generation_and_judge_models(monkeypatch):
    made: list[PreflightClient] = []

    def fake_create(settings):
        client = PreflightClient()
        client.model = settings.model
        made.append(client)
        return client

    monkeypatch.setattr(eval_run, "create_client", fake_create)
    settings = Settings(provider="groq", model="gen", judge_model="judge")

    assert asyncio.run(eval_run.preflight(settings)) == 0
    assert [client.model for client in made] == ["gen", "judge"]
    assert all(client.calls == 1 for client in made)
    assert all(client.closed for client in made)


def test_preflight_fails_fast_and_reports_the_provider_error(monkeypatch, capsys):
    monkeypatch.setattr(
        eval_run, "create_client", lambda settings: PreflightClient(fail=True)
    )
    settings = Settings(provider="groq", model="gen", judge_model="judge")

    assert asyncio.run(eval_run.preflight(settings)) == 2
    output = capsys.readouterr().out
    assert "preflight gen: FAIL" in output
    assert "HTTP 402" in output


def test_provider_unavailable_only_stops_on_account_level_errors():
    def record(error: str) -> RunRecord:
        return RunRecord(
            item_id="q", category="test", question="a question", error=error
        )

    assert eval_run.provider_unavailable(record("plan: PermanentLLMError: HTTP 402"))
    assert eval_run.provider_unavailable(record("write: LLMError: HTTP 429"))
    assert eval_run.provider_unavailable(
        record("write: LLMError: free-models-per-day")
    )
    assert not eval_run.provider_unavailable(
        record("plan: PermanentLLMError: HTTP 400")
    )
    assert not eval_run.provider_unavailable(record("timeout after 600s"))


def test_make_pipeline_attaches_the_real_cache_when_enabled(monkeypatch, tmp_path):
    monkeypatch.setattr(eval_run, "create_client", lambda settings: InertClient())
    monkeypatch.setattr(
        eval_run, "make_subagent_tools", lambda settings, *, cache=None: []
    )
    settings = Settings(
        provider="groq",
        model="m",
        judge_model="j",
        cache_path=str(tmp_path / "cache.sqlite3"),
    )

    pipeline = eval_run.make_pipeline(settings, eval_run.parse_args([]))

    assert isinstance(pipeline.cache, Cache)
    assert pipeline.cache.stats()["enabled"] is True


def test_dataset_loads_and_is_big_enough():
    items = load_dataset(DEFAULT_PATH)
    assert len(items) >= 30
    assert len({item.id for item in items}) == len(items)
    assert all(item.must_include for item in items)
    counts = category_counts(items)
    assert len(counts) >= 6
    assert sum(counts.values()) == len(items)


def test_dataset_rejects_duplicate_ids(tmp_path):
    path = tmp_path / "d.jsonl"
    row = (
        '{"id": "a-b", "question": "A long enough question here?", '
        '"category": "test", "must_include": ["term"]}'
    )
    path.write_text(row + "\n" + row + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate id"):
        load_dataset(path)


def test_dataset_rejects_empty_file(tmp_path):
    path = tmp_path / "empty.jsonl"
    path.write_text("\n", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        load_dataset(path)


# --------------------------------------------------------------------------- #
# keyword proxy
# --------------------------------------------------------------------------- #
def test_mentions_matches_case_and_whitespace():
    assert mentions("Use Return_Exceptions   here", "return_exceptions")
    assert not mentions("nothing relevant", "return_exceptions")


def test_mentions_ignores_a_negated_occurrence():
    text = "gather does not cancel the other tasks"
    assert not mentions(text, "cancel the other tasks")
    assert mentions("gather will cancel the other tasks", "cancel the other tasks")


def test_mentions_finds_a_later_unnegated_occurrence():
    text = "it does not cancel them. later, it will cancel them on timeout"
    assert mentions(text, "cancel them")


# --------------------------------------------------------------------------- #
# record construction
# --------------------------------------------------------------------------- #
def make_item(**overrides) -> EvalItem:
    payload = {
        "id": "t-1",
        "question": "A question long enough to validate?",
        "category": "asyncio",
        "must_include": ["return_exceptions"],
        "must_not_include": ["cancel siblings"],
    }
    payload.update(overrides)
    return EvalItem(**payload)


def test_record_from_result_counts_support_and_unsupported_citations():
    store = EvidenceStore()
    url = "https://docs.python.org/3/library/asyncio-task.html"
    store.register_source(
        url,
        "The first exception is propagated to the caller. "
        "gather does not cancel siblings.",
    )
    good = store.add(
        "propagates the first exception",
        "The first exception is propagated to the caller.",
        url,
    )
    bad = store.add("cancels siblings", "gather does not cancel siblings.", url)
    assert good is not None and bad is not None
    good.support = "supported"
    bad.support = "unsupported"

    result = PipelineResult(
        question="q",
        store=store,
        usage=Usage(prompt_tokens=100, completion_tokens=50, total_tokens=150),
    )
    result.report = SimpleNamespace(
        cited_ids=[good.id, bad.id],
        unused_ids=[bad.id],
        word_count=120,
        ok=True,
        repaired=False,
        errors=[],
        body="Set return_exceptions=True. gather does not cancel siblings.",
        markdown="",
    )

    record = record_from_result(make_item(), result, 1.5)

    assert record.ok is True
    assert record.support == {"supported": 1, "unsupported": 1}
    assert record.citations == 2
    assert record.cited_ids == [good.id, bad.id]
    assert record.unsupported_citations == 1
    assert record.keyword_hits == ["return_exceptions"]
    assert record.keyword_misses == []
    assert record.misconception_hits == []  # negated in the prose
    assert record.tokens_total == 150


def test_record_from_result_survives_a_failed_stage():
    result = PipelineResult(question="q", error="plan: boom")
    result.stage_errors["plan"] = "RuntimeError: boom"
    record = record_from_result(make_item(), result, 0.4)
    assert record.ok is False
    assert record.error == "plan: boom"
    assert record.stage_errors == {"plan": "RuntimeError: boom"}
    assert record.citations == 0


class SlowPipeline:
    def __init__(self) -> None:
        self.last_trace = Tracer("slow")

    async def run(self, question, *, on_stage=None):
        await asyncio.sleep(10)
        raise AssertionError("run_item should have timed out first")


def test_run_item_turns_a_hang_into_a_row():
    record, result = asyncio.run(
        run_item(SlowPipeline(), make_item(), timeout=0.01)
    )
    assert record.ok is False
    assert record.error is not None and "timeout" in record.error
    assert result.stage_errors["pipeline"].startswith("timeout")
    # The partial trace survives cancellation and can be inspected.
    assert result.trace is not None


# --------------------------------------------------------------------------- #
# artifacts
# --------------------------------------------------------------------------- #
def test_write_json_retries_a_transient_windows_permission_error(
    tmp_path, monkeypatch
):
    original = Path.replace
    calls = {"count": 0}

    def flaky(self, target):
        calls["count"] += 1
        if calls["count"] < 3:
            raise PermissionError("the indexer has the file open")
        return original(self, target)

    monkeypatch.setattr(Path, "replace", flaky)
    path = tmp_path / "record.json"

    _write_json(path, {"ok": True})

    assert json.loads(path.read_text(encoding="utf-8")) == {"ok": True}
    assert calls["count"] == 3


def test_write_item_writes_the_trace(tmp_path):
    result = PipelineResult(question="q", trace=Tracer("q"))
    item = make_item()

    write_item(tmp_path, item, result)

    folder = tmp_path / item.id
    assert (folder / "trace.json").exists()
    assert (folder / "trace.html").exists()


def test_write_item_persists_conflict_ids_for_targeted_rejudge(tmp_path):
    result = PipelineResult(question="q")
    result.verification = VerificationReport(
        contradictions=[
            Contradiction(ids=["ev_11111111", "ev_22222222"], why="They disagree.")
        ]
    )
    item = make_item()

    write_item(tmp_path, item, result)

    conflicts = json.loads(
        (tmp_path / item.id / "conflicts.json").read_text(encoding="utf-8")
    )
    assert conflicts == [
        {"ids": ["ev_11111111", "ev_22222222"], "why": "They disagree."}
    ]


def test_write_item_does_not_write_conflicts_without_contradictions(tmp_path):
    result = PipelineResult(question="q")
    result.verification = VerificationReport()
    item = make_item()

    write_item(tmp_path, item, result)

    assert not (tmp_path / item.id / "conflicts.json").exists()


def test_write_item_keeps_the_report_even_if_the_run_dies_later(tmp_path):
    result = PipelineResult(question="q")
    result.report = SimpleNamespace(markdown="# Report\n\nbody [1]")
    write_item(tmp_path, make_item(), result)
    report = tmp_path / "t-1" / "report.md"
    assert report.read_text(encoding="utf-8").startswith("# Report")


def test_write_item_writes_a_resumable_record(tmp_path):
    item = make_item()
    record = make_record(item_id=item.id, question=item.question, cited_ids=["ev_1"])
    write_item(tmp_path, item, PipelineResult(question=item.question), record)

    payload = json.loads(
        (tmp_path / item.id / "record.json").read_text(encoding="utf-8")
    )
    assert payload["item_id"] == item.id
    assert payload["cited_ids"] == ["ev_1"]
    assert load_record(tmp_path, item.id) == record


def test_load_record_returns_none_for_a_question_that_never_finished(tmp_path):
    assert load_record(tmp_path, "t-1") is None


def test_load_record_rejects_a_corrupt_file(tmp_path):
    folder = tmp_path / "t-1"
    folder.mkdir()
    (folder / "record.json").write_text("{", encoding="utf-8")

    with pytest.raises(ValueError, match="corrupt"):
        load_record(tmp_path, "t-1")


def test_reusable_record_keeps_success_and_reruns_failure(tmp_path):
    item = make_item()
    ok = make_record(item_id=item.id, question=item.question)
    write_record(tmp_path / item.id, ok)
    assert reusable_record(tmp_path, item) == ok

    failed = make_record(
        item_id=item.id, question=item.question, ok=False, report_ok=False
    )
    write_record(tmp_path / item.id, failed)
    assert reusable_record(tmp_path, item) is None
    assert reusable_record(tmp_path, item, keep_failures=True) == failed


def test_reusable_record_ignores_an_answer_to_a_changed_question(tmp_path):
    item = make_item()
    stale = make_record(item_id=item.id, question="An older wording?")
    write_record(tmp_path / item.id, stale)

    assert reusable_record(tmp_path, item) is None


class FakeClient:
    async def aclose(self):
        pass


class FakePipeline:
    def __init__(self) -> None:
        self.calls = 0
        self.client = FakeClient()
        self.judge_client = self.client
        self.cache = NullCache()
        self.last_trace = Tracer("fake")

    async def run(self, question, *, on_stage=None):
        self.calls += 1
        store = EvidenceStore()
        url = "https://example.com/fact"
        store.register_source(url, "A fact that supports the claim.")
        evidence = store.add("the claim", "A fact that supports the claim.", url)
        assert evidence is not None
        evidence.support = "supported"

        result = PipelineResult(question=question, store=store, trace=self.last_trace)
        result.report = SimpleNamespace(
            markdown="# Report\n\nA fact [1].",
            body="A fact that supports the claim.",
            cited_ids=[evidence.id],
            unused_ids=[],
            word_count=4,
            ok=True,
            repaired=False,
            errors=[],
        )
        return result


class FailingPipeline(FakePipeline):
    async def run(self, question, *, on_stage=None):
        self.calls += 1
        return PipelineResult(
            question=question,
            error="plan: PermanentLLMError: HTTP 402: insufficient credits",
        )


def test_run_aborts_after_an_account_level_provider_error(tmp_path, monkeypatch):
    first = make_item()
    second = make_item(
        id="t-2", question="Another question long enough to validate?"
    )
    dataset = tmp_path / "dataset.jsonl"
    dataset.write_text(
        first.model_dump_json() + "\n" + second.model_dump_json() + "\n",
        encoding="utf-8",
    )
    out = tmp_path / "run"
    made: list[FailingPipeline] = []

    def make_fake(settings, args):
        made.append(FailingPipeline())
        return made[-1]

    monkeypatch.setattr(eval_run, "make_pipeline", make_fake)
    args = eval_run.parse_args(
        ["--dataset", str(dataset), "--all", "--out", str(out)]
    )

    assert asyncio.run(eval_run.run(args)) == 2
    assert made[0].calls == 1
    payload = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert payload["summary"]["aborted"] is True
    assert payload["summary"]["planned"] == 2
    assert payload["summary"]["n"] == 1


def test_run_resume_skips_finished_questions(tmp_path, monkeypatch):
    item = make_item()
    dataset = tmp_path / "dataset.jsonl"
    dataset.write_text(item.model_dump_json() + "\n", encoding="utf-8")
    out = tmp_path / "run"
    made: list[FakePipeline] = []

    def make_fake(settings, args):
        made.append(FakePipeline())
        return made[-1]

    monkeypatch.setattr(eval_run, "make_pipeline", make_fake)

    first = eval_run.parse_args(
        ["--dataset", str(dataset), "--id", item.id, "--out", str(out)]
    )
    assert asyncio.run(eval_run.run(first)) == 0
    assert made[0].calls == 1
    assert (out / item.id / "record.json").exists()

    second = eval_run.parse_args(
        [
            "--dataset",
            str(dataset),
            "--id",
            item.id,
            "--out",
            str(out),
            "--resume",
        ]
    )
    assert asyncio.run(eval_run.run(second)) == 0
    assert made[1].calls == 0

    payload = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert payload["summary"]["resumed"] == 1
    assert payload["summary"]["verify"] is True
    assert payload["summary"]["single_agent"] is False
    assert payload["summary"]["cache"] is True
    assert payload["records"][0]["item_id"] == item.id
    assert (out / "manifest.json").exists()
    assert payload["manifest"]["dataset"]["selected"] == 1
    assert payload["manifest"]["settings"]["api_key"] in {"set", "missing"}
    assert payload["summary"]["cache_stats"]["enabled"] is False


def test_recompute_keeps_run_facts_it_cannot_derive_from_records():
    payload = {
        "records": [make_record(item_id="t-1").to_dict()],
        "summary": {
            "provider": "openrouter",
            "cache_stats": {"enabled": True, "hits": 3},
            "resumed": 1,
            "planned": 30,
            "aborted": True,
            "aborted_reason": "HTTP 402",
        },
    }

    summary = recompute(payload)

    assert summary["provider"] == "openrouter"
    assert summary["cache_stats"] == {"enabled": True, "hits": 3}
    assert summary["resumed"] == 1
    assert summary["planned"] == 30
    assert summary["aborted"] is True
    assert summary["aborted_reason"] == "HTTP 402"


def test_write_artifacts_serialises_summary_records_and_dataset(tmp_path):
    item = make_item()
    record = make_record(item_id=item.id)
    summary = summarize([record])
    manifest = {"schema": 1, "repository": {"commit": "abc123"}}
    write_artifacts(
        tmp_path, [item], [record], {}, summary, manifest=manifest
    )
    payload = __import__("json").loads(
        (tmp_path / "summary.json").read_text(encoding="utf-8")
    )
    assert payload["records"][0]["item_id"] == item.id
    assert payload["dataset"][0]["question"] == item.question
    assert payload["summary"]["n"] == 1
    assert payload["manifest"] == manifest
    assert json.loads(
        (tmp_path / "manifest.json").read_text(encoding="utf-8")
    ) == manifest


def test_eval_artifacts_never_write_secrets(tmp_path):
    secret = "sk-evalartifact123456"
    item = make_item()
    url = "https://example.com/fact?api_key=" + secret
    store = EvidenceStore()
    store.register_source(url, f"api_key={secret} supports the claim.")
    evidence = store.add(f"claim with {secret}", f"api_key={secret} supports the claim.", url)
    assert evidence is not None
    evidence.support = "supported"

    tracer = Tracer(f"question with {secret}")
    with tracer.activate():
        with tracer.span(f"span {secret}", kind="stage", note=f"Bearer {secret}") as span:
            span.attributes["api_key"] = secret

    result = PipelineResult(
        question=f"question with {secret}",
        store=store,
        trace=tracer,
        plan=Plan(
            restated=f"question with {secret}",
            sub_questions=[
                SubQuestion(
                    question=f"sub-question {index} {secret}",
                    search_query=f"query {index} {secret}",
                    why=f"reason {index} {secret}",
                )
                for index in range(3)
            ],
        ),
        verification=VerificationReport(
            contradictions=[
                Contradiction(ids=["ev_11111111", "ev_22222222"], why=f"Bearer {secret}")
            ]
        ),
    )
    result.report = SimpleNamespace(markdown=f"# Report\n\nSecret test {secret}\n")
    record = make_record(
        item_id=item.id,
        question=item.question,
        error=f"plan: api_key={secret}",
        stage_errors={"plan": f"Authorization: Bearer {secret}"},
    )

    write_item(tmp_path, item, result, record)

    folder = tmp_path / item.id
    files = [path for path in folder.rglob("*") if path.is_file()]
    assert {path.name for path in files} >= {
        "report.md",
        "evidence.json",
        "conflicts.json",
        "plan.json",
        "trace.json",
        "trace.html",
        "record.json",
    }
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert secret not in text, path.name
    assert "*" * len(secret) in (folder / "report.md").read_text(encoding="utf-8")


def test_write_json_redacts_secrets_before_writing(tmp_path):
    secret = "sk-evaljson123456"
    path = tmp_path / "payload.json"

    _write_json(
        path,
        {
            "api_key": secret,
            "error": f"Authorization: Bearer {secret}",
            "safe": "visible",
        },
    )

    text = path.read_text(encoding="utf-8")
    assert secret not in text
    assert "*" * len(secret) in text
    assert json.loads(text)["safe"] == "visible"


# --------------------------------------------------------------------------- #
# metric arithmetic
# --------------------------------------------------------------------------- #
def make_record(**overrides) -> RunRecord:
    payload = {
        "item_id": "t-1",
        "category": "asyncio",
        "question": "q",
        "ok": True,
        "report_ok": True,
        "support": {"supported": 3, "partial": 1, "unsupported": 1, "contradicted": 0},
        "evidence_total": 6,
        "evidence_verified": 5,
        "evidence_citable": 4,
        "evidence_cited": 2,
        "citations": 4,
        "unsupported_citations": 0,
        "keyword_hits": ["a"],
        "keyword_misses": ["b"],
        "tokens_total": 1000,
        "duration_s": 10.0,
    }
    payload.update(overrides)
    return RunRecord(**payload)


def test_support_rate_counts_partial_as_supported():
    record = make_record()
    assert support_rate(record) == pytest.approx(0.8)


def failed(**overrides) -> RunRecord:
    payload = {"ok": False, "report_ok": False, "citations": 0}
    payload.update(overrides)
    return make_record(**payload)


def test_classifier_keeps_the_specific_writer_cause_ahead_of_its_symptoms():
    empty = failed(
        writer_errors=[
            "no_citations: the draft cites no evidence id",
            "empty_draft: the writer returned no markdown",
        ]
    )

    assert classify_failure(empty) == "empty_draft"
    assert (
        classify_failure(failed(writer_errors=["no_citations: no ids"]))
        == "no_citations"
    )
    assert (
        classify_failure(failed(writer_errors=["uncited_paragraph: no citation"]))
        == "uncited_prose"
    )
    assert (
        classify_failure(
            failed(writer_errors=["insufficient_sources: only 1 distinct source"])
        )
        == "quality_gate"
    )
    assert (
        classify_failure(failed(writer_errors=["missing_section: no Summary"]))
        == "writer_contract"
    )


def test_classifier_names_the_run_level_causes():
    assert (
        classify_failure(
            failed(
                error="timeout after 600s",
                stage_errors={"pipeline": "timeout after 600s"},
            )
        )
        == "timeout"
    )
    assert (
        classify_failure(failed(error="plan: PermanentLLMError: HTTP 402: no credits"))
        == "provider_unavailable"
    )
    assert provider_unavailable(
        failed(error="plan: PermanentLLMError: HTTP 402: no credits")
    )
    assert (
        classify_failure(failed(stage_errors={"verify": "LLMError: HTTP 429: slow"}))
        == "provider_unavailable"
    )
    assert (
        classify_failure(failed(stage_errors={"verify": "ValueError: bad json"}))
        == "stage_error"
    )
    assert (
        classify_failure(failed(error="plan: ValueError: boom"))
        == "pipeline_error"
    )
    assert classify_failure(failed(citations=3)) == "unknown"
    assert classify_failure(make_record()) is None


def test_failure_counts_include_only_observed_kinds_in_a_stable_order():
    records = [
        make_record(),
        failed(error="timeout after 600s"),
        failed(writer_errors=["empty_draft: no markdown"]),
        failed(writer_errors=["empty_draft: no markdown"]),
    ]

    assert failure_counts(records) == {"timeout": 1, "empty_draft": 2}
    assert summarize(records)["failures"] == {"timeout": 1, "empty_draft": 2}
    assert failure_counts([make_record()]) == {}


def test_markdown_lists_failure_buckets_and_omits_absent_ones():
    summary = summarize([make_record(), failed(error="timeout after 600s")])

    markdown = to_markdown(summary)

    assert "failures: timeout 1" in markdown
    assert "empty_draft" not in markdown


def test_support_rate_is_zero_when_nothing_was_judged():
    assert support_rate(make_record(support={})) == 0.0


def test_strict_support_rate_does_not_count_partial_as_supported():
    record = make_record()
    assert support_rate(record) == pytest.approx(0.8)
    assert strict_support_rate(record) == pytest.approx(0.6)


def test_summary_reports_both_support_definitions():
    summary = summarize([make_record()])
    assert summary["support_rate"] == pytest.approx(0.8)
    assert summary["strict_support_rate"] == pytest.approx(0.6)
    markdown = to_markdown(summary)
    assert "claim support (supported + partial)" in markdown
    assert "strict claim support (supported only)" in markdown


def test_citation_precision_penalises_bad_citations():
    assert citation_precision(make_record()) == 1.0
    assert citation_precision(make_record(unsupported_citations=1)) == pytest.approx(0.75)
    assert citation_precision(make_record(citations=0, unsupported_citations=0)) == 0.0


def test_citation_coverage_is_cited_over_citable():
    assert citation_coverage(make_record()) == pytest.approx(0.5)


def test_cost_total_is_na_if_any_record_was_not_priced():
    priced = make_record(cost_usd=0.0)
    unknown = make_record(item_id="t-2", cost_usd=None)

    summary = summarize([priced])
    assert summary["total_cost_usd"] == 0.0
    assert summary["mean_cost_usd"] == 0.0

    summary = summarize([priced, unknown])
    assert summary["total_cost_usd"] is None
    assert summary["mean_cost_usd"] is None


def test_an_unpriced_model_makes_the_total_unknown():
    summary = summarize(
        [make_record(cost_usd=0.0, unpriced_models=["mystery-model"])]
    )
    assert summary["total_cost_usd"] is None
    assert summary["unpriced_models"] == ["mystery-model"]
    assert citation_coverage(make_record(evidence_citable=0)) == 0.0


def test_keyword_recall():
    assert keyword_recall(make_record()) == pytest.approx(0.5)
    assert keyword_recall(make_record(keyword_hits=[], keyword_misses=[])) == 0.0


def test_success_requires_ok_report_and_a_citation():
    assert successful(make_record())
    assert not successful(make_record(report_ok=False))
    assert not successful(make_record(citations=0))


def test_run_record_round_trip_ignores_unknown_keys():
    record = make_record()
    payload = record.to_dict()
    payload["future_field"] = "ignored"
    assert RunRecord.from_dict(payload) == record


# --------------------------------------------------------------------------- #
# aggregation and comparison
# --------------------------------------------------------------------------- #
def test_summary_is_a_macro_average():
    short = make_record(tokens_total=100, duration_s=1.0)
    long = make_record(tokens_total=900, duration_s=3.0, support={}, citations=0)
    summary = summarize([short, long])
    assert summary["n"] == 2
    assert summary["success_rate"] == pytest.approx(0.5)
    assert summary["mean_tokens"] == pytest.approx(500)
    assert summary["mean_seconds"] == pytest.approx(2.0)
    assert summary["total_tokens"] == 1000


def test_summary_bootstrap_intervals_are_deterministic():
    records = [
        make_record(
            item_id=f"t-{index}",
            ok=index % 2 == 0,
            report_ok=index % 2 == 0,
            support={"supported": 3, "partial": 1} if index % 2 == 0 else {},
            tokens_total=500 + index * 10,
        )
        for index in range(10)
    ]

    first = summarize(records)
    second = summarize(records)

    assert first["ci95"] == second["ci95"]
    assert first["ci"]["method"] == "cluster bootstrap over questions"
    assert first["ci"]["iterations"] == 2000
    assert first["ci95"]["success_rate"][0] <= first["ci95"]["success_rate"][1]
    assert "95% CI" in to_markdown(first)


def test_single_question_bootstrap_is_degenerate():
    summary = summarize([make_record()])
    assert summary["ci95"]["success_rate"] == [1.0, 1.0]
    assert summary["ci95"]["support_rate"] == [0.8, 0.8]


def test_undefined_precision_has_no_confidence_interval():
    summary = summarize([make_record(citations=0, unsupported_citations=0)])
    assert summary["citation_precision"] is None
    assert "citation_precision" not in summary["ci95"]


def test_unjudged_run_marks_support_as_unavailable_not_zero():
    summary = summarize([make_record(support={})])

    assert summary["support_rate"] is None
    assert summary["strict_support_rate"] is None
    assert "support_rate" not in summary["ci95"]
    assert "strict_support_rate" not in summary["ci95"]
    assert "claim support (supported + partial) | n/a" in to_markdown(summary)


def test_compare_treats_unmeasured_support_as_not_applicable():
    result = compare(
        {"success_rate": 1.0, "support_rate": None, "citation_precision": 1.0},
        {"success_rate": 1.0, "support_rate": None, "citation_precision": 1.0},
    )

    support_row = next(row for row in result["rows"] if row["metric"] == "support_rate")
    assert support_row["baseline"] is None
    assert support_row["delta"] is None
    assert result["regressions"] == []


def test_bootstrap_can_be_disabled_for_cheap_recomputation():
    summary = summarize([make_record()], bootstrap=False)
    assert "ci95" not in summary
    assert "ci" not in summary


def test_summary_percentiles():
    records = [
        make_record(tokens_total=n) for n in (100, 200, 300, 400)
    ]
    summary = summarize(records)
    assert summary["p50_tokens"] == pytest.approx(250)
    assert summary["p90_tokens"] == pytest.approx(370)


def test_summary_groups_categories():
    records = [
        make_record(category="asyncio"),
        make_record(category="http", tokens_total=2000),
    ]
    summary = summarize(records)
    assert summary["by_category"]["asyncio"]["n"] == 1
    assert summary["by_category"]["http"]["mean_tokens"] == pytest.approx(2000)


def test_summary_precision_is_micro_averaged_over_citations():
    clean = make_record(citations=10, unsupported_citations=0)
    broken = make_record(citations=10, unsupported_citations=1)
    summary = summarize([clean, broken])
    assert summary["citation_precision"] == pytest.approx(0.95)


def test_summary_precision_is_none_when_the_run_cited_nothing():
    summary = summarize([make_record(citations=0, unsupported_citations=0)])
    assert summary["citation_precision"] is None
    assert "n/a" in to_markdown(summary)


def test_repair_rate_is_unknown_not_zero_when_the_run_predates_the_field():
    summary = summarize([make_record()])
    assert summary["repair_rate"] is None
    assert "n/a" in to_markdown(summary)


def test_repair_rate_counts_only_runs_that_recorded_it():
    summary = summarize(
        [
            make_record(writer_repaired=True),
            make_record(writer_repaired=False),
            make_record(writer_repaired=None),
        ]
    )
    assert summary["repair_rate"] == pytest.approx(0.5)


def test_compare_flags_a_broken_invariant_first():
    baseline = summarize([make_record()])
    candidate = summarize([make_record(unsupported_citations=2, citations=4)])
    result = compare(baseline, candidate)
    assert any("unsupported citations" in line for line in result["regressions"])
    assert any("precision" in line for line in result["regressions"])


def test_compare_reports_improvements_without_flags():
    baseline = summarize([make_record(support={"supported": 1, "partial": 0, "unsupported": 1, "contradicted": 0})])
    candidate = summarize([make_record()])
    result = compare(baseline, candidate)
    assert result["regressions"] == []
    deltas = {row["metric"]: row["delta"] for row in result["rows"]}
    assert deltas["support_rate"] > 0
