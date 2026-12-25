# Evaluation Harness

The pipeline checks internal consistency during a run: quotes are located in
fetched pages, claims are judged against those quotes, and the writer can cite
only IDs that pass both checks. The evaluation harness measures system-level
behavior across a fixed question set: report success, support quality,
citation coverage, retrieval effectiveness, token usage, latency, and cost. It
also makes regressions comparable across commits.

## Metrics

| Metric | Definition | Interpretation limits |
| --- | --- | --- |
| `success_rate` | Report published, checks passed, at least one citation | Says nothing about answer quality |
| `support_rate` | (supported + partial) / judged claims | One judge's opinion; partial counts as support |
| `strict_support_rate` | supported / judged claims | One judge's opinion; a quote covering most of a compound claim counts as a miss |
| `verified_rate` | Quotes found in fetched page / findings | Measures provenance, not relevance |
| `citation_precision` | Citable citations / all citations, micro-averaged | `1.0` by construction in a normal run; serves as an invariant check |
| `citation_coverage` | Cited evidence / citable evidence | Measures whether the available evidence was used, not whether the right evidence was used |
| `keyword_recall` | Expected terms present / expected terms | Proxy metric; a term can appear without the claim being correct |
| `misconception_rate` | Questions whose report contains a known-wrong phrase | Crude negation handling; phrase lists are incomplete |
| `repair_rate` | Runs where the writer needed a constraint-driven rewrite | Quality signal only; repaired reports can still be good |
| `mean_tokens`, `mean_seconds` | Token spend and latency per question | Detailed attribution requires the trace |
| `mean_cost_usd` | Cost per question from `research_agent/pricing.py` | Reflects deployment pricing; a free tier is `$0` |
| `cache_stats` | Cache hits, misses, writes, rows, and live rows per run | Measures cache warmth, not answer quality |
| `failures` | Count per failure bucket (`empty_draft`, `timeout`, ...) | Classifies causes by priority; raw messages remain on records |

Every rate carries a **95% cluster-bootstrap interval over questions** (2,000
resamples, seed 7). Questions are the sampling unit because claims within one
report are correlated; resampling claims would overstate independence. With 30
questions the intervals are wide, and overlapping intervals do not establish
that two runs are equivalent.

When verification is disabled, support is reported as `n/a`, not `0%`. No judge
was called, so no support measurement exists until `evals.rejudge` runs.

Two metrics require specific interpretation:

1. **`citation_precision` is an invariant.** The writer cannot emit a citation
   outside citable evidence. The value is included to detect regressions in that
   guarantee, not as a headline quality score.
2. **`keyword_recall` is a shallow proxy.** The dataset stores terms a competent
   answer would use, not the answer itself. Claim-level support judging is the
   deeper signal.

## Dataset

`dataset.jsonl` contains 30 questions across eight categories: `asyncio`,
`http`, `databases`, `python`, `testing`, `security`, `containers`, and
`performance`. Each row has the following shape:

```json
{"id": "asyncio-gather-failure",
 "question": "When one coroutine passed to asyncio.gather() raises ...",
 "category": "asyncio",
 "must_include": ["return_exceptions"],
 "must_not_include": ["all tasks are cancelled"],
 "notes": "The canonical misconception: gather propagates ..."}
```

`must_not_include` uses a small negation guard that inspects only the clause
immediately before the phrase, so `"does not cancel"` does not match `"cancel"`.
`tests/test_eval.py` pins this heuristic.

## Failure taxonomy

Each failed record is assigned one failure bucket so a run can be summarized
without reading individual error strings:

| Bucket | Meaning |
| --- | --- |
| `provider_unavailable` | 401/402/403/429, no credits, or exhausted free tier |
| `timeout` | Question or stage exceeded its bound |
| `empty_draft` | Writer returned no markdown |
| `no_citations` | Draft produced but cited nothing |
| `uncited_prose` | Writer left a paragraph uncited |
| `quality_gate` | Publication gate rejected an under-evidenced report |
| `writer_contract` | Draft broke a format rule (title, sections, tables) |
| `stage_error` | A named pipeline stage failed |
| `pipeline_error` | Pipeline failed before a stage recorded details |
| `unknown` | Artifact contains no usable signal |

Buckets are ordered by cause rather than symptom. An empty draft also emits
`no_citations`, but it is counted once as `empty_draft`. Raw messages remain in
`error`, `stage_errors`, and `writer_errors`. Counts appear as `failures` in
`summary.json` and as one summary line in `summary.md`. On the frozen baseline
the taxonomy reproduces its six known failures: 4 `empty_draft`, 1 `timeout`,
and 1 `uncited_prose`.

