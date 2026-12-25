# Deep Research Agent

[![CI](https://github.com/basanta-codexa/Deep-Research-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/basanta-codexa/Deep-Research-agent/actions/workflows/ci.yml)

A provider-agnostic research agent that turns a technical question into a cited
report. It plans sub-questions, researches them in parallel, verifies quotes
against the pages it actually read, and writes prose where every factual
paragraph cites stored evidence. Built without an agent framework.

## How it works

1. **Plan.** A planner splits the question into three to five sub-questions,
   each with its own search query.
2. **Research.** Sub-agents run in parallel. Each has a bounded tool loop, reads
   pages through a search and fetch layer, and extracts findings with a source
   URL, a quote, and character offsets into the cached page.
3. **Verify.** Each quote is checked against the cached page text. A judge then
   labels each claim as supported, partial, unsupported, or contradicted, using
   the source domain and deterministic authority tier as context. A separate
   pass flags claims from different sources that cannot both be true.
4. **Write.** The writer sees evidence IDs, claims, quotes, source titles and
   tiers, coverage notes, and flagged conflicts, but never URLs or raw page
   text. It must cite an allowed ID after every factual paragraph, and
   generalized, comparative, controversial, or causal claims need two
   independent source domains or an explicit single-source/attribution hedge.
5. **Check.** A draft with an unknown citation, an uncited paragraph, or a raw
   URL gets one repair attempt. Unknown citations, raw URLs, and empty drafts
   still fail closed. If a paragraph remains uncited after repair, it is removed
   instead of discarding the whole report. A publication quality gate then
   blocks reports with too few sources, claims, or covered sub-questions; soft
   findings, including an important claim backed by one source after repair or a
   removed paragraph, publish but are labelled as limited evidence.

The writer cannot invent a citation. Every ID it emits resolves to a record
whose quote was found in the fetched page, and in a full pipeline run only
records that passed both the provenance check and the support judge are citable.
Citation IDs are rendered as links to the exact character range in the stored
source.

Retrieval uses DuckDuckGo search, `httpx` fetches, `trafilatura` extraction, a
SQLite cache, an SSRF guard that rejects non-public addresses, and deterministic
source-authority tiers (`primary`, `community`, `unknown`, `aggregator`) that
rank search results and writer evidence.

## Status

| Area | State |
| --- | --- |
| Pipeline | Plan, parallel research, evidence verification, writing, and checks are implemented. |
| Web interface | FastAPI and server-sent events; plain HTML, CSS, and JavaScript. |
| Evaluation | A 30-question baseline and a six-question repair run are published with independent re-judging; targeted/sampled re-judging conserves quota. |
| Ablations | Runner flags and paired analysis are implemented; the runs are pending provider credit, so no ablation results are claimed. |
| CI | Ruff and pytest on Python 3.11 and 3.12. |

## Quickstart

Requires Python 3.11 or newer. Local Ollama needs no key; hosted providers do.

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e .
Copy-Item .env.example .env
```

On macOS or Linux, activate with `source .venv/bin/activate` and copy the
environment file with `cp .env.example .env`.

Set `RA_PROVIDER` in `.env` to `ollama`, `groq`, `openai`, `openrouter`, or
`gemini`. The code default is `ollama`; `.env.example` starts on `groq`, so
change it to the provider you use. For the local provider, start Ollama and make
sure the configured model is pulled. For a hosted provider, set the matching key
(`GROQ_API_KEY`, `OPENAI_API_KEY`, `OPENROUTER_API_KEY`, or `GEMINI_API_KEY`) or
`RA_API_KEY`.

Start the web interface:

```bash
python -m web.server
# http://127.0.0.1:8000
```

Or run the tracing example, which executes one question and writes a report,
trace, and cost breakdown:

```bash
python -m examples.step11_trace
```

## Configuration

Settings come from environment variables with the `RA_` prefix, or from a local
`.env`. Real environment variables take precedence.

| Variable | Default | Purpose |
| --- | --- | --- |
| `RA_PROVIDER` | `ollama` | `ollama`, `groq`, `openai`, `openrouter`, or `gemini` |
| `RA_MODEL` | per provider | Generation model |
| `RA_JUDGE_MODEL` | per provider | Cheaper model for support judging; empty means use `RA_MODEL` |
| `RA_BASE_URL` | per provider | Provider endpoint |
| `RA_API_KEY` | none | Key for hosted providers |
| `GROQ_API_KEY` | none | Used automatically when `RA_PROVIDER=groq` |
| `OPENAI_API_KEY` | none | Used automatically when `RA_PROVIDER=openai` |
| `OPENROUTER_API_KEY` | none | Used automatically when `RA_PROVIDER=openrouter` |
| `GEMINI_API_KEY` | none | Used automatically when `RA_PROVIDER=gemini` |
| `RA_TEMPERATURE` | `0.2` | Default temperature in `Settings`; pipeline stages currently use their own fixed values |
| `RA_MAX_TOKENS` | per provider | Default output cap in `Settings`; pipeline stages currently use their own caps |
| `RA_THINK` | `false` | Enable Ollama thinking mode (`think` field); responses are not streamed |
| `RA_NUM_CTX` | `8192` | Ollama context window |
| `RA_CACHE_PATH` | `cache/agent.sqlite3` | SQLite cache path |
| `RA_CACHE_TTL` | `86400` | Seconds a cached page stays fresh; the search cache defaults to `3600` s |
| `RA_TIMEOUT` | `20` | Retrieval timeout for search and page fetch; LLM HTTP timeouts are fixed in the adapters |
| `RA_WEB_TIMEOUT` | `360` | Wall-clock budget for one web run |
| `RA_WEB_TOKEN` | none (required) | Bearer token for `POST /api/research`; unset disables runs |
| `RA_WEB_RATE_LIMIT` | `5` | Requests allowed per client within one rate-limit window |
| `RA_WEB_RATE_WINDOW_S` | `60` | Length of the per-client sliding rate-limit window in seconds |
| `RA_WEB_MAX_CONCURRENCY` | `2` | Maximum simultaneous research runs |
| `RA_WEB_MAX_TOKENS` | `200000` | Per-run token cap, checked before each call and after each model call |
| `RA_WEB_MAX_COST_USD` | `1.0` | Per-run cost cap; unpriced models fail closed when set |
| `RA_PRICE_INPUT` | none | USD per million prompt tokens; overrides the price table |
| `RA_PRICE_OUTPUT` | none | USD per million completion tokens; must accompany the input price |

`.env.example` documents the same settings.

## Web interface

![Web interface after a completed run](docs/web-run.png)

The page streams the plan's sub-questions, each sub-agent's tool calls and
sources, evidence and verdict counts, and the writing stage. Clicking a citation
opens the source text and highlights the stored quote at its exact offsets.
Completed reports surface a limited-evidence quality banner and a "Sources
disagree" panel when verification found conflicting claims. The interface is
served directly from `web/` with no build step and no CDN dependencies.

A run is stopped at `RA_WEB_TIMEOUT` seconds. The timeout cancels the runner and
returns the partial trace, so a slow provider produces a diagnosable error
instead of a hung page.

### Web security

`POST /api/research` requires `Authorization: Bearer <RA_WEB_TOKEN>`. If
`RA_WEB_TOKEN` is unset it fails closed with `503`; a missing or wrong token
returns `401`. The browser UI asks for the token on first use and keeps it in
session storage.

The server also enforces a per-client sliding-window rate limit
(`RA_WEB_RATE_LIMIT` per `RA_WEB_RATE_WINDOW_S`), a global concurrency cap
(`RA_WEB_MAX_CONCURRENCY`), and per-run token and cost ceilings
(`RA_WEB_MAX_TOKENS`, `RA_WEB_MAX_COST_USD`). Budgets are checked before each
model or tool call and after each model call: a call already in flight when
another call crosses the cap may finish, but any later call is refused before
touching the provider or tool. Rate-limited or over-capacity requests return
`429` with `Retry-After`. Because a cost cap cannot be verified for an unpriced
model, those runs fail closed; set `RA_PRICE_INPUT` and `RA_PRICE_OUTPUT` (or
add a table entry) for providers not covered by `research_agent/pricing.py`.

Outbound page fetches resolve DNS once per hop, reject non-public addresses on
every redirect hop, and connect to the pinned IP address with the original
`Host` header and TLS SNI, closing the DNS-rebinding gap. Fetch, provider, tool,
and verification errors are normalized and passed through central redaction, so
API keys, bearer tokens, and URL credentials are masked in logs, errors, traces,
SSE frames, and browser payloads.

## Evaluation

The harness runs the full pipeline on 30 questions across eight software
engineering categories: asyncio, Python, HTTP, databases, testing, security,
containers, and performance. Questions are scored on whether a report was
published, whether cited quotes support their claims, how much citable evidence
was used, and whether known misconceptions appeared.

Support is reported two ways: strict, where only `supported` verdicts count, and
lenient, where `partial` also counts. The headline is strict support from an
independent judge, not the run's self-judged number. Confidence intervals are
95% cluster-bootstrap intervals over questions, using 2,000 resamples.

### Baseline

Published artifacts: [`evals/baseline-30/`](evals/baseline-30/).

Generation used `openai/gpt-oss-20b` through OpenRouter. The in-run judge was the
same 20b model. An independent re-judge used `openai/gpt-oss-120b`.

| Metric | Self-judged (20b) | Independent (120b) | 95% CI (120b) |
| --- | ---: | ---: | ---: |
| Success rate | 80.0% (24/30) | 80.0% | 66.7%-93.3% |
| Strict support | 81.1% | **73.1%** | 62.7%-82.2% |
| Lenient support | 95.6% | 94.0% | 86.1%-99.0% |
| Citation coverage | 81.3% | 81.3% | 67.7%-93.0% |
| Citation precision | 100.0% | 97.5% | 93.6%-100.0% |
| Keyword recall | 76.7% | 76.7% | 60.0%-90.0% |
| Misconception hits | 0.0% | 0.0% | 0.0%-0.0% |

The independent judge reviewed 150 cited claims: 113 supported, 31 partial, and 6
unsupported, with no contradictions. Citation precision is 100% by construction
in a normal run because the writer can only cite supported, provenance-verified
records. The 97.5% figure is the independent judge's semantic assessment of those
cited claims, and both numbers are kept because they measure different things.

The baseline cost 980,354 tokens and 4,258 seconds (71 minutes), or 32,678
tokens, 142 seconds, and $0.0023 per question. Total cost was $0.069.

Six questions failed: four empty drafts, one 600-second timeout, and one report
with uncited synthesis prose. The failures are documented in the published
baseline rather than removed. The empty drafts came from hidden reasoning
consuming the output budget, and the timeout came from an unbounded tool call.
The pipeline now requests low reasoning effort from the writer, bounds every tool
call at 60 seconds, instructs the writer to use cited prose instead of markdown
tables or bullet lists, and records evidence gaps under Limitations.

### Repair run

A targeted rerun of the six failed questions published 6/6 reports
([`evals/fixes-6/`](evals/fixes-6/)). The independent 120b judge measured 86.8%
strict support (73.5%-97.6% CI) and 96.7% lenient support over 36 claims, with 30
supported, 4 partial, and 2 unsupported. The set cost $0.0143, or $0.0024 per
question.

This is a repair check, not a replacement baseline. The questions were selected
because they failed, so their success rate is not comparable to the 30-question
sample. The frozen baseline remains the historical reference; ablations require a
fresh post-fix control generated with the same code as the ablation runs.

### Reproducing the evaluation

```powershell
$env:RA_PROVIDER='openrouter'
$env:RA_MODEL='openai/gpt-oss-20b'
$env:RA_JUDGE_MODEL='openai/gpt-oss-20b'
python -m evals.run --preflight
python -m evals.run --all --out evals/runs/baseline-30 --concurrency 2 --timeout 600 --verbose
python -m evals.rejudge evals/runs/baseline-30 --judge-model openai/gpt-oss-120b --mode all
```

`evals.rejudge` defaults to `--mode targeted`: it re-judges low-confidence
claims, claims named in `conflicts.json`, and a deterministic sample of three
completed reports (`--sample-reports`, `--seed`, optional `--max-claims`). Claims
left unselected keep their generation-time verdicts, and the output marks the
coverage as partial. Pass `--mode all` to reproduce the exhaustive replay used
for the published baseline. `--dry-run` prints the selection without an API key.

Each question writes `record.json` as soon as it finishes. `--resume` keeps
completed rows and retries failures or missing questions; a changed question
invalidates its old record. `--keep-failures` preserves failed rows.

Every run also writes `summary.json`, `summary.md`, and `manifest.json`. The
manifest records the git commit and branch, dataset SHA-256, selected subset hash,
pipeline settings, and runtime versions. The API key is recorded only as `set` or
`missing`.

The ablation flags are `--single-agent`, `--no-verify`, and `--no-cache`, and the
chosen flags are recorded in `summary.json`. With `--no-verify`, support is `n/a`
rather than `0%`; use `evals.rejudge` to score those runs independently. The
design and analysis method are in [`evals/ablations.md`](evals/ablations.md).

## Tracing and cost

Every run produces a span tree from pipeline to stage to sub-agent to LLM call or
tool call. `trace.json` holds the data; `trace.html` is a self-contained
waterfall with per-stage token tables, per-model cost, the critical path, and the
slowest calls.

```bash
python -m examples.step11_trace
# reports/trace.json
# reports/trace.html
```

Tokens are counted once, on LLM spans; stage totals roll up without double
counting. A model missing from the price table produces `n/a` and names the
model instead of reporting `$0.00`. Prices reflect this deployment and can be
overridden with `RA_PRICE_INPUT` and `RA_PRICE_OUTPUT`.

## Repository layout

| Path | Contents |
| --- | --- |
| `research_agent/` | Pipeline, planner, sub-agents, evidence store, writer, verifier, tracing, and provider adapters |
| `research_agent/llm/` | Ollama and OpenAI-compatible adapters with shared retry handling |
| `research_agent/retrieval/` | Search, fetch, extraction, SQLite cache, and SSRF guard |
| `evals/` | Dataset, runner, metrics, re-judge, ablation design, and published run artifacts |
| `web/` | FastAPI server and the browser interface |
| `examples/` | Step-by-step scripts for individual pipeline stages |
| `tests/` | Deterministic offline test suite |

## Development

```bash
pip install -e ".[dev]"
python -m ruff check .
python -m pytest
```

The suite has 458 tests and runs without an API key or network access. Model
calls are replaced by scripted fake clients. CI runs the same lint and test
commands on Python 3.11 and 3.12 for every push and pull request.

## Limitations

- Support labels come from an LLM judge. The independent re-judge reduces
  self-judging bias but does not eliminate judge error. Targeted re-judging
  leaves unselected claims at their generation-time verdicts, so its aggregate
  support rate mixes judges and is disclosed as partial coverage.
- The baseline contains 30 questions. Confidence intervals are correspondingly
  wide, and the set can detect large regressions more reliably than small ones.
- The frozen baseline predates several writer and tool fixes. Post-fix
  measurements require a new control run.
- Ablation results are not available yet. The harness exists, but the runs need
  provider credit.
- Retrieval quality depends on search providers, page availability, and
  extraction. A missing source becomes an evidence gap, not an invented claim.
- Cost figures use this deployment's price table and may differ from vendor list
  prices.

## Documentation

- [Internal contracts (Phase 1)](docs/architecture/contracts.md)
- [Architecture snapshot (Phase 0)](docs/architecture/current-state.md)
- [Quality baseline (Phase 0)](docs/quality/baseline.md)
- [Evaluation methodology and metrics](evals/README.md)
- [Ablation design and analysis](evals/ablations.md)
- [Frozen 30-question baseline](evals/baseline-30/README.md)
- [Six-question repair run](evals/fixes-6/README.md)
- [Build roadmap](ROADMAP.md)
