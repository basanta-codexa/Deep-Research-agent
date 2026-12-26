# Architecture Overview

This document describes the current implementation of the research agent:
its request paths, stage responsibilities, module boundaries, and known
operational constraints. For detailed API and data-shape guarantees, see
[`contracts.md`](contracts.md).

## System summary

By default the agent executes a single-pass research pipeline. One question
becomes a plan, a set of parallel tool-using sub-agents, a provenance-checked
evidence store, LLM claim verification, a citation-gated report, and a quality
assessment. Adaptive research mode is available behind configuration, disabled
by default: a bounded controller assesses deterministic coverage after each
round and can run validated follow-up tasks before the same verify and write
stages.

The web layer streams runs to a browser over server-sent events, including
optional adaptive round/coverage/follow-up/stop events. The evaluation harness
runs the same pipeline over a fixed dataset and records metrics, provenance
metadata, and per-question artifacts.

```text
Browser (plain HTML/CSS/JS)
  -> POST /api/research (bearer token, rate limit, concurrency gate, timeout)
       -> web.events.stream_run
            -> ResearchPipeline.run
                 -> plan       Planner -> 3-5 sub-questions
                 -> research   ResearchOrchestrator -> parallel SubAgents
                                 -> Agent loop -> read_source
                                      -> DuckDuckGo search -> cached fetch
                                      -> trafilatura extraction
                                 -> extractor -> structured findings
                               [optional adaptive mode, off by default]
                               ResearchController -> bounded rounds
                                 -> merge evidence -> verify new items
                                 -> assess coverage -> validated follow-ups
                                 -> stop reason before write
                 -> evidence   EvidenceStore -> quote spans, dedupe, provenance
                 -> verify     ClaimVerifier -> support verdicts + conflicts
                 -> write      ReportWriter -> checks -> repair/cleanup
                 -> quality    assess_quality -> publish/reject/limited
            -> SSE: start / span / report / error / done (+ keep-alive)
                    optional adaptive: round / coverage / follow_up / stop
                 -> web.payload.build_payload

CLI and evaluation harness
  python -m evals.run          same pipeline -> per-question artifacts + summary
  python -m examples.stepN_*   stage demos and live-provider examples
```

## Entry points

### Web server

- `python -m web.server` or `uvicorn web.server:app` starts the FastAPI
  application.
- `web.server.create_app` builds security and timeout configuration. The
  pipeline is constructed in the FastAPI lifespan by `build_pipeline`: one
  generation client, one optional judge client,
  `make_subagent_tools(settings)` (which exposes only `read_source`), and
  adaptive research settings from `Settings` (disabled by default).
- Endpoints:
  - `GET /` serves `web/static/index.html`.
  - `GET /api/config` returns provider, model, judge model, timeout, rate limit,
    concurrency, token cap, cost cap, and adaptive research flags/limits.
  - `GET /api/health` and `GET /health` return process liveness only; they do not
    check the LLM provider, cache, or outbound network.
  - `POST /api/research` authenticates and streams a run over SSE.
- Request processing in `POST /api/research`: per-client rate limit, token
  configuration check (`503` when unset), bearer token verification (`401`),
  question normalization and length validation (`8-500` characters after
  normalization), global concurrency gate (`429`), then `stream_run`.
- `web.events.stream_run` creates a `Tracer` with a queue listener, starts
  `pipeline.run` as a task, and emits SSE frames. A wall-clock timeout emits an
  error event with the partial trace and cancels the runner. Idle waits emit
  `: keep-alive` comments. Concurrency release is idempotent and runs from both
  stream cleanup and a background task.
- `web.payload.build_payload` converts a completed `PipelineResult` into the
  browser payload: rendered HTML, markdown, cited sources and passages with
  character spans, quality assessment, conflicts, optional adaptive research
  summary (`research`), verdict counts, usage, timings, trace summary, cost,
  unpriced models, and run metadata.
- `web.render` escapes model text before formatting a limited markdown subset
  and converting citations into interactive buttons.

### Evaluation CLI

- `python -m evals.run` loads `evals/dataset.jsonl` (30 questions, 8
  categories) and selects items using `--all`, `--sample`, `--category`, or
  `--id`. With no selector it runs the first three questions.
