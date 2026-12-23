# Evals

The pipeline already checks itself: quotes are located in the fetched page, claims
are judged against those quotes, and the writer can only cite ids that passed
both gates. So why measure anything else?

Because those checks answer *"is this report internally consistent"*, not *"did
the system answer this question well, at what cost, and did my last change make
it worse"*. A single successful run is an anecdote. Thirty runs are a
distribution, and a distribution is what a regression test can compare against.

## What is measured, and what each metric can and cannot tell you

| Metric | Definition | What it cannot tell you |
| --- | --- | --- |
| `success_rate` | report published, checks passed, ≥1 citation | whether the answer is any good |
| `support_rate` | (supported + partial) ÷ judged claims | one judge's opinion; partial counts as support |
| `strict_support_rate` | supported ÷ judged claims | one judge's opinion; a quote that supports most of a compound claim is counted as a miss |
| `verified_rate` | quotes found in the fetched page ÷ findings | relevance: a real quote can still be off-topic |
| `citation_precision` | citable citations ÷ all citations, micro-averaged | **nothing** — it is 1.0 by construction; it is an invariant |
| `citation_coverage` | cited evidence ÷ citable evidence | whether the *right* evidence was used |
| `keyword_recall` | expected terms present ÷ expected terms | correctness: term present ≠ claim true |
| `misconception_rate` | questions whose report contains a known-wrong phrase | crude negation handling; phrase lists are incomplete |
| `repair_rate` | runs where the writer needed a constraint-driven rewrite | quality: a repair can still be a good report |
| `mean_tokens`, `mean_seconds` | token spend and latency per question | where the tokens went (see the trace) |
| `mean_cost_usd` | dollars per question from `research_agent/pricing.py` | what you *paid* — a free tier is genuinely `$0` |
| `cache_stats` | hits, misses, writes, rows and live rows per run | cache warmth, not answer quality; a big `--no-cache` delta can still be network variance |
| `failures` | count per failure bucket (`empty_draft`, `timeout`, …) | why it failed, not how bad the answer was; overlapping signals are resolved by priority |

Every rate also carries a **95% cluster-bootstrap interval over questions**
(2,000 resamples, seed 7). Questions are the sampling unit because claims
inside one report are correlated; resampling claims would pretend there is
more independent evidence than there is. With 30 questions the intervals are
wide. Two runs whose intervals overlap have not been shown to differ.

If verification is disabled, support is `n/a`, not `0%`: no judge was asked,
so there is no support measurement until `evals.rejudge` runs.

Two consequences of that table:

1. **`citation_precision` is a tripwire, not a score.** Reporting "100% citation
   precision" as an achievement would be dishonest — the writer *cannot* emit a
   bad citation. It is in the summary to catch the day that stops being true.
2. **`keyword_recall` is a proxy.** The dataset stores the terms a competent
   answer would use, not the answer. It is cheap, deterministic and honest about
   being shallow. The per-claim support judge is the deeper signal.

## Dataset

`dataset.jsonl`, 30 questions across 8 categories (asyncio, http, databases,
python, testing, security, containers, performance). Each row:

```json
{"id": "asyncio-gather-failure",
 "question": "When one coroutine passed to asyncio.gather() raises ...",
 "category": "asyncio",
 "must_include": ["return_exceptions"],
 "must_not_include": ["all tasks are cancelled"],
 "notes": "The canonical misconception: gather propagates ..."}
```

`must_not_include` is matched with a small negation guard: only the clause
immediately before the phrase is inspected, so *"does not cancel"* does not count
as *"cancel"*. It is a heuristic, and `tests/test_eval.py` pins its behaviour.

## Failure taxonomy

A failed record is also put in one bucket, so a run explains itself without
re-reading six error strings:

| bucket | meaning |
| --- | --- |
| `provider_unavailable` | 401/402/403/429, no credits, or an exhausted free tier |
| `timeout` | the question or a stage exceeded its bound |
| `empty_draft` | the writer returned no markdown |
| `no_citations` | a draft was produced but cited nothing |
| `uncited_prose` | the writer left a paragraph uncited |
| `quality_gate` | the publication gate rejected an under-evidenced report |
| `writer_contract` | the draft broke a format rule (title, sections, tables) |
| `stage_error` | a named pipeline stage failed |
| `pipeline_error` | the pipeline failed before a stage recorded details |
| `unknown` | the artifact contains no usable signal |

Buckets are ordered by cause, not symptom: an empty draft also emits
`no_citations`, but it is counted once as `empty_draft`. The raw messages stay in
`error`, `stage_errors` and `writer_errors`. Counts appear as `failures` in
`summary.json` and as one line in `summary.md`. On the frozen baseline this
recovers exactly its six known failures: 4 `empty_draft`, 1 `timeout`, 1
`uncited_prose`.

## Running

