"""Claim-level verification: does the quote actually say what the claim says?

Step 7 proved quotes are *real*. It could not prove they are *relevant*. The
canonical example sits in this project's own store:

    claim:  gather cancels the other coroutines
    quote:  "The tasks that haven't completed are cancelled, and gather
             re-raises the first exception."
    match:  exact   <- the sentence is really on the page

Mechanically verified, factually wrong: `asyncio.gather` does not cancel the
siblings. A quote can be genuine and still not support the claim, or support it
while being wrong about the world.

So this step asks two different questions:

  1. **Support** — given claim and quote only, does the quote entail the claim?
     One model call per pair, deliberately isolated: a judge that sees other
     evidence starts reasoning about the topic instead of the text.

  2. **Conflict** — do two claims from different sources assert incompatible
     things? One call over all claims, because this is the one judgement that
     cannot be made pairwise in isolation.

Plus a deterministic trust tier from the domain, because "docs.python.org" and
"a 2019 blog post" should not weigh the same in the report.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Literal, Sequence
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from .authority import (
    AGGREGATOR_PATTERNS,
    COMMUNITY_DOMAINS,
    PRIMARY_DOMAINS,
    source_tier,
    trust_rank,
)
from .evidence import Evidence, EvidenceStore
from .llm import LLMClient, Message, Usage
from .redaction import redact_text
from .structured import complete_json

Verdict = Literal["supported", "partial", "unsupported", "contradicted"]

_JSON_OBJECT = re.compile(r"\{.*\}", re.DOTALL)

JUDGE_PROMPT = """You check whether one quoted sentence supports one claimed statement.

You receive CLAIM, QUOTE, and SOURCE (domain and deterministic trust tier). The
quote is a real sentence from a real page; your job is not to fact-check the
world, only to decide what the quote itself says.

Verdicts:
- "supported": read literally, the quote states what the claim states.
- "partial": the quote supports part of the claim, or needs an unstated assumption.
- "unsupported": the quote is real and related, but does not state the claim.
- "contradicted": the quote says the opposite of the claim.

Be strict about words the quote does not contain. If the claim says "always",
"never", "cancels", "guarantees" or names a specific version and the quote does
not, that is "partial" at best. A true quote supporting a different point is
"unsupported" for this claim.

Source awareness: SOURCE is context, never evidence that overrides the quote.
For an "aggregator" or "unknown" source, apply the strictest reading: only
"supported" when the quote literally and completely states the claim; hedge
anything indirect as "partial" or "unsupported". For a "primary" or
"community" source, still reject claims the quote does not actually state.

Return JSON only:
{"verdict": "supported|partial|unsupported|contradicted", "reason": "one sentence"}"""

CONFLICT_PROMPT = """You find pairs of claims that cannot both be true at the same time.

You receive a list of claims, each with an id, gathered from different sources
about the same question.

A conflict is when one claim asserts something and another asserts the negation
of it about the same action. "X cancels the tasks" and "X does not cancel the
tasks" IS a conflict, even when the wording differs.

NOT a conflict: different Python versions, different functions or libraries, or
one claim being merely narrower than the other.

Return JSON only:
{"conflicts": [{"ids": ["ev_aaaaaaaa", "ev_bbbbbbbb"], "why": "one sentence"}]}

