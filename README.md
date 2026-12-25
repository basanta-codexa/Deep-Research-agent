# Deep Research Agent

[![CI](https://github.com/basanta-codexa/Deep-Research-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/basanta-codexa/Deep-Research-agent/actions/workflows/ci.yml)

Deep Research Agent converts a technical question into a markdown report with
claim-level citations. It plans sub-questions, researches them in parallel,
checks extracted quotes against fetched source text, verifies claims with an
LLM judge, and writes prose where each factual paragraph cites stored evidence.

The agent loop, provider adapters, retrieval pipeline, tracing, web interface,
and evaluation harness are implemented directly in Python without an agent
framework.

## Pipeline

1. **Plan.** The planner splits the question into three to five sub-questions,
   each with a search query.
2. **Research.** Sub-agents run in parallel under a concurrency limit. Each runs
   a bounded tool loop using `read_source`, then extracts structured findings
   with a source URL, claim, quote, and character offsets into the cached page.
3. **Verify evidence.** Quotes are located in the fetched page text. A judge
   labels each claim as `supported`, `partial`, `unsupported`, or `contradicted`
   using the quote, claim, source domain, and authority tier. A separate pass
   flags potentially incompatible claims across sources.
4. **Write.** The writer receives only citable evidence IDs, claims, quotes,
   source domains, trust tiers, coverage notes, and conflicts. It does not
   receive URLs or raw page text. Citation IDs are rendered as source-number
   references, and the evidence appendix records each cited quote's character
   span in its source.
5. **Check and publish.** Deterministic checks validate citations, required
   sections, raw URLs, and multi-source requirements. Known citation failures
   get one repair attempt. Uncited paragraphs that remain after repair are
   removed; unknown citations, raw URLs, empty drafts, and other hard failures
   block publication. A quality gate rejects reports below minimum source,
   claim, or coverage thresholds and marks weaker reports as limited evidence.

## Status

| Area | State |
| --- | --- |
| Pipeline | Planning, parallel research, evidence verification, writing, and quality checks are implemented. |
| Web interface | FastAPI and server-sent events; plain HTML, CSS, and JavaScript with no build step. |
| Providers | Ollama, Groq, OpenAI, OpenRouter, and Gemini. |
| Evaluation | A 30-question baseline and six-question repair run are published with independent re-judging. |
| Ablations | Runner flags and paired analysis are implemented; runs are pending provider credit. |
| CI | Ruff and pytest on Python 3.11 and 3.12. |

## Quickstart

Requires Python 3.11 or newer. Ollama runs locally without an API key; hosted
providers require a key.

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e .
Copy-Item .env.example .env
```

On macOS or Linux, activate with `source .venv/bin/activate` and copy the
environment file with `cp .env.example .env`.

Set `RA_PROVIDER` in `.env` to one of the configured providers. The code default
is `ollama`; `.env.example` starts on `groq`.

| Provider | `RA_PROVIDER` | Default model | Default base URL | Key |
| --- | --- | --- | --- | --- |
| Ollama | `ollama` | `qwen3.5:4b` | `http://localhost:11434` | none |
| Groq | `groq` | `openai/gpt-oss-120b` | `https://api.groq.com/openai/v1` | `GROQ_API_KEY` |
| OpenAI | `openai` | `gpt-4.1-mini` | `https://api.openai.com/v1` | `OPENAI_API_KEY` |
| OpenRouter | `openrouter` | `openai/gpt-oss-20b` | `https://openrouter.ai/api/v1` | `OPENROUTER_API_KEY` |
| Gemini | `gemini` | `gemini-3.5-flash-lite` | `https://generativelanguage.googleapis.com/v1beta/openai` | `GEMINI_API_KEY` |

For Ollama, start the server and pull the configured model. For hosted
providers, set the matching provider key or `RA_API_KEY` in `.env`.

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

Settings are read from environment variables or a local `.env` file. Real
environment variables take precedence over `.env`.

| Variable | Default | Purpose |
| --- | --- | --- |
| `RA_PROVIDER` | `ollama` | `ollama`, `groq`, `openai`, `openrouter`, or `gemini` |
| `RA_MODEL` | per provider | Generation model |
| `RA_JUDGE_MODEL` | ollama: none; groq/openrouter: `openai/gpt-oss-20b`; openai: `gpt-4.1-nano`; gemini: `gemini-3.5-flash-lite` | Model for support judging; empty or equal to `RA_MODEL` reuses the main client |
| `RA_BASE_URL` | per provider | Provider endpoint override |
| `RA_API_KEY` | none | Explicit key for any hosted provider; takes precedence over provider-specific keys |
| `GROQ_API_KEY` | none | Used when `RA_PROVIDER=groq` |
| `OPENAI_API_KEY` | none | Used when `RA_PROVIDER=openai` |
| `OPENROUTER_API_KEY` | none | Used when `RA_PROVIDER=openrouter` |
| `GEMINI_API_KEY` | none | Used when `RA_PROVIDER=gemini` |
| `RA_TEMPERATURE` | `0.2` | Stored in `Settings`; pipeline stages use their own fixed temperatures |
| `RA_MAX_TOKENS` | none (unset) | Stored in `Settings`; pipeline stages use their own output caps |
| `RA_THINK` | `false` | Enable Ollama reasoning mode; responses are not streamed |
| `RA_NUM_CTX` | `8192` | Ollama context window |
| `RA_CACHE_PATH` | `cache/agent.sqlite3` | SQLite cache path |
| `RA_CACHE_TTL` | `86400` | Fetch cache TTL in seconds; search cache defaults to `3600` seconds |
| `RA_TIMEOUT` | `20` | Retrieval timeout for search and page fetch; adapter HTTP timeouts are fixed |
| `RA_WEB_TIMEOUT` | `360` | Wall-clock limit for one web run |
| `RA_WEB_TOKEN` | none (required) | Bearer token for `POST /api/research`; unset disables runs |
| `RA_WEB_RATE_LIMIT` | `5` | Requests allowed per client per rate-limit window |
| `RA_WEB_RATE_WINDOW_S` | `60` | Length of the per-client sliding window in seconds |
| `RA_WEB_MAX_CONCURRENCY` | `2` | Maximum simultaneous research runs |
| `RA_WEB_MAX_TOKENS` | `200000` | Per-run token cap |
| `RA_WEB_MAX_COST_USD` | `1.0` | Per-run cost cap; unpriced models fail closed |
| `RA_PRICE_INPUT` | none | USD per million prompt tokens; overrides the price table |
| `RA_PRICE_OUTPUT` | none | USD per million completion tokens; must be set with `RA_PRICE_INPUT` |

Prices in `research_agent/pricing.py` reflect this deployment. Ollama, Groq, and
Gemini default to `$0` for free tiers; set both price variables for paid usage.
`.env.example` documents the available settings.

## Web interface

![Web interface after a completed run](docs/web-run.png)

The page streams the plan's sub-questions, each sub-agent's tool calls and
sources, evidence and verdict counts, and the writing stage. Clicking a citation
opens the source text and highlights the stored quote at its exact offsets.
Completed reports show a limited-evidence banner when quality warnings are
present and a "Sources disagree" panel when verification finds conflicting
claims. Static files are served directly from `web/` without a build step or CDN
dependencies.

A run stops at `RA_WEB_TIMEOUT` seconds. The timeout cancels the pipeline and
returns the partial trace so slow providers produce a diagnosable error rather
than a hung request.

### Web security

`POST /api/research` requires `Authorization: Bearer <RA_WEB_TOKEN>`. If
`RA_WEB_TOKEN` is unset, the endpoint fails closed with `503`; a missing or
invalid token returns `401`. The browser UI prompts for the token on first use
and stores it in session storage.

The server enforces a per-client sliding-window rate limit
(`RA_WEB_RATE_LIMIT` per `RA_WEB_RATE_WINDOW_S`), a global concurrency cap
(`RA_WEB_MAX_CONCURRENCY`), and per-run token and cost ceilings
(`RA_WEB_MAX_TOKENS`, `RA_WEB_MAX_COST_USD`). Budgets are checked before model
and tool calls and after model calls. A call already in flight when another call
crosses a cap may finish; later calls are refused before reaching the provider
or tool. Rate-limited or over-capacity requests return `429` with `Retry-After`.
A cost cap cannot be verified for an unpriced model, so those runs fail closed;
set `RA_PRICE_INPUT` and `RA_PRICE_OUTPUT` or add a price table entry.

Outbound fetches resolve DNS once per hop, reject non-public addresses on every
redirect, and connect to the pinned IP address while preserving the original
`Host` header and TLS SNI. API keys, bearer tokens, URL credentials, and other
registered secrets are redacted from logs, errors, traces, SSE frames, and
browser payloads.

## Evaluation

The evaluation harness runs the full pipeline on 30 software engineering
questions across eight categories: asyncio, Python, HTTP, databases, testing,
security, containers, and performance. Metrics cover report publication, claim
support, citable evidence usage, citation coverage, keyword recall,
misconceptions, token usage, latency, and cost.

Support is reported in two forms: strict, where only `supported` verdicts count,
and lenient, where `partial` also counts. The headline metric is strict support
from an independent judge. Confidence intervals are 95% cluster-bootstrap
intervals over questions with 2,000 resamples.

### Baseline

Published artifacts: [`evals/baseline-30/`](evals/baseline-30/).

Generation used `openai/gpt-oss-20b` through OpenRouter with the same model as
the in-run judge. The independent re-judge used `openai/gpt-oss-120b`.

| Metric | Self-judged (20b) | Independent (120b) | 95% CI (120b) |
| --- | ---: | ---: | ---: |
| Success rate | 80.0% (24/30) | 80.0% | 66.7%-93.3% |
| Strict support | 81.1% | **73.1%** | 62.7%-82.2% |
| Lenient support | 95.6% | 94.0% | 86.1%-99.0% |
| Citation coverage | 81.3% | 81.3% | 67.7%-93.0% |
| Citation precision | 100.0% | 97.5% | 93.6%-100.0% |
| Keyword recall | 76.7% | 76.7% | 60.0%-90.0% |
| Misconception hits | 0.0% | 0.0% | 0.0%-0.0% |

The independent judge reviewed 150 judged claims: 113 supported, 31 partial,
and 6 unsupported, with no contradictions. Citation precision is 100% by
construction in a normal run because the writer can cite only records that
passed the quote-in-page and support gates. The 97.5% figure is the
micro-averaged re-judged precision over the 118 cited records (3 of them
re-judged unsupported); the two numbers measure different properties.

The baseline used 980,354 tokens and 4,258 seconds (71 minutes), or 32,678
tokens, 142 seconds, and $0.0023 per question. Total cost was $0.069.

Six questions failed: four empty drafts, one 600-second timeout, and one report
with uncited synthesis prose. The empty drafts resulted from hidden reasoning
consuming the output budget; the timeout came from an unbounded tool call. The
pipeline now requests low reasoning effort from the writer, bounds every tool
call at 60 seconds, directs the writer toward cited prose rather than markdown
tables or bullet lists, and records evidence gaps under Limitations.

### Repair run

A targeted rerun of the six failed questions published 6/6 reports
([`evals/fixes-6/`](evals/fixes-6/)). The independent 120b judge measured 86.8%
strict support (73.5%-97.6% CI) and 96.7% lenient support over 36 claims: 30
supported, 4 partial, and 2 unsupported. The set cost $0.0143, or $0.0024 per
question.

This is a repair check, not a new baseline. The questions were selected because
they failed, so their success rate is not comparable to the 30-question sample.
The frozen baseline remains the historical reference; ablations require a fresh
post-fix control generated with the same code as the ablation runs.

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
not selected keep their generation-time verdicts, and the output marks coverage
as partial. Use `--mode all` to reproduce the exhaustive replay used for the
published baseline. `--dry-run` prints the selection without calling an API.

Each question writes `record.json` as soon as it finishes. `--resume` keeps
completed rows and retries failures or missing questions; a changed question
invalidates its old record. `--keep-failures` retains failed rows.

Every run writes `summary.json`, `summary.md`, and `manifest.json`. The manifest
records the git commit and branch, dataset SHA-256, selected subset hash,
pipeline settings, and runtime versions. The API key is stored only as `set` or
`missing`.

The ablation flags are `--single-agent`, `--no-verify`, and `--no-cache`; active
flags are recorded in `summary.json`. With `--no-verify`, support is `n/a`
rather than `0%`; score those runs independently with `evals.rejudge`. See
[`evals/ablations.md`](evals/ablations.md) for the run plan and analysis method.

## Tracing and cost

Every run produces a span tree from pipeline to stage to sub-agent to LLM or tool
call. `trace.json` contains the data; `trace.html` is a self-contained waterfall
with per-stage token tables, per-model cost, the critical path, and the slowest
calls.

```bash
python -m examples.step11_trace
# reports/trace.json
# reports/trace.html
```

Tokens are counted once on LLM spans; stage totals roll up without double
counting. A model missing from the price table produces `n/a` and names the
model rather than reporting `$0.00`. Prices can be overridden with
`RA_PRICE_INPUT` and `RA_PRICE_OUTPUT`.

## Repository layout

| Path | Contents |
| --- | --- |
| `research_agent/` | Pipeline, planner, sub-agents, evidence store, writer, verifier, tracing, and configuration |
| `research_agent/llm/` | Ollama and OpenAI-compatible adapters with shared transport and retry handling |
| `research_agent/retrieval/` | Search, fetch, extraction, SQLite cache, and SSRF guard |
| `evals/` | Dataset, runner, metrics, re-judge, ablation tooling, and published artifacts |
| `web/` | FastAPI server and browser interface |
| `examples/` | Scripts for individual pipeline stages and tracing |
| `tests/` | Deterministic offline test suite |
| `docs/` | Architecture contracts, current architecture, and quality baseline |

## Development

```bash
pip install -e ".[dev]"
python -m ruff check .
python -m pytest
```

The offline suite contains 471 tests and runs without an API key or network
access. Model calls are replaced by scripted fake clients. CI runs Ruff and
pytest on Python 3.11 and 3.12 for pushes and pull requests.

## Limitations

- Support labels come from an LLM judge. Independent re-judging reduces
  self-judging bias but does not eliminate judge error. Targeted re-judging
  leaves unselected claims at their generation-time verdicts, so its aggregate
  support rate mixes judges and is disclosed as partial coverage.
- The baseline contains 30 questions. Confidence intervals are wide, and the set
  detects large regressions more reliably than small ones.
- The frozen baseline predates several writer and tool fixes. Post-fix
  measurements require a new control run.
- Ablation results are not yet available; the harness exists, but runs need
  provider credit.
- Retrieval quality depends on search providers, page availability, and
  extraction. Missing evidence becomes a recorded gap, not an invented claim.
- Cost figures use this deployment's price table and may differ from vendor
  list prices.

## Documentation

- [Internal contracts](docs/architecture/contracts.md)
- [Architecture overview](docs/architecture/current-state.md)
- [Quality baseline](docs/quality/baseline.md)
- [Evaluation methodology and metrics](evals/README.md)
- [Ablation design and analysis](evals/ablations.md)
- [Frozen 30-question baseline](evals/baseline-30/README.md)
- [Six-question repair run](evals/fixes-6/README.md)
- [Roadmap](ROADMAP.md)
