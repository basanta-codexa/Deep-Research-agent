"""Re-judge a saved eval run with a different model.

The pipeline's support verdicts come from the judge it was configured with. The
eval reports those same verdicts, which makes the headline "claim support" a
self-judgement. This command replays only the support judgement over the
persisted evidence with a *different* model and writes a separate summary. The
original run is never modified.

    python -m evals.rejudge evals/runs/base --judge-model openai/gpt-oss-120b
    python -m evals.rejudge evals/runs/base --judge-model llama-3.3-70b-versatile \\
        --out evals/runs/base/rejudge-llama

Only verified evidence is sent to the judge. The quote-in-page gate is already
recorded in `evidence.json`; re-judging a quote that was never found would pay
for an opinion about a fabricated span.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from research_agent.config import Settings
from research_agent.evidence import EvidenceStore
from research_agent.llm import Usage, create_client
from research_agent.redaction import redact_text, redact_value
from research_agent.verify import ClaimVerifier, VerificationReport

from .harness import load_record
from .metrics import (
    BAD_SUPPORT,
    JUDGED_VERDICTS,
    RunRecord,
    successful,
    summarize,
    to_markdown,
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def load_records(run_dir: Path) -> list[RunRecord]:
    """Load records, preferring the per-question copy written by step 12a."""
    path = run_dir / "summary.json"
    if not path.exists():
        raise SystemExit(f"no summary.json in {run_dir}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    records: list[RunRecord] = []
    for row in payload.get("records", []):
        record = RunRecord.from_dict(row)
        per_item = load_record(run_dir, record.item_id)
        if per_item is not None:
            record = per_item
        records.append(record)
    if not records:
        raise SystemExit(f"no per-question records in {run_dir}")
    return records


@dataclass(slots=True)
class SelectionOptions:
    """How much of a run to send to the independent judge.

    `targeted` is the quota-conscious default: only low-confidence claims,
    conflict-related claims, and a deterministic sample of completed reports
    are re-judged. `all` restores the exhaustive replay.
    """

    mode: str = "targeted"
    sample_reports: int = 3
    seed: int = 7
    max_claims: int = 0  # 0 = unlimited

    def __post_init__(self) -> None:
        if self.mode not in {"targeted", "all"}:
            raise ValueError(f"unknown rejudge mode: {self.mode!r}")
        if self.sample_reports < 0:
            raise ValueError("sample_reports must be >= 0")
        if self.max_claims < 0:
            raise ValueError("max_claims must be >= 0")


@dataclass(slots=True)
class PlannedRecord:
    record: RunRecord
    store: EvidenceStore | None
    verified_claims: int = 0
    considered_claims: int = 0
    selected_ids: list[str] = field(default_factory=list)
    reasons: dict[str, list[str]] = field(default_factory=dict)
    conflict_ids: list[str] = field(default_factory=list)
    sampled_report: bool = False
    conflict_fallback: bool = False
    skipped: str | None = None


def _extract_conflict_ids(payload: Any) -> list[str]:
    if isinstance(payload, dict):
        raw = payload.get("conflicts")
        if raw is None and "ids" in payload:
            raw = [payload]
    else:
        raw = payload
    if not isinstance(raw, list):
        return []
    ids: list[str] = []
    for entry in raw:
        if isinstance(entry, dict):
            values = entry.get("ids", [])
        elif isinstance(entry, (list, tuple)):
            values = entry
        elif isinstance(entry, str):
            values = [entry]
        else:
            values = []
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, (list, tuple)):
            continue
        for value in values:
            text = str(value)
            if text and text not in ids:
                ids.append(text)
    return ids


def load_conflict_ids(item_dir: Path, store: EvidenceStore) -> list[str]:
    """Read optional persisted conflict ids for one question.

    New runs write `conflicts.json`; older evidence artifacts have no conflict
    ids, which the caller handles with a conservative record-level fallback.
    """
    for filename in ("conflicts.json", "evidence.json"):
        path = item_dir / filename
        if not path.exists():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        known = [
            evidence_id
            for evidence_id in _extract_conflict_ids(payload)
            if store.get(evidence_id) is not None
        ]
        if known:
            return known
    return []


def sample_completed_reports(
    records: list[RunRecord], count: int, *, seed: int = 7
) -> set[str]:
    """Deterministic sample of successful report ids, independent of input order."""
    if count <= 0:
        return set()
    completed = sorted({record.item_id for record in records if successful(record)})
    if not completed:
        return set()
    if count >= len(completed):
        return set(completed)
    return set(random.Random(seed).sample(completed, count))


_REASON_PRIORITY = {
    "conflict": 0,
    "conflict_record": 0,
    "low_confidence": 1,
    "sampled_report": 2,
    "all": 3,
}


def _reason_priority(reasons: list[str]) -> int:
    return min((_REASON_PRIORITY.get(reason, 9) for reason in reasons), default=9)


def _reason_counts(reasons: dict[str, list[str]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for values in reasons.values():
        for reason in values:
            counts[reason] = counts.get(reason, 0) + 1
    return dict(sorted(counts.items()))


def build_selection_plan(
    run_dir: Path,
    records: list[RunRecord],
    options: SelectionOptions | None = None,
) -> list[PlannedRecord]:
    """Choose claims to re-judge without loading a model client."""
    options = options or SelectionOptions()
    sampled = (
        sample_completed_reports(
            records, options.sample_reports, seed=options.seed
        )
        if options.mode == "targeted"
        else set()
    )
    plans: list[PlannedRecord] = []
    for record in records:
        item_dir = Path(run_dir) / record.item_id
        evidence_path = item_dir / "evidence.json"
        if not evidence_path.exists():
            plans.append(
                PlannedRecord(
                    record=record, store=None, skipped="missing evidence"
                )
            )
            continue
        store = EvidenceStore.load(evidence_path)
        verified = store.verified_items
        conflict_ids = load_conflict_ids(item_dir, store)
        sampled_report = record.item_id in sampled
        conflict_fallback = (
            options.mode == "targeted"
            and record.contradictions > 0
            and not conflict_ids
        )
        reasons: dict[str, list[str]] = {}
        for item in verified:
            if options.mode == "all":
                reasons[item.id] = ["all"]
                continue
            item_reasons: list[str] = []
            if item.id in conflict_ids:
                item_reasons.append("conflict")
            if conflict_fallback:
                item_reasons.append("conflict_record")
            if item.confidence == "low":
                item_reasons.append("low_confidence")
            if sampled_report:
                item_reasons.append("sampled_report")
            if item_reasons:
                reasons[item.id] = item_reasons
        plans.append(
            PlannedRecord(
                record=record,
                store=store,
                verified_claims=len(verified),
                considered_claims=len(reasons),
                reasons=reasons,
                conflict_ids=conflict_ids,
                sampled_report=sampled_report,
                conflict_fallback=conflict_fallback,
            )
        )

    if options.max_claims > 0:
        total = sum(plan.considered_claims for plan in plans)
        if total > options.max_claims:
            ranked: list[tuple[int, int, int, str]] = []
            for plan_index, plan in enumerate(plans):
                if plan.store is None:
                    continue
                order = {
                    item.id: index
                    for index, item in enumerate(plan.store.verified_items)
                }
                for claim_id, reasons in plan.reasons.items():
                    ranked.append(
                        (
                            _reason_priority(reasons),
                            plan_index,
                            order.get(claim_id, 0),
                            claim_id,
                        )
                    )
            ranked.sort(key=lambda row: (row[0], row[1], row[2], row[3]))
            keep = {
                (plan_index, claim_id)
                for _, plan_index, _, claim_id in ranked[: options.max_claims]
            }
            for plan_index, plan in enumerate(plans):
                plan.reasons = {
                    claim_id: reasons
                    for claim_id, reasons in plan.reasons.items()
                    if (plan_index, claim_id) in keep
                }

    for plan in plans:
        if plan.store is None:
            continue
        plan.selected_ids = [
            item.id
            for item in plan.store.verified_items
            if item.id in plan.reasons
        ]
        if not plan.selected_ids and plan.skipped is None:
            plan.skipped = (
                "no targeted claims"
                if options.mode == "targeted"
                else "no verified claims"
            )
    return plans


def summarize_selection(
    details: dict[str, dict], options: SelectionOptions
) -> dict:
    """Aggregate selection metadata, including partial-coverage disclosure."""
    reason_counts: dict[str, int] = {}
    verified = selected = considered = 0
    sampled: list[str] = []
    fallback: list[str] = []
    reports_rejudged = 0
    reports_skipped = 0
    for record_id, detail in details.items():
        selection = detail.get("selection") or {}
        verified += int(selection.get("verified_claims", 0))
        selected += int(selection.get("selected_claims", 0))
        considered += int(selection.get("considered_claims", 0))
        if selection.get("selected_claims"):
            reports_rejudged += 1
        else:
            reports_skipped += 1
        if selection.get("sampled_report"):
            sampled.append(record_id)
        if selection.get("conflict_fallback"):
            fallback.append(record_id)
        for reason, count in (selection.get("reason_counts") or {}).items():
            reason_counts[reason] = reason_counts.get(reason, 0) + int(count)
    return {
        "mode": options.mode,
        "sample_reports": options.sample_reports,
        "seed": options.seed,
        "max_claims": options.max_claims,
        "reports_total": len(details),
        "reports_rejudged": reports_rejudged,
        "reports_skipped": reports_skipped,
        "sampled_reports": sorted(sampled),
        "conflict_fallback_records": sorted(fallback),
        "claims_total": verified,
        "claims_considered": considered,
        "claims_selected": selected,
        "claims_not_rejudged": max(0, verified - selected),
        "truncated_claims": max(0, considered - selected),
        "coverage": round(selected / verified, 4) if verified else None,
        "partial": selected < verified,
        "untouched_verdicts_preserved": True,
        "reasons": dict(sorted(reason_counts.items())),
    }


def apply_judgements(
    record: RunRecord,
    store: EvidenceStore,
    report: VerificationReport,
    *,
    selected_ids: set[str] | None = None,
) -> tuple[RunRecord, dict[str, str]]:
    """Return a copy of the record with support counts from the new verdicts.

    Every *selected* item gets a verdict. A selected item the judge could not
    classify is `unjudged`, not silently dropped: a 429-shaped hole must not look
    like support. When `selected_ids` is given (targeted mode), unselected items
    keep their persisted generation-time verdict. Cited claims are re-scored
    only when `cited_ids` was persisted; older runs predate that field, so their
    citation counts stay untouched.
    """
    rejudged = RunRecord.from_dict(record.to_dict())
    verdicts: dict[str, str] = {}
    support: dict[str, int] = {}

    for item in store.verified_items:
        if selected_ids is not None and item.id not in selected_ids:
            verdict = (
                item.support
                if item.support in JUDGED_VERDICTS
                else "unjudged"
            )
        else:
            judgement = report.judgements.get(item.id)
            verdict = judgement.verdict if judgement is not None else "unjudged"
        verdicts[item.id] = verdict
        support[verdict] = support.get(verdict, 0) + 1

    rejudged.support = support

    # `evidence_citable` is a generation-time count: the evidence that was
    # allowed into the writer's brief. Re-judging support does not change what
    # the writer could have cited, and recomputing it here made citation
    # coverage exceed 100% when a cited claim was downgraded. Keep the original
    # denominator and update only the support verdicts.

    if rejudged.cited_ids:
        bad = 0
        for evidence_id in rejudged.cited_ids:
            item = store.get(evidence_id)
            if item is None or not item.verified:
                bad += 1
                continue
            if selected_ids is not None and evidence_id not in selected_ids:
                verdict = item.support
            else:
                verdict = verdicts.get(evidence_id, "unjudged")
            if verdict in BAD_SUPPORT:
                bad += 1
        rejudged.unsupported_citations = bad
    return rejudged, verdicts


async def rejudge_records(
    run_dir: Path,
    records: list[RunRecord],
    verifier: ClaimVerifier,
    *,
    options: SelectionOptions | None = None,
) -> tuple[list[RunRecord], dict, dict, Usage]:
    options = options or SelectionOptions()
    plans = build_selection_plan(run_dir, records, options)
    rejudged: list[RunRecord] = []
    details: dict[str, dict] = {}
    errors: dict[str, dict[str, str]] = {}
    usage = Usage()

    for plan in plans:
        record = plan.record
        selection = {
            "mode": options.mode,
            "selected_ids": list(plan.selected_ids),
            "selected_claims": len(plan.selected_ids),
            "verified_claims": plan.verified_claims,
            "considered_claims": plan.considered_claims,
            "reasons": {
                claim_id: list(reasons)
                for claim_id, reasons in plan.reasons.items()
            },
            "reason_counts": _reason_counts(plan.reasons),
            "sampled_report": plan.sampled_report,
            "conflict_ids": list(plan.conflict_ids),
            "conflict_fallback": plan.conflict_fallback,
        }
        if plan.store is None:
            evidence_path = Path(run_dir) / record.item_id / "evidence.json"
            # A timed-out question can finish with no evidence at all. It has
            # nothing to re-judge, but dropping it would silently change the
            # denominator and make the run look better. Keep its original
            # record and surface the skip.
            errors[record.item_id] = {
                "evidence": f"missing evidence, record left unchanged: {evidence_path}"
            }
            details[record.item_id] = {
                "skipped": "missing evidence",
                "selection": selection,
            }
            rejudged.append(record)
            continue
        if not plan.selected_ids:
            details[record.item_id] = {
                "skipped": plan.skipped or "no targeted claims",
                "selection": selection,
                "cited_ids": record.cited_ids,
                "support": record.support,
                "verdicts": {},
                "errors": {},
            }
            rejudged.append(record)
            continue

        selected = set(plan.selected_ids)
        selected_items = [
            item for item in plan.store.verified_items if item.id in selected
        ]
        report = await verifier.verify_items(selected_items)
        new_record, _ = apply_judgements(
            record, plan.store, report, selected_ids=selected
        )
        rejudged.append(new_record)
        usage += report.usage
        details[record.item_id] = {
            "selection": selection,
            "rejudged_claims": len(report.judgements),
            "cited_ids": record.cited_ids,
            "support": new_record.support,
            "verdicts": {
                evidence_id: {
                    "verdict": judgement.verdict,
                    "reason": judgement.reason,
                }
                for evidence_id, judgement in report.judgements.items()
            },
            "errors": report.errors,
        }
        if report.errors:
            errors[record.item_id] = report.errors

    return rejudged, details, errors, usage


def missing_cited_ids(run_dir: Path, records: list[RunRecord]) -> list[str]:
    """Old runs predate record.json; a new failed report has an empty list."""
    return [
        record.item_id
        for record in records
        if not record.cited_ids
        and not (run_dir / record.item_id / "record.json").exists()
    ]


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{float(value):.1%}"


def render_markdown(summary: dict, original: dict) -> str:
    lines = [to_markdown(summary, title="Independent re-judge"), ""]
    lines.append("## Compared with the original run")
    lines.append("")
    lines.append("| | original | re-judged |")
    lines.append("| --- | --- | --- |")
    lines.append(
        f"| judge model | `{original.get('judge_model', '')}` | "
        f"`{summary.get('judge_model', '')}` |"
    )
    lines.append(
        f"| support rate (supported + partial) | "
        f"{_pct(original.get('support_rate'))} | "
        f"{_pct(summary.get('support_rate'))} |"
    )
    lines.append(
        f"| strict support rate (supported only) | "
        f"{_pct(original.get('strict_support_rate'))} | "
        f"{_pct(summary.get('strict_support_rate'))} |"
    )
    original_verdicts = original.get("verdicts") or {}
    new_verdicts = summary.get("verdicts") or {}
    lines.append(
        "| verdicts | "
        + ", ".join(f"{key} {value}" for key, value in original_verdicts.items())
        + " | "
        + ", ".join(f"{key} {value}" for key, value in new_verdicts.items())
        + " |"
    )
    lines.append("")
    selection = summary.get("rejudge_selection") or {}
    if selection:
        selected = selection.get("claims_selected", 0)
        total = selection.get("claims_total", 0)
        coverage = selection.get("coverage")
        mode = selection.get("mode", "")
        if selection.get("partial"):
            lines.append(
                f"Coverage: **partial** — {selected}/{total} verified claims "
                f"re-judged ({_pct(coverage)}) in `{mode}` mode."
            )
            lines.append("")
            lines.append(
                "Unselected claims keep their original verdicts, so the support "
                "rate above mixes independent and original judgments."
            )
        else:
            lines.append(
                f"Coverage: {selected}/{total} verified claims re-judged "
                f"({_pct(coverage)}) in `{mode}` mode."
            )
        reasons = selection.get("reasons") or {}
        if reasons:
            lines.append("")
            lines.append(
                "Selection reasons: "
                + ", ".join(f"{key} {value}" for key, value in reasons.items())
            )
        lines.append("")
    lines.append(
        "Only the support judge was replayed. Reports, citations, and token "
        "counts are unchanged; the re-judge's own token usage is reported "
        "separately."
    )
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Re-judge a saved eval run.")
    parser.add_argument("run", help="run directory containing summary.json")
    parser.add_argument("--judge-model", default=None)
    parser.add_argument(
        "--out",
        default=None,
        help="output directory (default: <run>/rejudge)",
    )
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--limit", type=int, default=0, help="first N records")
    parser.add_argument(
        "--id", action="append", default=[], help="only these question ids"
    )
    parser.add_argument(
        "--mode",
        choices=("targeted", "all"),
        default="targeted",
        help=(
            "targeted: low-confidence, conflict, and sampled-report claims; "
            "all: every verified claim (default: targeted)"
        ),
    )
    parser.add_argument(
        "--sample-reports",
        type=int,
        default=3,
        help=(
            "completed reports to sample deterministically in targeted mode "
            "(default: 3; 0 disables)"
        ),
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=7,
        help="deterministic sampling seed (default: 7)",
    )
    parser.add_argument(
        "--max-claims",
        type=int,
        default=0,
        help="global cap on re-judged claims (default: 0 = unlimited)",
    )
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args(argv)


async def run(args: argparse.Namespace) -> int:
    run_dir = Path(args.run)
    original_payload = json.loads(
        (run_dir / "summary.json").read_text(encoding="utf-8")
    )
    original = original_payload.get("summary", {})
    records = load_records(run_dir)

    if args.id:
        wanted = set(args.id)
        records = [record for record in records if record.item_id in wanted]
        missing = wanted - {record.item_id for record in records}
        if missing:
            raise SystemExit(f"unknown question id(s): {', '.join(sorted(missing))}")
    if args.limit:
        records = records[: args.limit]
    try:
        options = SelectionOptions(
            mode=args.mode,
            sample_reports=args.sample_reports,
            seed=args.seed,
            max_claims=args.max_claims,
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    if args.dry_run:
        plans = build_selection_plan(run_dir, records, options)
        for plan in plans:
            record = plan.record
            if plan.store is None:
                print(
                    f"{record.item_id:<32} selected=0/0 "
                    f"skipped=missing-evidence {record.question}"
                )
                continue
            counts = _reason_counts(plan.reasons)
            reasons = (
                " ".join(f"{key}={value}" for key, value in counts.items())
                or "none"
            )
            print(
                f"{record.item_id:<32} selected={len(plan.selected_ids)}/"
                f"{plan.verified_claims:<2} reasons={reasons} {record.question}"
            )
        selected_total = sum(len(plan.selected_ids) for plan in plans)
        verified_total = sum(plan.verified_claims for plan in plans)
        print(
            f"\nselected {selected_total}/{verified_total} verified claims "
            f"in {options.mode} mode"
        )
        return 0

    settings = Settings.from_env()
    if args.judge_model:
        judge_settings = replace(
            settings, model=args.judge_model, judge_model=""
        )
    else:
        judge_settings = settings.judge_settings()

    if judge_settings.model == original.get("model"):
        print(
            "warning: the re-judge model equals the run's generation model; "
            "this is not an independent judge",
            file=sys.stderr,
        )
    missing_cited = missing_cited_ids(run_dir, records)
    if missing_cited:
        print(
            "warning: cited ids were not persisted for "
            + ", ".join(missing_cited[:5])
            + (" ..." if len(missing_cited) > 5 else "")
            + "; cited-claim precision was left unchanged for those records",
            file=sys.stderr,
        )

    client = create_client(judge_settings)
    verifier = ClaimVerifier(client, concurrency=args.concurrency)
    try:
        rejudged, details, errors, usage = await rejudge_records(
            run_dir, records, verifier, options=options
        )
    finally:
        await client.aclose()

    summary = summarize(rejudged)
    summary["provider"] = original.get("provider")
    summary["model"] = original.get("model")
    summary["judge_model"] = judge_settings.model
    summary["rejudged_from"] = str(run_dir)
    summary["rejudge_selection"] = summarize_selection(details, options)
    summary["rejudge_usage"] = {
        "prompt": usage.prompt_tokens,
        "completion": usage.completion_tokens,
        "total": usage.total_tokens,
    }
    summary["rejudge_errors"] = errors

    out_dir = Path(args.out) if args.out else run_dir / "rejudge"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().isoformat(timespec="seconds")
    payload = {
        "summary": summary,
        "records": [record.to_dict() for record in rejudged],
        "dataset": original_payload.get("dataset", []),
    }
    # Keep the generation run's provenance with its rejudge. The judge is new,
    # the code and corpus under test are not.
    if original_payload.get("manifest"):
        payload["manifest"] = original_payload["manifest"]
    (out_dir / "summary.json").write_text(
        json.dumps(redact_value(payload), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    (out_dir / "rejudge.json").write_text(
        json.dumps(
            redact_value(
                {
                    "generated_at": stamp,
                    "source_run": str(run_dir),
                    "judge_model": judge_settings.model,
                    "original_summary": original,
                    "selection": summary["rejudge_selection"],
                    "summary": summary,
                    "details": details,
                    "errors": errors,
                }
            ),
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    markdown = redact_text(render_markdown(summary, original))
    (out_dir / "summary.md").write_text(markdown, encoding="utf-8")

    print("\n" + markdown)
    print(f"\nartifacts: {out_dir}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