- Modes:
  - `--dry-run` prints selected questions without network or model calls.
  - `--preflight` makes one small live call to the generation model and, if
    different, the judge model.
  - Normal mode builds a `ResearchPipeline`, runs each item with a per-question
    timeout (default 300 seconds), writes each item immediately, and can stop
    early on account-level provider failures.
- `evals.harness.run_item` catches per-question timeouts and returns a failed
  result containing the partial trace. Per-question artifacts are `report.md`,
  `evidence.json`, optional `conflicts.json`, `plan.json`, `record.json`,
  `trace.json`, and `trace.html`.
- Run-level artifacts are `summary.json`, `summary.md`, and `manifest.json`.
  The manifest records repository commit and dirty state, dataset hashes,
  settings (key presence only), package versions, and CLI options.
- Supporting CLIs: `evals.recompute`, `evals.rejudge`, `evals.compare`, and
  `evals.ablation_stats`.

## Pipeline stages

| Stage | Code | Behavior |
| --- | --- | --- |
| Plan | `planning.Planner.plan` | Requests 3-5 searchable sub-questions. Uses plain-mode calls with tolerant JSON extraction, Pydantic validation, one repair attempt with validator feedback, and a doubled token budget after truncation. The `single_agent` ablation bypasses the planner and creates one sub-question. |
| Research | `subagent.ResearchOrchestrator.run`, `SubAgent.run` | Runs sub-agents in parallel under a semaphore (`concurrency=2` by default). Each sub-agent first runs a `read_source`-only `Agent` loop (`max_steps=5` in the web pipeline, 3 in evals; 60-second tool timeout; repeated-call detection), then extracts structured findings from notes and source text with `structured.complete_json`. Source URLs and titles are collected from tool output; returned text is bounded. |
| Adaptive research (optional) | `research_loop.ResearchController` | Enabled only when `adaptive_research` is configured. Runs bounded rounds over the same planner and orchestrator; after each round it accumulates evidence into one store, verifies only new evidence, scans conflicts, and builds a deterministic coverage assessment. The follow-up planner is a separate schema from `Plan`; deterministic code validates traceability, rejects URLs/search operators, deduplicates, caps tasks (hard cap 5/round), and enforces run-global rounds, source, fetch, per-domain, token, cost, and time limits. Writing starts only after the loop stops. Partial results stop with an explicit stop reason and are labelled in the report. |
| Evidence | `evidence.EvidenceStore` | Registers source text, deduplicates exact quotes and near-duplicate claims per URL, and locates each quote deterministically (`exact`, `normalized`, or `fragments`). Quotes found only in full page text outside the agent's read window are marked `outside_window` and are not citable. |
| Verify | `verify.verify_store`, `ClaimVerifier` | For each verified quote, a judge call receives claim, quote, source domain, and authority tier and returns `supported`, `partial`, `unsupported`, or `contradicted`. Failed items are retried once serially; still-failed items become `unjudged` and are not citable. A separate call scans up to 24 claims for incompatible pairs. `apply_verification` writes verdicts and trust tiers back to the store. With `verify=False`, evidence stays `unchecked` and remains citable. Adaptive mode calls the same judge/conflict helpers per round and reports the verify stage as `incremental` instead of rerunning `verify_store`. |
| Write | `writer.ReportWriter.write` | The writer sees citable evidence IDs, claims, quotes, source domains, trust tiers, coverage notes, gaps, and conflicts, but no URLs or raw page text. Required structure: title, Summary, Limitations, at least two content sections, and citations. Deterministic checks validate unknown IDs, missing citations, raw URLs, structure, uncited paragraphs, and multi-source rules. One repair attempt uses the exact problem list. Remaining uncited paragraphs are removed deterministically; unresolved multi-source findings become warnings. Hard errors block publication. References and the evidence appendix are generated from the store. |
| Quality | `quality.assess_quality` | Hard failures block publication: fewer than 2 cited sources, fewer than 3 cited claims, fewer than 3 citable claims, or less than 50% sub-question coverage. Soft findings set status to `limited` and add notes to markdown and payload: partial or low-confidence citations, conflicts, unresolved multi-source warnings, removed paragraphs, aggregator-only sources, and uncovered sub-questions. |
| Result | `PipelineResult`, `web.payload`, `evals.harness` | Stage exceptions are recorded in `stage_errors` and `error` rather than escaping the pipeline. Usage, timings, trace, verification, quality, report, plan, and store travel with the result. |