```bash
python -m evals.run --dry-run                     # inspect the set, no API calls
python -m evals.run --preflight                   # one tiny call per model, then exit
python -m evals.run --sample 10 --seed 7          # reproducible random sample
python -m evals.run --all                         # full set (long, costs tokens)
python -m evals.run --category asyncio            # one category
python -m evals.run --id perf-benchmark-clock     # re-run one known failure
python -m evals.run --resume --out evals/runs/sample10   # keep finished rows
python -m evals.run --resume --keep-failures --out evals/runs/sample10
python -m evals.recompute evals/runs/sample10     # re-derive an old run's summary
python -m evals.rejudge evals/runs/sample10 --judge-model openai/gpt-oss-120b --dry-run
python -m evals.rejudge evals/runs/sample10 --judge-model openai/gpt-oss-120b
python -m evals.rejudge evals/runs/sample10 --judge-model openai/gpt-oss-120b --mode all
python -m evals.compare base/summary.json cand/summary.json
```

A resumed run reuses every `record.json` whose question still matches. Failed
rows are re-run by default because free-tier failures are usually transient;
`--keep-failures` keeps them instead. `--resume` requires an explicit `--out`
so a typo cannot silently create a new run. `--preflight` is the cheap guard
before a full run: it makes one tiny completion against the generation model and
one against the judge model (unless they are the same), and exits non-zero with
the provider's message if the key, credit, model, or rate limit is wrong. If a
run still hits an account-level 401/402/403/429 mid-batch, it writes the records
it has and aborts instead of turning the remaining questions into identical
failures; the summary records `aborted`, `aborted_reason` and `planned`.

`evals.compare` exits 1 on regression: any unsupported citation, citation
precision below 1.0, or a drop in success/support rate. That is the hook for
CI and for the ablations in step 12. `evals.recompute` exists because metrics
change: old artifacts keep their per-question records, so the summary is a pure
function of data you already have — and fields the old run never measured stay
`n/a` instead of becoming a misleading 0.

`evals.rejudge` is the honesty check the default run cannot provide. It loads
saved evidence, sends selected verified claim/quote pairs to a different model,
and writes a new summary under `<run>/rejudge/`. It never overwrites the
original run, never regenerates a report, and keeps the re-judge's own token
usage separate from generation cost. It replays support only, not the conflict
scan. If the re-judge model is the same as the generation model it warns: that
is still a self-judgement.

The default is quota-conscious targeted mode, not exhaustive replay:

- `conflict` claims named in `conflicts.json` are selected first. Older runs
  without conflict ids fall back to every verified claim in any record whose
  persisted `contradictions` count is above zero (`conflict_record`).
- `low_confidence` claims are selected next.
- A deterministic sample of `--sample-reports` completed reports (default 3,
  `--seed 7`) selects all claims in those reports so full-report precision is
  still measured.
- `--max-claims N` caps the total, keeping higher-priority claims; `0` means
  unlimited.
- `--mode all` restores exhaustive replay. `--dry-run` prints per-report
  selection counts and reasons without loading a model client.

Unselected claims keep their persisted generation-time verdicts. Selection
metadata in `summary.json`, `rejudge.json`, and the markdown records
`claims_selected`, `claims_total`, coverage, reason counts, and `partial: true`
whenever less than all verified claims were re-judged. Partial coverage means
the aggregate support rate mixes independent and original verdicts, and the
markdown says so explicitly.

## Provenance

Every run writes `manifest.json`, and embeds the same object under `manifest` in
`summary.json`: the git commit and whether the tree was dirty, the dataset file
SHA-256 plus a separate hash of the selected subset, the settings that change
behaviour, the CLI options, and Python/package versions. The API key is recorded
only as `set` or `missing`; its value never enters an artifact.

That is what makes a number checkable a month later. If the manifest says
`dirty: true`, the commit alone does not identify the code, and the run is
provisional. `evals.rejudge` carries the generation manifest forward, because a
rejudge changes the judge, not the code or corpus under test.

## Baseline

The published baseline is in [`baseline-30/`](baseline-30/). It is the
30-question run on `openai/gpt-oss-20b` via OpenRouter, with the in-run judge set
to the same 20b model and an independent replay by `openai/gpt-oss-120b`.

| metric | self-judged 20b | independent 120b | 95% CI (120b) |
| --- | ---: | ---: | ---: |
| success | 80.0% (24/30) | 80.0% | 66.7%-93.3% |
| strict support | 81.1% | **73.1%** | 62.7%-82.2% |
| lenient support | 95.6% | **94.0%** | 86.1%-99.0% |
| citation coverage | 81.3% | 81.3% | 67.7%-93.0% |
| judge-based citation precision | 100.0% (invariant) | 97.5% | 93.6%-100.0% |
| keyword recall | 76.7% | 76.7% | 60.0%-90.0% |
| cost / question | $0.0023 | — | — |