## Running evaluations

```bash
python -m evals.run --dry-run                     # inspect the set, no API calls
python -m evals.run --preflight                   # one tiny call per model, then exit
python -m evals.run --sample 10 --seed 7          # reproducible random sample
python -m evals.run --all                         # full set (long, costs tokens)
python -m evals.run --category asyncio            # one category
python -m evals.run --id perf-benchmark-clock     # re-run one question
python -m evals.run --resume --out evals/runs/sample10
python -m evals.run --resume --keep-failures --out evals/runs/sample10
python -m evals.recompute evals/runs/sample10
python -m evals.rejudge evals/runs/sample10 --judge-model openai/gpt-oss-120b --dry-run
python -m evals.rejudge evals/runs/sample10 --judge-model openai/gpt-oss-120b
python -m evals.rejudge evals/runs/sample10 --judge-model openai/gpt-oss-120b --mode all
python -m evals.compare base/summary.json cand/summary.json
```

A resumed run reuses every `record.json` whose question still matches. Failed
rows are retried by default because free-tier failures are often transient;
`--keep-failures` preserves them instead. `--resume` requires an explicit `--out`
so a typo cannot create an unintended run.

`--preflight` makes one small completion against the generation model and one
against the judge model (unless they are the same), then exits non-zero with the
provider's message if the key, credits, model, or rate limit is invalid. If a
run encounters an account-level 401/402/403/429 mid-batch, it writes completed
records and aborts instead of recording identical failures for the remaining
questions. The summary includes `aborted`, `aborted_reason`, and `planned`.

`evals.compare` exits 1 on regression: any unsupported citation, citation
precision below 1.0, or a drop in success or support rate. `evals.recompute`
re-derives summaries from saved per-question records when metric code changes.
Fields that an older run never measured remain `n/a` rather than becoming zero.

## Independent re-judging

`evals.rejudge` evaluates saved evidence with a different model and writes new
output under `<run>/rejudge/`. It does not overwrite the original run,
regenerate reports, or merge re-judge usage into generation cost. It replays
support verdicts only, not the conflict scan. If the re-judge model matches the
generation model, the command warns that the result is still self-judged.

The default mode is targeted to conserve quota:

- `conflict` claims named in `conflicts.json` are selected first. Older runs
  without conflict IDs fall back to every verified claim in records with a
  non-zero persisted `contradictions` count (`conflict_record`).
- `low_confidence` claims are selected next.
- A deterministic sample of `--sample-reports` completed reports (default 3,
  `--seed 7`) selects all claims in those reports so full-report precision is
  still measured.
- `--max-claims N` caps total selections while keeping higher-priority claims;
  `0` means unlimited.
- `--mode all` runs exhaustive replay. `--dry-run` prints per-report selection
  counts and reasons without loading a model client.

Unselected claims retain their generation-time verdicts. Selection metadata in
`summary.json`, `rejudge.json`, and the markdown records `claims_selected`,
`claims_total`, coverage, reason counts, and `partial: true` when fewer than all
verified claims were re-judged. Partial coverage means the aggregate support
rate mixes independent and original verdicts, and the markdown states this
explicitly.

## Provenance

Every run writes `manifest.json` and embeds the same object under `manifest` in
`summary.json`. It records the git commit and dirty state, dataset SHA-256 and
selected subset hash, behavior-affecting settings, CLI options, and
Python/package versions. The API key is recorded only as `set` or `missing`.

If the manifest reports `dirty: true`, the commit alone does not identify the
tested code and the run should be treated as provisional. `evals.rejudge`
carries the generation manifest forward because it changes the judge, not the
code or corpus.

## Published baseline

The published baseline is in [`baseline-30/`](baseline-30/). It contains the
30-question run on `openai/gpt-oss-20b` through OpenRouter, with the in-run
judge set to the same model and an independent replay by
`openai/gpt-oss-120b`.

| Metric | Self-judged 20b | Independent 120b | 95% CI (120b) |
| --- | ---: | ---: | ---: |
| Success | 80.0% (24/30) | 80.0% | 66.7%-93.3% |
| Strict support | 81.1% | **73.1%** | 62.7%-82.2% |
| Lenient support | 95.6% | **94.0%** | 86.1%-99.0% |
| Citation coverage | 81.3% | 81.3% | 67.7%-93.0% |
| Judge-based citation precision | 100.0% (invariant) | 97.5% | 93.6%-100.0% |
| Keyword recall | 76.7% | 76.7% | 60.0%-90.0% |
| Cost per question | $0.0023 | -- | -- |

