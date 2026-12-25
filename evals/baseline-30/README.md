# 30-Question Baseline

This directory contains the frozen baseline referenced by the README and later
ablation work. It was produced by the full pipeline on **2026-11-07** with:

| Setting | Value |
| --- | --- |
| Provider | `openrouter` |
| Generation model | `openai/gpt-oss-20b` |
| In-run judge | `openai/gpt-oss-20b` (self-judged) |
| Independent re-judge | `openai/gpt-oss-120b` |
| Configuration | Planner + parallel sub-agents, verification on, cache on |
| Questions | 30, all categories |

## Results

The primary result is the independent re-judge, not the self-judged score:

| Metric | Self-judged (20b) | Independent (120b) | 95% CI (120b) |
| --- | ---: | ---: | ---: |
| Success rate | 80.0% (24/30) | 80.0% | 66.7%-93.3% |
| Strict support (supported only) | 81.1% | **73.1%** | 62.7%-82.2% |
| Lenient support (supported + partial) | 95.6% | **94.0%** | 86.1%-99.0% |
| Keyword recall | 76.7% | 76.7% | 60.0%-90.0% |
| Citation coverage | 81.3% | 81.3% | 67.7%-93.0% |
| Citation precision | 100.0% (invariant) | 97.5% | 93.6%-100.0% |
| Misconception hits | 0.0% | 0.0% | 0.0%-0.0% |

Verdicts:

| Judge | Supported | Partial | Unsupported | Contradicted | Unjudged |
| --- | ---: | ---: | ---: | ---: | ---: |
| 20b self | 122 | 26 | 2 | 0 | 0 |
| 120b re-judge | 113 | 31 | 6 | 0 | 0 |

The re-judge is stricter: supported fell from 122 to 113, partial rose from 26
to 31, and unsupported rose from 2 to 6. The strict headline is therefore
**73.1%**, not the 81.1% self-judged rate.

Citation coverage is a generation-time property. Its denominator is the evidence
the writer was allowed to cite. Re-judging support must not shrink that
denominator; otherwise coverage could exceed 100% when a cited claim is
downgraded. The re-judge implementation preserves the original denominator.

Cost and latency:

| Metric | Value |
| --- | ---: |
| Total tokens | 980,354 |
| Tokens per question | 32,678 |
| Total wall clock | 4,258 s (71 min) |
| Seconds per question | 141.9 |
| Total cost | **$0.069** |
| Cost per question | $0.0023 |

Citation precision is 100% by construction in a normal run because the writer
can cite only IDs that passed quote-in-page verification. The 97.5% figure above
is the micro-averaged re-judged precision over the 118 cited records (3 of
them re-judged unsupported). The two numbers measure different properties and
are reported separately.

## The six failures

24 of 30 reports published. The six failures are included in the artifacts:

| Question | Failure | Fix |
| --- | --- | --- |
| `asyncio-run-entrypoint` | Writer returned an empty draft after two truncated reasoning completions | Commit `762051c`: writer requests `reasoning_effort=low` so hidden reasoning does not consume the output budget |
| `k8s-probe-types` | Same empty-draft failure | Same low-reasoning fix; rerun then hit an uncited comparison table, addressed by `64fa956`, which bans markdown tables and requires cited prose |
| `security-password-hashing` | Same empty-draft failure | Same low-reasoning fix |
| `python-iterable-iterator-generator` | Same empty-draft failure | Same low-reasoning fix; the baseline evidence set contained only iterator and generator records, with no definition of *iterable*. Commit `8da9d00` names sub-questions with no extracted evidence and tells the writer to omit them and record the gap under Limitations. The rerun's uncited table was fixed by `64fa956` |
| `pytest-fixture-scope` | Two uncited paragraphs in synthesis prose | The same `reasoning_effort=low` rerun passed the checks |
| `http-conditional-get` | Pipeline timeout at 600 seconds while a sub-agent was inside a tool call | Commit `762051c`: every tool call is bounded by `tool_timeout` (60 seconds) |

`evals.rejudge` skips records with no evidence instead of aborting the entire
run. The timed-out question has no `evidence.json`, so its record is left
unchanged and the skip is listed in `rejudge/summary.json`.

## Post-fix rerun

The six failures were rerun on the fixed pipeline. All **6/6** now publish:

| Metric | Self-judged (20b) | Independent (120b) | 95% CI (120b) |
| --- | ---: | ---: | ---: |
| Success rate | 100.0% | 100.0% | 100.0%-100.0% |
| Strict support | 88.5% | **86.8%** | 73.5%-97.6% |
| Lenient support | 98.3% | **96.7%** | 90.0%-100.0% |
| Citation coverage | 100.0% | 100.0% | 100.0%-100.0% |
| Citation precision | 100.0% (invariant) | 97.1% | 92.9%-100.0% |
| Keyword recall | 100.0% | 100.0% | 100.0%-100.0% |

The independent judge saw 30 supported, 4 partial, 2 unsupported, and 0
contradicted verdicts out of 36 claims. The repair set used 207,318 tokens,
741.9 seconds, and $0.0143 total ($0.0024 per question).

This is a repair check, not a new baseline. The six questions were selected
because they failed, so their success rate is not comparable to the 30-question
sample. The frozen baseline above remains the historical reference; ablations
use a post-fix control generated with the same code as the ablation runs.

A Windows-specific artifact issue also surfaced during the rerun: writing a
record could hit a transient `PermissionError` while OneDrive held the target
file open. Commit `7fab278` retries the atomic replace so a completed run does
not lose its summary to an indexer race.

## Reproducing the run

```powershell
$env:RA_PROVIDER='openrouter'
$env:RA_MODEL='openai/gpt-oss-20b'
$env:RA_JUDGE_MODEL='openai/gpt-oss-20b'
.\venv\Scripts\python.exe -m evals.run --all --out evals/runs/baseline-30 --concurrency 2 --timeout 600 --verbose
.\venv\Scripts\python.exe -m evals.rejudge evals/runs/baseline-30 --judge-model openai/gpt-oss-120b --mode all
```

The raw run is kept in the gitignored `evals/runs/baseline-30/` during
development. This directory is the published copy and includes every
`record.json`, `report.md`, `evidence.json`, `plan.json`, `trace.json`,
`trace.html`, and the separate `rejudge/` output.

## Interpretation

The primary result is:

> 73.1% of claims were strictly supported by their quote under an independent
> 120b judge, with a 95% interval of 62.7%-82.2%, on a 30-question sample.

The interval is wide, six questions failed, and one failure exposed a research
gap: the baseline evidence for *iterable* contained only iterator and generator
records. Those are the facts a regression comparison needs. Citation precision
alone is not a sufficient quality claim.