### Citation and provenance invariants

- Evidence is keyed by a hash of the URL and normalized quote prefix. Records
  carry claim, quote, URL, title, sub-questions, confidence, match type,
  character span, support verdict and reason, and trust tier.
- `EvidenceStore.citable()` requires verified provenance and a support verdict
  other than `unsupported`, `contradicted`, or `unjudged`. `supported`,
  `partial`, and standalone `unchecked` records can be citable.
- The writer never receives fetchable URLs or raw page text. Citation IDs must
  resolve to stored records; references and the appendix are generated from
  stored data.
- `renumber` maps evidence IDs to source numbers. `web.payload` reuses the same
  function and relocates a passage span if stored offsets no longer match the
  source text.
- The quality gate can reject a report as insufficient or publish it with a
  `limited` designation; the result is enforced in generated artifacts, not only
  in presentation text.

## LLM providers

| Capability | Ollama (`ollama`) | OpenAI-compatible (`groq`, `openai`, `openrouter`, `gemini`) |
| --- | --- | --- |
| Endpoint | `POST /api/chat`, non-streaming | `POST /chat/completions`, non-streaming |
| Tool calls | Arguments normalized to dict; missing IDs generated | `tools` with `tool_choice: auto`; JSON-string arguments parsed to dict; malformed arguments raise `LLMError`; provider metadata in `extra_content` is preserved across turns |
| JSON mode | `format: "json"` when requested | `response_format: {"type": "json_object"}` when requested |
| Streaming | Not implemented; `think` is a request flag | Not implemented |
| Usage | `prompt_eval_count`, `eval_count` | `prompt_tokens`, `completion_tokens`, `total_tokens`; pricing is applied by tracing |
| Reasoning hint | Ignored; `RA_THINK` toggles `think` | `reasoning.effort` for OpenRouter or top-level `reasoning_effort` for supported OpenAI model families |
| HTTP timeout | 180 seconds | 120 seconds |
| Retry policy | Shared `post_json`, `max_retries=2` | Shared `post_json`, `max_retries=2` |
| Cancellation | Async httpx task cancellation; no provider-side cancel or resume | Same |
| Errors | Permanent 4xx and provider error payloads raise `PermanentLLMError`; retryable statuses retry; messages are redacted | Same |

Shared transport behavior in `llm/transport.py`:

- Retryable HTTP statuses are `408`, `409`, `425`, `429`, `500`, `502`, `503`,
  `504`, plus `httpx.TransportError`.
- Backoff is exponential with jitter, capped at 20 seconds plus jitter, except
  a numeric `Retry-After`, which is currently honored without an upper bound.
- Other 4xx responses and 2xx payloads containing an error object are
  permanent.
- `structured.complete_json` attempts plain JSON parsing, a stricter plain
  prompt, then provider JSON mode, accumulating usage across attempts.

Provider defaults live in `research_agent/config.py`:

- `ollama`: `qwen3.5:4b`, `http://localhost:11434`, no key.
- `groq`: `openai/gpt-oss-120b`, `https://api.groq.com/openai/v1`,
  `GROQ_API_KEY`.
- `openai`: `gpt-4.1-mini`, `https://api.openai.com/v1`, `OPENAI_API_KEY`.
- `openrouter`: `openai/gpt-oss-20b`, `https://openrouter.ai/api/v1`,
  `OPENROUTER_API_KEY`.
- `gemini`: `gemini-3.5-flash-lite`,
  `https://generativelanguage.googleapis.com/v1beta/openai`, `GEMINI_API_KEY`.

Pricing in `research_agent/pricing.py` treats Ollama, Groq, and Gemini as `$0`
free-tier deployments by default, includes OpenRouter prices for two `gpt-oss`
models, and includes example OpenAI entries. Models without a price return
`None`; traces record them as unpriced and cost caps fail closed. Both
`RA_PRICE_INPUT` and `RA_PRICE_OUTPUT` override the table only when both are
valid numbers.

## Module inventory

