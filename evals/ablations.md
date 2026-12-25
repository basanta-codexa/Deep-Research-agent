# Ablation Design

Ablations measure which pipeline components contribute to quality, cost, and
latency. Each configuration runs the same 30 questions with the same provider,
models, timeout, and question-level judge. The only intended difference is the
component under test.

## Configurations

| Run | Command | Question addressed |
| --- | --- | --- |
| Control | `evals.run --all` | Full pipeline after current fixes |
| Single-agent | `--single-agent` | Effect of planning and parallel sub-agents versus one research thread |
| No verification | `--no-verify` | Cost of claim verification and its effect on writer behavior |
| No cache | `--no-cache` | Contribution of retrieval caching to latency and behavior |

A model-override ablation is reported separately because changing the
generation model also changes the judge relationship when both are configured
together; a same-model judge is not independent.

## Method

All runs use OpenRouter and `openai/gpt-oss-20b` unless stated otherwise. The
control and cached configurations share the warm retrieval cache; `--no-cache`
bypasses it. Each run records `cache_stats` in `summary.json`. A valid no-cache
run must show `enabled: false` and no cache hits; otherwise the switch did not
take effect.

Support verdicts are replayed with `openai/gpt-oss-120b` so comparisons are not
self-judged. The `--no-verify` run skips generation-time verification but is
still re-judged offline, so it produces a quality measurement. What it removes
is the verifier's feedback to the writer, not the measurement itself.

The control is generated with post-fix code, not the frozen baseline. The
baseline preceded writer fixes that affect empty drafts and citation audits;
comparing ablations against it would mix the feature effect with those changes.
The frozen baseline remains the historical reference. The ablation control and
candidates must share the same code, dataset, and settings.

One run per configuration can expose a large effect but cannot estimate small
effects or variance. These are 30-question point estimates with intervals; treat
non-overlapping intervals as suggestive and paired deltas as stronger evidence.
The model is stochastic, so a single rerun is not a variance study.

## Metrics

- **Success rate:** published, machine-checked report with at least one
  citation.
- **Strict support:** supported claims / judged claims; partial does not pass.
- **Lenient support:** (supported + partial) / judged claims.
- **Citation coverage:** cited evidence / evidence the writer was allowed to
  cite.
- **Keyword recall:** expected terms present in the report.
- **Cost and latency per question.**

Intervals are 95% cluster-bootstrap intervals over questions (2,000 resamples,
seed 7). Overlapping intervals are not a significance test. Paired deltas are
computed over the same questions where useful.

## Run plan

```powershell
$env:RA_PROVIDER='openrouter'
$env:RA_MODEL='openai/gpt-oss-20b'
$env:RA_JUDGE_MODEL='openai/gpt-oss-20b'

.\venv\Scripts\python.exe -m evals.run --preflight
.\venv\Scripts\python.exe -m evals.run --all --out evals/runs/full-postfix --concurrency 2 --timeout 600
.\venv\Scripts\python.exe -m evals.run --all --single-agent --out evals/runs/single-agent --concurrency 2 --timeout 600
.\venv\Scripts\python.exe -m evals.run --all --no-verify --out evals/runs/no-verify --concurrency 2 --timeout 600
.\venv\Scripts\python.exe -m evals.run --all --no-cache --out evals/runs/no-cache --concurrency 2 --timeout 600

# Independent support replay for every run, including no-verify.
foreach ($run in 'full-postfix','single-agent','no-verify','no-cache') {
  .\venv\Scripts\python.exe -m evals.rejudge "evals/runs/$run" --judge-model openai/gpt-oss-120b
}
```

Compare each candidate with the control using paired bootstrap statistics:

```powershell
.\venv\Scripts\python.exe -m evals.ablation_stats `
  evals/runs/full-postfix/rejudge/summary.json `
  evals/runs/single-agent/rejudge/summary.json
```

Before comparing, confirm that the control and candidate manifests reference the
same commit and dataset hash. A difference in either means the delta is not
attributable to the feature under test. A `dirty: true` manifest is usable, but
the commit alone no longer identifies the code; record that caveat with the
result.

`evals.ablation_stats` aligns questions by ID, resamples paired differences, and
reports percentage-point deltas for quality metrics and relative deltas for
latency, tokens, and cost. The control is `full-postfix`, not the frozen
baseline.

## Results

Results are populated after the runs complete. Raw summaries are written to the
gitignored `evals/runs/<name>/summary.json`. Published copies and the analysis
table will be added here when available.
