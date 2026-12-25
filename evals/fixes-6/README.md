# Six-Question Repair Run

This directory contains a targeted rerun of the six questions that failed the
frozen 30-question baseline. It verifies the fixes applied after that baseline;
it is not a new baseline. The questions were selected because they failed, so
the 100% success rate is not comparable to the 30-question sample.

| Setting | Value |
| --- | --- |
| Provider | `openrouter` |
| Generation model | `openai/gpt-oss-20b` |
| In-run judge | `openai/gpt-oss-20b` |
| Independent re-judge | `openai/gpt-oss-120b` |
| Questions | `asyncio-run-entrypoint`, `http-conditional-get`, `k8s-probe-types`, `python-iterable-iterator-generator`, `security-password-hashing`, `pytest-fixture-scope` |

## Results

| Metric | Self-judged (20b) | Independent (120b) | 95% CI (120b) |
| --- | ---: | ---: | ---: |
| Success rate | 100.0% (6/6) | 100.0% | 100.0%-100.0% |
| Strict support | 88.5% | **86.8%** | 73.5%-97.6% |
| Lenient support | 98.3% | **96.7%** | 90.0%-100.0% |
| Citation coverage | 100.0% | 100.0% | 100.0%-100.0% |
| Citation precision | 100.0% (invariant) | 97.1% | 92.9%-100.0% |
| Keyword recall | 100.0% | 100.0% | 100.0%-100.0% |
| Misconception hits | 0.0% | 0.0% | 0.0%-0.0% |

Verdicts over 36 claims:

| Judge | Supported | Partial | Unsupported | Contradicted | Unjudged |
| --- | ---: | ---: | ---: | ---: | ---: |
| 20b self | 31 | 4 | 1 | 0 | 0 |
| 120b re-judge | 30 | 4 | 2 | 0 | 0 |

Cost and latency:

| Metric | Value |
| --- | ---: |
| Total tokens | 207,318 |
| Tokens per question | 34,553 |
| Total wall clock | 741.9 s |
| Seconds per question | 123.6 |
| Total cost | $0.0143 |
| Cost per question | $0.0024 |

## Fixes exercised

| Commit | Change |
| --- | --- |
| `762051c` | Writer requests `reasoning_effort=low`; every tool call has a 60-second timeout |
| `8da9d00` | Writer is told which sub-questions have no extracted evidence and must omit them or record the gap |
| `7fab278` | Writer cites list items; evaluation JSON writes retry transient Windows `PermissionError` failures |
| `64fa956` | Writer produces cited prose instead of markdown tables |

## Reproducing the run

```powershell
$env:RA_PROVIDER='openrouter'
.\venv\Scripts\python.exe -m evals.run --resume `
  --id http-conditional-get `
  --id asyncio-run-entrypoint `
  --id k8s-probe-types `
  --id python-iterable-iterator-generator `
  --id security-password-hashing `
  --id pytest-fixture-scope `
  --out evals/runs/fixes-6 --concurrency 2 --timeout 600 --verbose
.\venv\Scripts\python.exe -m evals.rejudge evals/runs/fixes-6 `
  --judge-model openai/gpt-oss-120b --mode all
```

The raw run lives in the gitignored `evals/runs/fixes-6/` during development.
This directory is the published copy, including the separate `rejudge/` output.