| Path | Responsibility |
| --- | --- |
| `research_agent/config.py` | `.env` loader, `Settings`, provider defaults, API-key resolution, safe summary. |
| `research_agent/llm/base.py` | Provider-neutral message, tool call, usage, response, error, and client types. |
| `research_agent/llm/transport.py` | Shared HTTP POST, retry classification, backoff, provider error wrapping. |
| `research_agent/llm/ollama.py` | Raw HTTP Ollama `/api/chat` adapter. |
| `research_agent/llm/openai_compat.py` | OpenAI-compatible adapter used for Groq, OpenAI, OpenRouter, and Gemini. |
| `research_agent/llm/__init__.py` | Adapter factory (`create_client`) and public LLM exports. |
| `research_agent/pricing.py` | Price table, environment overrides, unpriced-model handling, `RunBudget`. |
| `research_agent/structured.py` | JSON extraction and plain-to-JSON-mode fallback ladder with usage accumulation. |
| `research_agent/planning.py` | Planner prompt, `Plan` and `SubQuestion` schemas, repair loop. |
| `research_agent/agent.py` | ReAct tool loop with step limit, loop detection, tool timeout, output truncation. |
| `research_agent/subagent.py` | Two-phase sub-agent, structured finding extraction, concurrent orchestrator. |
| `research_agent/tools/registry.py` | Tool schema generation from typed functions, Pydantic validation, safe error text. |
| `research_agent/tools/web.py` | `web_search`, `fetch_page`, `read_source`, relevant-window selection, authority-ranked fetch fallback. |
| `research_agent/tools/builtin.py` | Restricted calculator and demo search corpus for examples. |
| `research_agent/retrieval/search.py` | `SearchBackend` protocol, DuckDuckGo backend via worker thread, cached search wrapper. |
| `research_agent/retrieval/fetch.py` | SSRF guard, DNS pinning, redirect/port/content-type/size controls, trafilatura extraction with fallback. |
| `research_agent/retrieval/cache.py` | SQLite TTL cache and `NullCache` ablation backend. |
| `research_agent/evidence.py` | Quote location, evidence records, store dedupe/merge, save/load, citable gate. |
| `research_agent/research_loop.py` | Bounded adaptive controller, coverage assessment, follow-up schema/validation/planner outcome types, stop reasons, trace attributes. |
| `research_agent/retrieval/limits.py` | Run-scoped retrieval limiter (`ContextVar`): source/fetch/per-domain caps, canonical URL and content dedupe, blocked-fetch accounting. |
| `research_agent/verify.py` | Support judge, conflict scan, retry handling, trust assignment, incremental verification helpers. |
| `research_agent/writer.py` | Writer prompt, brief, citation checks, repair/cleanup, references/appendix, report model. |
| `research_agent/quality.py` | Publication hard/soft gate and markdown quality note. |
| `research_agent/authority.py` | Deterministic primary/community/aggregator/unknown tiers and search ranking. |
| `research_agent/pipeline.py` | Stage orchestration, budget and trace wiring, quality integration, failure capture. |
| `research_agent/tracing.py` | Context-local span tree, listeners, usage/cost aggregation, JSON/HTML traces, traced LLM wrapper. |
| `web/server.py` | FastAPI app, lifespan pipeline, endpoints, auth and limits, SSE response. |
| `web/events.py` | Tracer listener to SSE bridge, timeout/cancellation handling, keep-alive, adaptive event fan-out. |
| `web/adaptive_events.py` | Schema-validated, bounded, redacted adaptive SSE events derived from trace spans. |
| `web/security.py` | Security configuration, bearer parsing and comparison, sliding-window limiter, concurrency gate. |
| `web/payload.py`, `web/render.py` | Browser payload builder (including adaptive research summary) and safe markdown-to-HTML renderer. |
| `web/static/` | `index.html`, `app.js`, `styles.css` browser client. |
| `evals/dataset.py` | JSONL dataset schema and category counts. |
| `evals/run.py`, `evals/harness.py` | Evaluation CLI, selection, pipeline construction, per-item execution and artifact writing. |
| `evals/metrics.py`, `evals/compare.py`, `evals/ablation_stats.py` | Metrics, bootstrap intervals, failure taxonomy, summary comparison, paired ablation statistics. |
| `evals/rejudge.py`, `evals/recompute.py` | Offline re-judging with quota-aware selection and summary recomputation. |
| `evals/manifest.py` | Provenance snapshot without recording secret values. |
| `tests/` | 28 offline pytest modules (518 tests) using scripted fakes; no API key or network required. |
| `examples/` | `step1` through `step11` scripts for individual stages and tracing; several require a live provider. |

