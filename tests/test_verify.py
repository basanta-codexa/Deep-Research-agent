from __future__ import annotations

import asyncio
import json

import pytest

from research_agent.evidence import Evidence, EvidenceStore
from research_agent.llm import LLMResponse, Message, Usage
from research_agent.verify import (
    CONFLICT_PROMPT,
    JUDGE_PROMPT,
    ClaimVerifier,
    Contradiction,
    SupportJudgement,
    VerificationReport,
    apply_verification,
    source_tier,
    verify_store,
)

DOC = "https://docs.python.org/3/library/asyncio-task.html"
BLOG = "https://runebook.dev/en/docs/python/library/asyncio-task"
SO = "https://stackoverflow.com/questions/1"


class FakeClient:
    """Scripted LLM client: no network, deterministic order."""

    def __init__(self, replies: list[object]) -> None:
        self.replies = list(replies)
        self.calls = 0
        self.messages: list[list[Message]] = []

    async def chat(self, messages, *, tools=None, temperature=None, max_tokens=None, json_mode=False):
        self.calls += 1
        self.messages.append(list(messages))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return LLMResponse(
            message=Message.assistant(str(reply)),
            model="fake",
            usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )


def make_store() -> EvidenceStore:
    store = EvidenceStore()
    store.register_source(DOC, "The first exception is propagated to the caller.")
    store.register_source(BLOG, "The remaining tasks are cancelled on failure.")
    one = store.add("propagates first exception", "The first exception is propagated to the caller.", DOC)
    two = store.add("cancels remaining tasks", "The remaining tasks are cancelled on failure.", BLOG)
    assert one is not None and two is not None
    return store


def test_source_tier_is_deterministic():
    assert source_tier(DOC) == "primary"
    assert source_tier("https://docs.python.org/3/") == "primary"
    assert source_tier(SO) == "community"
    assert source_tier(BLOG) == "aggregator"
    assert source_tier("https://www.superfastpython.com/x") == "aggregator"
    assert source_tier("https://example.com/x") == "unknown"


def test_judge_parses_json_in_plain_mode():
    client = FakeClient(['{"verdict": "supported", "reason": "says the same thing"}'])
    judgement, usage = asyncio.run(ClaimVerifier(client).judge("claim", "quote"))
    assert judgement.verdict == "supported"
    assert usage.total_tokens == 15
    assert client.calls == 1


def test_judge_retries_when_first_reply_is_not_json():
    client = FakeClient(
        ["I think it is supported!", '{"verdict": "partial", "reason": "close enough"}']
    )
    judgement, _ = asyncio.run(ClaimVerifier(client).judge("claim", "quote"))
    assert judgement.verdict == "partial"
    assert client.calls == 2


def test_judge_sends_source_context_to_the_model():
    client = FakeClient(['{"verdict": "supported", "reason": "ok"}'])
    asyncio.run(
        ClaimVerifier(client).judge(
            "claim", "quote", source="docs.python.org", trust="primary"
        )
    )
    user = client.messages[0][1].content
    assert "SOURCE: docs.python.org (primary)" in user
    assert "CLAIM: claim" in user
    assert "QUOTE: quote" in user


def test_verify_items_records_failures_instead_of_crashing():
    store = make_store()
    items = list(store.items)
    client = FakeClient(
        ['{"verdict": "supported", "reason": "ok"}', RuntimeError("network down")]
    )
    report = asyncio.run(ClaimVerifier(client).verify_items(items, concurrency=1))
    assert len(report.judgements) == 1
    assert len(report.errors) == 1
    users = [messages[1].content for messages in client.messages]
    assert any("SOURCE: docs.python.org (primary)" in text for text in users)
    assert any("SOURCE: runebook.dev (aggregator)" in text for text in users)


def test_find_conflicts_drops_groups_with_dangling_ids():
    store = make_store()
    items = list(store.items)
    dangling = json.dumps(
        {"conflicts": [{"ids": [items[0].id, "ev_99999999"], "why": "invented"}]}
    )
    client = FakeClient([dangling])
    conflicts, _ = asyncio.run(ClaimVerifier(client).find_conflicts(items))
    assert conflicts == []


def test_find_conflicts_keeps_real_pairs():
    store = make_store()
    items = list(store.items)
    valid = json.dumps(
        {"conflicts": [{"ids": [items[0].id, items[1].id], "why": "opposite"}]}
    )
    client = FakeClient([valid])
    conflicts, _ = asyncio.run(ClaimVerifier(client).find_conflicts(items))
    assert len(conflicts) == 1
    assert conflicts[0].ids == [items[0].id, items[1].id]