Return an empty list only if no pair negates another. Do not invent conflicts."""

__all__ = [
    "AGGREGATOR_PATTERNS",
    "COMMUNITY_DOMAINS",
    "PRIMARY_DOMAINS",
    "source_tier",
    "trust_rank",
    "ClaimVerifier",
    "Contradiction",
    "SupportJudgement",
    "VerificationReport",
    "apply_verification",
    "judge_items",
    "merge_verification_reports",
    "scan_conflicts",
    "verify_store",
]


class SupportJudgement(BaseModel):
    verdict: Verdict
    reason: str = Field(default="", max_length=400)


@dataclass(slots=True)
class Contradiction:
    ids: list[str]
    why: str


@dataclass(slots=True)
class VerificationReport:
    judgements: dict[str, SupportJudgement] = field(default_factory=dict)
    contradictions: list[Contradiction] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    usage: Usage = field(default_factory=Usage)

    def counts(self) -> dict[str, int]:
        counts = {"supported": 0, "partial": 0, "unsupported": 0, "contradicted": 0}
        for judgement in self.judgements.values():
            counts[judgement.verdict] += 1
        return counts


def _parse_json(text: str) -> dict:
    text = (text or "").strip()
    try:
        return json.loads(text)
    except ValueError:
        match = _JSON_OBJECT.search(text)
        if match is None:
            raise
        return json.loads(match.group(0))


class ClaimVerifier:
    def __init__(
        self,
        client: LLMClient,
        *,
        concurrency: int = 4,
        max_tokens: int = 400,
    ) -> None:
        self.client = client
        self.concurrency = max(1, concurrency)
        self.max_tokens = max_tokens

    async def judge(
        self,
        claim: str,
        quote: str,
        *,
        source: str = "",
        trust: str = "unknown",
    ) -> tuple[SupportJudgement, Usage]:
        user = f"CLAIM: {claim}\n\nQUOTE: {quote}"
        if source:
            user += f"\n\nSOURCE: {source} ({trust})"
        messages = [
            Message.system(JUDGE_PROMPT),
            Message.user(user),
        ]

        def parse(text: str) -> SupportJudgement:
            judgement = SupportJudgement.model_validate(_parse_json(text))
            judgement.reason = redact_text(judgement.reason)
            return judgement

        judgement, usage = await complete_json(
            self.client, messages, parse=parse, max_tokens=self.max_tokens
        )
        return judgement, usage

    async def verify_items(
        self, items: Sequence[Evidence], *, concurrency: int | None = None
    ) -> VerificationReport:
        report = VerificationReport()
        semaphore = asyncio.Semaphore(concurrency or self.concurrency)

        async def one(item: Evidence) -> None:
            host = urlsplit(item.url).netloc.lower().removeprefix("www.")
            async with semaphore:
                try:
                    judgement, usage = await self.judge(
                        item.claim,
                        item.quote,
                        source=host or item.url,
                        trust=source_tier(item.url),
                    )
                except Exception as exc:  # never lose the batch to one bad call
                    report.errors[item.id] = redact_text(
                        f"{type(exc).__name__}: {exc}"
                    )
                    return
            report.judgements[item.id] = judgement
            report.usage += usage

        await asyncio.gather(*(one(item) for item in items), return_exceptions=True)
        return report

    async def find_conflicts(
        self, items: Sequence[Evidence], *, max_items: int = 24
    ) -> tuple[list[Contradiction], Usage]:
        chosen = list(items)[:max_items]
        if len(chosen) < 2:
            return [], Usage()

        listing = "\n".join(f"[{item.id}] {item.claim}" for item in chosen)
        messages = [
            Message.system(CONFLICT_PROMPT),
            Message.user(f"CLAIMS:\n{listing}"),
        ]

        try:
            payload, usage = await complete_json(
                self.client, messages, parse=_parse_json, max_tokens=500
            )
        except Exception:
            # A failed conflict scan must not destroy a run that already has
            # support verdicts. Degrade to "no conflicts found, unscanned".
            return [], Usage()

        if not isinstance(payload, dict):
            return [], usage
        raw_conflicts = payload.get("conflicts", [])
        if not isinstance(raw_conflicts, list):
            return [], usage
        known = {item.id for item in chosen}
        conflicts: list[Contradiction] = []
        for raw in raw_conflicts:
            if not isinstance(raw, dict):
                continue
            raw_ids = raw.get("ids", [])
            if not isinstance(raw_ids, list):
                continue
            ids: list[str] = []
            for value in raw_ids:
                evidence_id = str(value)
                if evidence_id in known and evidence_id not in ids:
                    ids.append(evidence_id)
            if len(ids) < 2:
                continue  # hallucinated, dangling, or duplicate id: drop the group
            reasons = raw.get("why", "")
            why = "" if reasons is None else str(reasons)
            conflicts.append(
                Contradiction(
                    ids=ids,
                    why=redact_text(why[:300]),
                )
            )
        return conflicts, usage


def apply_verification(
    store: EvidenceStore, report: VerificationReport, *, trust: bool = True
) -> None:
    """Write verdicts back onto the store so the writer sees them."""
    for item in store.items:
        judgement = report.judgements.get(item.id)
        if judgement is not None:
            item.support = judgement.verdict
            item.support_reason = redact_text(judgement.reason)
        elif item.id in report.errors:
            # Fail closed: an item we could not judge is not citable, even though
            # its quote was verified. "Unchecked" would let a 429-shaped hole
            # into the report.
            item.support = "unjudged"
            item.support_reason = redact_text(report.errors[item.id][:300])
        if trust:
            item.trust = source_tier(item.url)


async def judge_items(
    client: LLMClient,
    items: Sequence[Evidence],
    *,
    concurrency: int = 4,
) -> VerificationReport:
    """Judge support for the supplied items, retrying transient failures.

    Does not apply verdicts to a store and does not scan conflicts, so the
    adaptive research loop can verify only the new evidence of each round and
    then combine the reports.
    """
    verifier = ClaimVerifier(client, concurrency=concurrency)
    report = await verifier.verify_items(items)

    # Free tiers drop calls under burst; retry the failures one at a time before
    # giving up on them.
    if report.errors:
        retry_ids = set(report.errors)
        retry_items = [item for item in items if item.id in retry_ids]
        report.errors.clear()
        second = await verifier.verify_items(retry_items, concurrency=1)
        report.judgements.update(second.judgements)
        report.errors.update(second.errors)
        report.usage += second.usage
    return report


async def scan_conflicts(
    client: LLMClient,
    items: Sequence[Evidence],
    *,
    concurrency: int = 4,
) -> tuple[list[Contradiction], Usage]:
    """Run the conflict scan over already verified items."""
    verifier = ClaimVerifier(client, concurrency=concurrency)
    return await verifier.find_conflicts(items)


def merge_verification_reports(
    target: VerificationReport,
    update: VerificationReport,
    *,
    replace_conflicts: bool = False,
) -> VerificationReport:
    """Merge one round's verification into the accumulated report."""
    target.judgements.update(update.judgements)
    for evidence_id in update.judgements:
        target.errors.pop(evidence_id, None)
    target.errors.update(update.errors)
    target.usage += update.usage
    if replace_conflicts:
        target.contradictions = list(update.contradictions)
    return target


async def verify_store(
    client: LLMClient,
    store: EvidenceStore,
    *,
    check_conflicts: bool = True,
    concurrency: int = 4,
) -> VerificationReport:
    items = store.verified_items  # judging unverified quotes is wasted money
    report = await judge_items(client, items, concurrency=concurrency)
    if check_conflicts:
        conflicts, usage = await scan_conflicts(
            client, items, concurrency=concurrency
        )
        report.contradictions = conflicts
        report.usage += usage
    apply_verification(store, report)
    return report