## Retrieval, fetch, and safety controls

- **Search:** DuckDuckGo via synchronous `ddgs` in a worker thread, timeout from
  `RA_TIMEOUT` (default 20 seconds), one retry, result rows require absolute
  `http(s)` URLs, and failures raise `SearchError`. `CachedSearch` keys on
  `search:{backend.name}:{max_results}:{query.strip().lower()}`, defaults to a
  3600-second TTL, does not cache empty results, and refreshes cached entries
  with invalid URLs. Current tool wiring does not pass `settings.cache_ttl_s`
  to `CachedSearch`, so search TTL is fixed at 3600 seconds.
- **Read path:** `read_source` requests five results, ranks them by source
  authority, tries up to five fetches, and returns the first extracted
  relevant window. `relevant_window` keeps the page head plus keyword-overlapping
  paragraphs within a clamped budget (default 2600 characters, minimum 300,
  maximum 8000).
- **Fetch and extraction:** URL normalization adds `https://` when no scheme is
  present and strips fragments. Fetch cache key is `fetch:{normalized_url}`;
  entries are written only when text was extracted and use
  `Settings.cache_ttl_s`. Fetch enforces http/https only, default ports only,
  no URL credentials, at most five redirects, a 2 MB streamed body cap, allowed
  text/HTML/XML content types, and a 20,000-character HTML fallback extractor.
- **SSRF controls:** Every redirect hop resolves DNS and requires all addresses
  to be globally routable. IPv4-mapped, 6to4, Teredo, and NAT64 forms are
  unwrapped and rechecked; local-use NAT64 is rejected. Each hop uses a fresh
  `httpx.AsyncClient` with `trust_env=False`, `follow_redirects=False`, a
  pinned IP connection, the original `Host` header, and TLS SNI.
- **Run-scoped retrieval limits:** In adaptive mode, a `ContextVar`-activated
  `RetrievalLimits` instance is shared by a run's tool calls and isolated from
  concurrent runs. It enforces global unique-source, fetch, and per-domain caps,
  canonicalizes URLs (lowercase host, drop `www.`/fragment/trailing slash,
  preserve query), deduplicates URL and content hashes, reserves in-flight
  fetches before network access, and returns readable `ERROR:` text for blocked
  fetches while recording counters (`fetches`, `unique_sources`,
  `duplicate_urls`, `duplicate_content`, `blocked_fetches`, `limit_hit`). The
  limiter is unlimited outside an activated run.
- **Tool safety:** Tool schemas come from typed functions and Pydantic
  validation. Tool failures return model-readable `ERROR:` text. Every tool call
  is bounded by the agent's 60-second `tool_timeout` and output truncation limit
  (2800 characters in sub-agents).
- **Redaction:** Central length-preserving masking covers registered secrets,
  provider-like environment values, authorization headers and schemes, URL
  credentials, sensitive query parameters, and common token prefixes. Output
  paths include logs, errors, tool results, verification reasons, traces, SSE
  frames, browser payloads, and evaluation artifacts.
- **Prompt injection:** Fetched page text is still supplied to tool-using and
  extractor models. There is no instruction/data separation or content
  sanitization beyond text extraction.

## Web security and lifecycle

- Authentication uses a bearer token from `RA_WEB_TOKEN` with constant-time
  comparison. An unset token disables `POST /api/research` with `503`.
- Rate limiting is an in-process sliding window per `request.client.host`
  (default 5 requests per 60 seconds). Exceeding it returns `429` with
  `Retry-After`.
- Concurrency is limited by an in-process gate (default 2 runs); exceeding it
  returns `429` with `Retry-After`.
- Per-run caps use `RunBudget` (`RA_WEB_MAX_TOKENS` default 200,000 and
  `RA_WEB_MAX_COST_USD` default 1.0). Budgets are checked before and after each
  traced model call and before tool execution. Adaptive-mode token and cost caps
  reuse these global limits alongside the loop's own round/retrieval limits.