def test_apply_verification_fails_closed_on_errors():
    store = make_store()
    items = list(store.items)
    report = VerificationReport(
        judgements={items[0].id: SupportJudgement(verdict="supported", reason="ok")},
        errors={items[1].id: "provider timeout"},
    )
    apply_verification(store, report)
    assert items[0].support == "supported"
    assert items[0].trust == "primary"
    assert items[1].support == "unjudged"
    assert items[1].trust == "aggregator"
    assert items[0] in store.citable()
    assert items[1] not in store.citable()


def test_verify_store_retries_transient_failures_sequentially():
    store = make_store()
    client = FakeClient(
        [
            '{"verdict": "supported", "reason": "ok"}',
            RuntimeError("429"),
            '{"verdict": "partial", "reason": "retried"}',
        ]
    )
    report = asyncio.run(
        verify_store(client, store, check_conflicts=False, concurrency=1)
    )
    assert report.errors == {}
    assert len(report.judgements) == 2
    verdicts = sorted(j.verdict for j in report.judgements.values())
    assert verdicts == ["partial", "supported"]


def test_verify_store_marks_unjudged_when_retry_also_fails():
    store = make_store()
    client = FakeClient(
        [
            '{"verdict": "supported", "reason": "ok"}',
            RuntimeError("429"),
            RuntimeError("429 again"),
        ]
    )
    report = asyncio.run(
        verify_store(client, store, check_conflicts=False, concurrency=1)
    )
    assert len(report.errors) == 1
    unjudged = [item for item in store.items if item.support == "unjudged"]
    assert len(unjudged) == 1
    assert unjudged[0] not in store.citable()


def test_contradiction_dataclass_is_serialisable():
    from dataclasses import asdict

    conflict = Contradiction(ids=["ev_11111111", "ev_22222222"], why="opposite")
    assert asdict(conflict)["ids"] == ["ev_11111111", "ev_22222222"]


# --------------------------------------------------------------------------- #
# Phase 1 verdict and conflict matrix
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "verdict",
    ["supported", "partial", "unsupported", "contradicted"],
)
def test_each_supported_verdict_is_parsed(verdict: str):
    client = FakeClient(
        [json.dumps({"verdict": verdict, "reason": f"judged {verdict}"})]
    )
    judgement, _ = asyncio.run(ClaimVerifier(client).judge("claim", "quote"))
    assert judgement.verdict == verdict
    assert judgement.reason == f"judged {verdict}"


def test_verification_counts_cover_all_four_verdicts():
    report = VerificationReport(
        judgements={
            "ev_1": SupportJudgement(verdict="supported"),
            "ev_2": SupportJudgement(verdict="supported"),
            "ev_3": SupportJudgement(verdict="partial"),
            "ev_4": SupportJudgement(verdict="unsupported"),
            "ev_5": SupportJudgement(verdict="contradicted"),
        }
    )
    assert report.counts() == {
        "supported": 2,
        "partial": 1,
        "unsupported": 1,
        "contradicted": 1,
    }


def test_invalid_verdict_fails_closed_as_unjudged():
    store = make_store()
    item = store.items[0]
    invalid = json.dumps({"verdict": "maybe", "reason": "not a legal verdict"})
    client = FakeClient([invalid, invalid, invalid])
    report = asyncio.run(
        ClaimVerifier(client).verify_items([item], concurrency=1)
    )

    assert item.id in report.errors
    assert item.id not in report.judgements
    apply_verification(store, report)
    assert item.support == "unjudged"
    assert item not in store.citable()


def test_judge_strictness_prompt_and_redacted_reason():
    assert "always" in JUDGE_PROMPT and "partial" in JUDGE_PROMPT
    client = FakeClient(
        ['{"verdict": "partial", "reason": "Bearer hidden-token-123"}']
    )
    judgement, _ = asyncio.run(ClaimVerifier(client).judge("claim", "quote"))
    assert "hidden-token-123" not in judgement.reason
    assert judgement.verdict == "partial"