The independent judge moved 13 claims from supported to partial, upgraded 4
partial claims to supported, and dropped 4 partial claims to unsupported. The
strict support rate is the primary figure to report. Six questions failed: four
empty writer drafts caused by hidden reasoning consuming the output budget, one
600-second research timeout caused by an unbounded tool call, and one report
with unsupported prose. The writer now requests low reasoning effort, each tool
call has a 60-second timeout, and the six failures were rerun separately:
6/6 published with independent strict support of 86.8% (73.5%-97.6% CI) over 36
claims. Repair artifacts are in [`fixes-6/`](fixes-6/). The baseline remains
frozen so later runs can be compared against it.

## Ablations

Ablations compare the full pipeline with one component removed at a time. Each
run records its active flags in the summary. The design, run plan, and
paired-delta command are in [`ablations.md`](ablations.md):

```bash
python -m evals.run --all --out evals/runs/base
python -m evals.run --all --single-agent --out evals/runs/no-planner
python -m evals.run --all --no-verify --out evals/runs/no-verify
python -m evals.run --all --no-cache --out evals/runs/no-cache
python -m evals.run --all --model openai/gpt-oss-20b --judge-model openai/gpt-oss-120b
```

| Flag | Effect | Interpretation note |
| --- | --- | --- |
| `--single-agent` | Skips the planner; one research thread receives the original question | Compare support as well as tokens; the writer still runs |
| `--no-verify` | Skips the support judge; the quote-in-page gate remains | Support is `n/a`; run `evals.rejudge` separately |
| `--no-cache` | Retrieval neither reads nor writes the SQLite cache | Pages may differ between runs; that is part of the treatment and a confound |
| `--model` | Overrides the generation model | Keep judge and other settings fixed |
| `--judge-model` | Overrides the support judge | Changes the metric, not the system |

`--single-agent` ablates decomposition, not tools: the single sub-agent still
has `read_source`, but it no longer runs three to five separate research
threads. Report that limitation with results.

Do not run `evals.compare` on runs whose model, judge, cache setting, or question
set differs and describe the delta as a component effect. Run metadata exists to
catch that mismatch.

## Artifacts

```text
evals/runs/<run>/
  summary.json          # summary + RunRecords + dataset + embedded manifest
  summary.md            # human-readable summary tables
  manifest.json         # commit, dataset hash, settings, runtime versions
  <question-id>/
    record.json         # status, support counts, cited IDs, tokens
    report.md
    evidence.json       # claims, quotes, spans, verdicts, trust tiers
    conflicts.json      # optional: flagged claim ID pairs and explanations
    plan.json
    trace.json          # span tree: stages, sub-agents, LLM calls, tools
    trace.html          # self-contained waterfall
  rejudge/              # optional: independent re-judge output
    summary.json        # includes rejudge_selection coverage and mode
    summary.md          # discloses partial coverage and mixed verdicts
    rejudge.json        # per-question verdicts, reasons, selection metadata
```

`record.json` is written as soon as a question finishes, before `summary.json`.
This enables `--resume` and lets offline re-judging score persisted `cited_ids`
without rerunning the pipeline. `trace.json` holds the trace data; `trace.html`
renders the waterfall, per-stage token tables, and slowest calls. Cost comes from
the price table; models absent from the table are reported as unpriced (`n/a`),
never as `$0`.

`--timeout` (default 300 seconds) turns a hung provider call into a failed row
rather than a stalled harness.

## Example: citation defect found by evaluation

An early 10-question run published nine reports with valid citations and one
with none. The report used full-width brackets (`【ev_...】`) instead of
`[ev_...]`. The extractor accepted ASCII brackets only, so it saw no IDs, and the
writer emitted an empty reference list. `check_draft` still passed because its
uncited-paragraph rule matched the bare `ev_` prefix rather than a bracketed
reference.

The fixes were regression-tested: look-alike brackets are normalized at the
boundary, a draft with no IDs is a hard `no_citations` error, and `--id` allows
a single failed question to be rerun without paying for the full set.

## Limitations

- **Self-judging.** Normal runs report verdicts from the configured judge
  model. Use `evals.rejudge` with a different model for an independent
  measurement; the result is only as independent as the second model. Targeted
  mode leaves unselected claims at their original verdicts; use `--mode all` for
  a fully independent number.
- **Small sample.** Thirty questions can detect large regressions, not small
  ones. Bootstrap intervals make this visible; overlapping intervals do not
  prove equivalence.
- **Provider variance.** Free-tier latency can vary substantially within an
  hour. Compare success and support rates rather than wall-clock time.
- **Narrow domain.** All questions are English software engineering questions.
  Results do not establish generalization to other domains or languages.