- Adaptive streams additionally emit optional `round`, `coverage`, `follow_up`,
  and `stop` events immediately after their corresponding `span` event. Events
  are derived from redacted span attributes, schema-validated, bounded, and
  skipped if malformed; older clients ignore unknown event types. Partial
  adaptive reports carry a warning and a visible "Research incomplete" markdown
  note before References, and the web UI surfaces the stopped reason and
  coverage state.
- `RA_WEB_TIMEOUT` defaults to 360 seconds with a 30-second minimum. Timeout
  cancels the runner and returns an error event containing the partial trace.
- Run state is in-memory only. There is no durable job store, history API,
  resume endpoint, or cross-process coordination.
- `web/render.py` escapes HTML before applying its markdown subset and maps
  citations to stored passage spans.

## Configuration notes

Precedence: real environment variables override `.env` values. `Settings.from_env`
reads generation settings; `web.security.load_web_security` reads web limits;
`web.server._env_timeout` reads the run timeout. Invalid numeric values raise
`ValueError` naming the variable. Provider names are validated when
`create_client` builds the adapter.

Documented behavior worth keeping in mind:

- `RA_TEMPERATURE` and `RA_MAX_TOKENS` are stored in `Settings`, while pipeline
  stages use their own fixed defaults (planner/sub-agent 0.2, judge 0.0, writer
  0.3; output caps defined per stage).
- `RA_TIMEOUT` controls retrieval only; LLM adapter HTTP timeouts are fixed at
  120 seconds for OpenAI-compatible providers and 180 seconds for Ollama.
- Search cache TTL is fixed at 3600 seconds in current tool wiring, independent
  of `RA_CACHE_TTL`.
- `RA_THINK` toggles the Ollama `think` request field; it does not enable token
  streaming.
- Adaptive research settings: `RA_ADAPTIVE_RESEARCH_ENABLED` (default false),
  `RA_RESEARCH_MAX_ROUNDS` (default 2),
  `RA_RESEARCH_MAX_FOLLOWUP_TASKS_PER_ROUND` (default 3, hard cap 5),
  `RA_RESEARCH_MAX_SOURCES` (default 30), `RA_RESEARCH_MAX_FETCHES` (default
  40), `RA_RESEARCH_MAX_PER_DOMAIN` (default 5), and
  `RA_RESEARCH_TIME_BUDGET_S` (default 0, meaning no separate loop deadline;
  the web run timeout still applies). `Settings`, eval pipeline construction,
  web pipeline construction, and `/api/config` share these fields.

## Known constraints and open work

1. **Unbounded `Retry-After`:** `llm/transport.py` honors provider `Retry-After`
   values without a cap, and there is no total per-call deadline. A provider can
   stall a run longer than intended.
2. **Silent conflict-scan degradation:** `ClaimVerifier.find_conflicts` catches
   failures and returns no conflicts and no usage. A failed scan is
   indistinguishable from a successful scan with no conflicts.
3. **No durable run lifecycle:** Web timeouts leave only the streamed partial
   trace; runs cannot be resumed, queried from history, or coordinated across
   processes.
4. **Single search provider:** DuckDuckGo scraping is IP-rate-limited and has no
   fallback provider. Missing keys for other providers do not activate anything.
5. **Prompt-injection exposure:** Fetched text reaches tool-using and extractor
   models without instruction/data separation.
6. **Offline-only test suite:** Provider authentication, rate limits, live
   search, and provider-specific tool behavior are not covered in CI. Local
   verification covers Python 3.14, while CI tests Python 3.11 and 3.12.
7. **No dependency lock:** `pyproject.toml` uses version ranges; exact local
   versions are not pinned for CI.
8. **CI scope:** CI runs Ruff and pytest; it does not run `node --check` or
   `evals.run --dry-run`.
9. **Limited-evidence policy:** The writer removes uncited paragraphs after a
   failed repair and downgrades unresolved multi-source findings to warnings,
   while the quality gate may still block under-evidenced reports. This behavior
   is intentional and covered by tests.
10. **Adaptive mode is offline-tested only:** Adaptive research defaults off and
    has unit/integration coverage with fake providers, but no live evaluation,
    provider-switch run, or ablation baseline has been recorded yet. Enabling it
    in production should wait for those measurements.