def test_find_conflicts_handles_malformed_entries_duplicates_and_redacts_why():
    store = make_store()
    items = list(store.items)
    one, two = items[0].id, items[1].id
    payload = {
        "conflicts": [
            "not a dict",
            {"ids": "not a list", "why": "malformed"},
            {"ids": [one, one], "why": "duplicate only"},
            {"ids": [one, "ev_deadbeef"], "why": "dangling"},
            {"ids": [one, one, two], "why": "real duplicate id"},
            {"ids": [one, two], "why": "Bearer hidden-token-123"},
            {"ids": None, "why": "missing ids"},
        ]
    }
    client = FakeClient([json.dumps(payload)])
    conflicts, usage = asyncio.run(ClaimVerifier(client).find_conflicts(items))

    assert [conflict.ids for conflict in conflicts] == [
        [one, two],
        [one, two],
    ]
    assert conflicts[0].why == "real duplicate id"
    assert "hidden-token-123" not in conflicts[1].why
    assert "*" * len("hidden-token-123") in conflicts[1].why
    assert usage.total_tokens == 15


@pytest.mark.parametrize(
    "payload",
    [
        {"conflicts": 5},
        {"conflicts": None},
        {"conflicts": "not-a-list"},
        "[]",
    ],
)
def test_find_conflicts_degrades_on_malformed_payloads(payload):
    store = make_store()
    items = list(store.items)
    client = FakeClient([json.dumps(payload)])
    conflicts, _ = asyncio.run(ClaimVerifier(client).find_conflicts(items))
    assert conflicts == []


def test_find_conflicts_degrades_to_no_conflicts_when_scan_fails():
    store = make_store()
    items = list(store.items)
    client = FakeClient(
        [RuntimeError("provider down")] * 3
    )
    conflicts, usage = asyncio.run(ClaimVerifier(client).find_conflicts(items))
    assert conflicts == []
    assert usage.total_tokens == 0


def test_conflict_prompt_rejects_near_conflicts_and_invented_pairs():
    assert "NOT a conflict" in CONFLICT_PROMPT
    assert "different Python versions" in CONFLICT_PROMPT
    assert "merely narrower" in CONFLICT_PROMPT
    assert "Do not invent conflicts" in CONFLICT_PROMPT
    # A model returning an empty list for near-conflicts is accepted as-is.
    store = make_store()
    client = FakeClient(['{"conflicts": []}'])
    conflicts, _ = asyncio.run(ClaimVerifier(client).find_conflicts(store.items))
    assert conflicts == []


def test_verification_errors_and_reasons_are_redacted():
    store = make_store()
    one, two = store.items
    report = VerificationReport(
        judgements={
            one.id: SupportJudgement(
                verdict="supported", reason="admin Bearer hidden-token-123"
            )
        },
        errors={
            two.id: "RuntimeError: api_key=hidden-token-123",
        },
    )
    apply_verification(store, report)

    assert "hidden-token-123" not in one.support_reason
    assert "hidden-token-123" not in two.support_reason
    assert two.support == "unjudged"
    assert two not in store.citable()


def test_verify_items_bounds_concurrency():
    class SlowClient:
        def __init__(self) -> None:
            self.active = 0
            self.peak = 0

        async def chat(self, messages, **kwargs):
            self.active += 1
            self.peak = max(self.peak, self.active)
            try:
                await asyncio.sleep(0.02)
                return LLMResponse(
                    message=Message.assistant(
                        '{"verdict": "supported", "reason": "ok"}'
                    ),
                    model="fake",
                    usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
                )
            finally:
                self.active -= 1

    client = SlowClient()
    items = [
        Evidence(
            id=f"ev_{index:08x}",
            claim=f"claim {index}",
            quote=f"quote {index}",
            url=DOC,
        )
        for index in range(5)
    ]
    report = asyncio.run(
        ClaimVerifier(client, concurrency=2).verify_items(items)
    )

    assert client.peak == 2
    assert client.active == 0
    assert len(report.judgements) == 5
    assert report.usage.total_tokens == 10


def test_verify_items_releases_semaphore_after_exception_and_cancellation(monkeypatch):
    active = 0
    peak = 0

    async def fake_judge(self, claim, quote, *, source="", trust="unknown"):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.01)
            if claim == "explode":
                raise RuntimeError("boom")
            if claim == "cancel":
                raise asyncio.CancelledError()
            return (
                SupportJudgement(verdict="supported", reason="ok"),
                Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            )
        finally:
            active -= 1

    monkeypatch.setattr(ClaimVerifier, "judge", fake_judge)
    items = [
        Evidence(id=f"ev_{index:08x}", claim=name, quote="q", url=DOC)
        for index, name in enumerate(["explode", "cancel", "ok1", "ok2"])
    ]
    verifier = ClaimVerifier(object(), concurrency=1)

    report = asyncio.run(verifier.verify_items(items))

    assert peak == 1
    assert active == 0
    assert set(report.judgements) == {items[2].id, items[3].id}
    assert items[0].id in report.errors
    assert items[1].id not in report.judgements