The independent judge moved 13 claims from *supported* to *partial*, upgraded 4
*partial* claims to *supported*, and dropped 4 more *partial* claims to
*unsupported*; the strict number is the one to quote. Six questions failed: four
empty writer drafts (hidden reasoning consumed the output budget), one 600 s
research timeout (a tool call with no bound), and one report with unsupported
prose. The writer now asks for low reasoning effort, every tool call has a
60 s timeout, and the six failures were re-run separately: **6/6 published**,
with independent strict support **86.8%** (73.5%-97.6% CI) over 36 claims. The
repair artifacts are in [`fixes-6/`](fixes-6/). The baseline stays frozen so
later runs can be compared against it.

## Ablations

Step 12 compares the full pipeline with one component removed at a time. The
switches are deliberately explicit, and the run summary records them. The
design, run plan and paired-delta command are in
[`ablations.md`](ablations.md):

```bash
python -m evals.run --all --out evals/runs/base
python -m evals.run --all --single-agent --out evals/runs/no-planner
python -m evals.run --all --no-verify --out evals/runs/no-verify
python -m evals.run --all --no-cache --out evals/runs/no-cache
python -m evals.run --all --model openai/gpt-oss-20b --judge-model openai/gpt-oss-120b
```

| Flag | What changes | What to read carefully |
| --- | --- | --- |
| `--single-agent` | skips the planner; one research thread gets the original question | compare support, not just tokens; the writer still runs |
| `--no-verify` | skips the support judge; the quote-in-page gate still runs | support is `n/a`; run `evals.rejudge` separately |
| `--no-cache` | retrieval never reads or writes the SQLite cache | pages differ between runs; that is the point and the confound |
| `--model` | overrides the generation model | keep the judge and other settings fixed |
| `--judge-model` | overrides the support judge | changing the judge changes the metric, not the system |

`--single-agent` is an ablation of *decomposition*, not a tool-for-tool
single-agent baseline: one sub-agent still has `read_source`, but it no longer
gets 3–5 separate research threads. State that limitation when you report it.

Do not run `evals.compare` on two runs whose model, judge, cache setting or
question set differ and call the delta an effect of the component. The run
metadata exists to catch that mistake.

## Artifacts

```
evals/runs/<run>/
  summary.json          # summary + every RunRecord + dataset + embedded manifest
  summary.md            # the table a human reads
  manifest.json         # commit, dataset hash, settings, runtime versions
  <question-id>/
    record.json         # RunRecord: status, support counts, cited ids, tokens
    report.md
    evidence.json       # every claim, quote, span, verdict, trust tier
    conflicts.json      # optional: flagged claim-id pairs and explanations
    plan.json
    trace.json          # span tree: stages, sub-agents, LLM calls, tools
    trace.html          # self-contained waterfall; open it in a browser
  rejudge/              # optional: independent re-judge output
    summary.json        # includes rejudge_selection coverage and mode
    summary.md          # discloses partial coverage and mixed verdicts
    rejudge.json        # per-question verdicts, reasons, and selection metadata
```

`record.json` is written as soon as a question finishes, before `summary.json`.
That is what makes `--resume` possible, and it is what an offline re-judge will
use: `cited_ids` is persisted, so the cited claims can be scored again without
re-running the pipeline.

`trace.json` is the data and `trace.html` is a rendering of it. The HTML is the
fast way to answer "why did this question take 90 seconds": the waterfall shows
which sub-agent was still running while the others finished, and the token table
shows which stage actually spent the budget. Cost comes from the price table;
a model that is not in it is reported as *unpriced* (`n/a`), never as `$0`.

Each question is written as soon as it finishes, so an interrupted run keeps its
work. `--timeout` (default 300s) turns a hung provider call into a failed row
instead of a hung harness.

## Case study: the bug the first run found

The first 10-question run published 9 reports with valid citations and one with
**zero**. That report used full-width brackets (`【ev_…】`) instead of `[ev_…]`.
The extractor was ASCII-only, so it saw no ids; the writer renumbered nothing and
emitted an empty reference list. `check_draft` still passed, because its
"paragraph is cited" rule matched the bare `ev_` prefix rather than a bracketed
reference.

Three fixes, all regression-tested: look-alike brackets are normalised at the
boundary, an id-less draft is a hard `no_citations` error, and the eval gained
`--id` so a single failure can be re-run without paying for the whole suite.
This is the concrete argument for an eval harness: every unit test passed on the
day that report shipped.

## Known limits

- **Self-judging.** The pipeline's support verdicts come from the cheap judge
  model, and a normal run reports those same verdicts. Use `evals.rejudge` with
  a different model before treating the support rate as independent; the
  re-judge is only as independent as the second model. Targeted mode is cheaper
  but partial: unselected claims keep the original verdicts, so use `--mode all`
  when you need a fully independent number.
- **Small n.** 30 questions is enough to see a 10-point regression, not enough
  for a 2-point one. The bootstrap intervals make this visible; do not treat
  overlapping intervals as proof that two runs are equivalent.
- **Provider variance.** Groq's free tier changes latency by 10× within an hour.
  Compare success/support across runs, not wall-clock.
- **One language, one domain.** All questions are software engineering in
  English. Nothing here proves the pipeline generalises.
