# Current State — Deep Research Agent

_Phase 0 repository audit. This document describes the checked-out system as-is; it is not a design proposal._

## Snapshot

| Item | Value |
| --- | --- |
| Branch | `main` |
| Commit | `df04dd604097cbd47ea633aab11db4e50b9afdee` (`df04dd6`, 2026-12-24) |
| Working tree at audit start | Clean except untracked `DEEP_RESEARCH_AGENT_PRODUCTION_ROADMAP.md` |
| Application changes in Phase 0 | None |
| Local runtime | Windows, CPython 3.14.1, Node 24.11.0 |
| CI runtime | Ubuntu, Python 3.11 and 3.12 |
| Package entry points | `research_agent`, `web`, `evals`, `examples` (package data: `evals/dataset.jsonl`) |
| Dependency policy | Version ranges in `pyproject.toml` / `requirements*.txt`; no lock file |

The project is a provider-agnostic, single-pass research agent. One question becomes a plan, a parallel set of tool-using sub-agents, a provenance-checked evidence store, LLM claim verification, a citation-gated markdown report, and a publication quality assessment. The FastAPI layer streams a run over SSE; the eval harness records metrics, provenance, and artifacts.

## Architecture at a glance

```text
Browser (plain HTML/CSS/JS)
  └─ POST /api/research (Bearer token, rate limit, concurrency gate, timeout)
       └─ web.events.stream_run
            └─ ResearchPipeline.run
                 ├─ 1. plan       Planner -> Plan (3-5 sub-questions)
                 ├─ 2. research   ResearchOrchestrator -> parallel SubAgents
                 │                   └─ Agent ReAct loop -> read_source tool
                 │                        └─ DuckDuckGo search -> cached HTTP fetch
                 │                             -> trafilatura extraction
                 │                   └─ extractor call -> structured findings
                 ├─ 3. evidence   EvidenceStore -> quote/offset lookup + dedupe
                 ├─ 4. verify     ClaimVerifier -> support verdicts + conflict scan
                 ├─ 5. write      ReportWriter -> citation checks -> repair/cleanup
                 └─ 6. quality    assess_quality -> publish or reject/label limited
            └─ SSE: start / span / report / error / done (+ keep-alive)
                 └─ web.payload.build_payload -> HTML, sources, spans, trace, cost

CLI / evals
  python -m evals.run -> same ResearchPipeline -> per-question artifacts + summary
  python -m examples.stepN_* -> stage demos and live-provider examples
```

## Entry points and real call graph

### 1. Web server

- `python -m web.server` (or `uvicorn web.server:app`) starts `web.server:app`.
- `web.server.create_app` builds `WebSecurityConfig` and timeout settings. The owned pipeline is constructed lazily in the FastAPI lifespan with `build_pipeline`: one generation client, one optional judge client, and `make_subagent_tools(settings)` (only `read_source`).
- Endpoints:
  - `GET /` serves `web/static/index.html`.
  - `GET /api/config` returns provider, model, judge model, timeout, rate limit, concurrency, token cap, and cost cap.
  - `GET /api/health` and `GET /health` return `{"status": "ok"}` only; they do not test the LLM provider, cache, or outbound network.
  - `POST /api/research` validates access and starts an SSE stream.
- Request order in `POST /api/research`: per-client rate limit -> token presence check (503 if unset) -> bearer token match (401) -> question whitespace normalization and length check (8-500 chars; request model itself allows up to 2000) -> global concurrency gate (429) -> `stream_run`.
- `web.events.stream_run` creates a `Tracer` with a queue listener, starts `pipeline.run` in a task, and emits SSE frames. A wall-clock timeout raises an SSE error with the partial trace and cancels the runner. Idle waits emit `: keep-alive` comment frames. The concurrency release is idempotent and is called from stream cleanup and a background task.
- `web.payload.build_payload` converts a finished `PipelineResult` into the browser payload: rendered HTML, markdown, cited sources and passages with character spans, quality assessment, conflicts, verdict counts, usage/timings, trace summary, cost, unpriced-model list, and run metadata.
- `web.render` escapes model text before formatting a small markdown subset and turns citations into buttons.

### 2. Evaluation CLI

- `python -m evals.run` loads `evals/dataset.jsonl` (30 questions, 8 categories), selects items (default first 3; `--all`, `--sample`, `--category`, `--id`), and either:
  - `--dry-run`: prints selected questions with no network or model calls;
  - `--preflight`: makes one tiny live call to the generation model and, if different, the judge model (not run in Phase 0);
  - normal mode: builds `ResearchPipeline`, runs each item with a per-question `asyncio.wait_for` timeout (default 300 s), writes each item immediately, and may stop early on provider-unavailable failures.
- `evals.harness.run_item` catches a question timeout and returns a failed `PipelineResult` containing the partial trace. Per-item artifacts are `report.md`, `evidence.json`, optional `conflicts.json`, `plan.json`, `record.json`, `trace.json`, and `trace.html`.
- Run-level artifacts are `summary.json`, `summary.md`, and a manifest from `evals.manifest` containing repository commit/dirty state, dataset hash, settings snapshot (API key presence only), package versions, and execution options.
- Supporting CLIs: `evals.recompute`, `evals.rejudge`, `evals.compare`, and `evals.ablation_stats`. Published historical artifacts live under `evals/baseline-30/`, `evals/fixes-6/`, and `evals/runs/`.

### 3. Pipeline stages

| Stage | Code | Behavior |
| --- | --- | --- |
| Plan | `planning.Planner.plan` | Prompt asks for 3-5 searchable sub-questions. Plain-mode call (not provider JSON mode), tolerant JSON extraction, Pydantic validation, one repair attempt with validator feedback; doubles token budget after truncation. The `single_agent` ablation bypasses the planner and constructs one sub-question. |
| Research | `subagent.ResearchOrchestrator.run`, `SubAgent.run` | Semaphore-bounded parallel sub-agents (`concurrency=2` by default). Each sub-agent is two phases: (1) `Agent` loop with only `read_source`, `max_steps=5` in the pipeline (3 in eval), tool timeout 60 s, repeated-call detection, `grace_answer=False`; (2) a separate extractor call converts notes/source text into structured findings via `structured.complete_json`. Sources and titles are collected from tool output; output text is bounded. |
| Evidence | `evidence.EvidenceStore` | Registers fetched source text, dedupes exact quotes and near-duplicate claims per URL, locates each quote deterministically (`exact`, `normalized`, or `fragments`), and tags quotes found only in full page text as `outside_window` (not citable). Verified quotes are those located in the text the agent read. |
| Verify | `verify.verify_store`, `ClaimVerifier` | For each verified quote, a judge call receives claim, quote, source host, and deterministic authority tier, and returns `supported`, `partial`, `unsupported`, or `contradicted`. Judge failures are retried serially once; still-failed items become `unjudged` and are not citable. A single conflict call scans up to 24 claims for incompatible pairs. `apply_verification` writes support and trust back to the store. `verify=False` skips judging and leaves evidence `unchecked` but citable. |
| Write | `writer.ReportWriter.write` | The writer sees only citable evidence ids, a brief, gaps, conflicts, and uncovered sub-questions. It must emit a title, Summary and Limitations sections, at least two content sections, and citations. Deterministic `check_draft` checks unknown ids, no citations, raw URLs, headings, uncited paragraphs, and multi-source rules. One repair attempt with the exact problem list. After repair, remaining uncited paragraphs are removed deterministically; unresolved `multi_source_required` findings are downgraded to warnings. Remaining hard errors block publication. References and an evidence appendix with character offsets are generated from the store. |
| Quality | `quality.assess_quality` | Hard failures block publication: fewer than 2 cited sources, fewer than 3 cited claims, fewer than 3 citable claims, or less than 50% sub-question coverage. Soft findings set status to `limited` and add a note to markdown/payload: partial or low-confidence citations, flagged conflicts, unresolved multi-source warnings, removed paragraphs, aggregator-only sources, uncovered sub-questions. |
| Result | `PipelineResult`, `web.payload`, `evals.harness` | Stage exceptions are recorded in `stage_errors`/`error` rather than escaping the pipeline. Usage, timings, trace, verification, quality, report, plan, and store travel with the result. |

### Citation and provenance invariants

- Evidence is keyed by a hash of URL plus normalized quote prefix; records carry claim, quote, URL, title, sub-questions, confidence, match type, character span, support verdict/reason, and trust tier.
- `EvidenceStore.citable()` requires the quote to be verified **and** support not in `unsupported`, `contradicted`, or `unjudged`; `partial`, `supported`, and standalone `unchecked` evidence can be citable.
- The writer never receives URLs or page text that it can copy into prose. Citation ids must resolve to stored records; references and appendix are generated from stored data.
- `renumber` maps evidence ids to source numbers; `web.payload` reuses the same function and re-locates a span if stored offsets no longer match the source text.
- The quality gate can convert a report into `insufficient` (hard failure) or explicitly `limited` (soft notes); it is not merely advisory in markdown.

## Module inventory

| Path | Responsibility |
| --- | --- |
| `research_agent/config.py` | `.env` loader, `Settings`, provider defaults, API-key resolution, safe summary. |
| `research_agent/llm/base.py` | Provider-neutral message, tool call, usage, response, error, and client types. |
| `research_agent/llm/transport.py` | Shared HTTP POST, transient-status classification, retry/backoff, provider error wrapping. |
| `research_agent/llm/ollama.py` | Raw HTTP Ollama `/api/chat` adapter. |
| `research_agent/llm/openai_compat.py` | OpenAI-compatible adapter used for Groq, OpenAI, and OpenRouter. |
| `research_agent/llm/__init__.py` | Adapter factory (`create_client`) and public LLM exports. |
| `research_agent/pricing.py` | Price table, env overrides, unpriced-model handling, `RunBudget`. |
| `research_agent/structured.py` | JSON fence/candidate extraction and plain -> strict -> JSON-mode fallback ladder with accumulated usage. |
| `research_agent/planning.py` | Planner prompt, `Plan`/`SubQuestion` schemas, repair loop. |
| `research_agent/agent.py` | General ReAct tool loop with step cap, loop detection, per-tool timeout, output truncation, grace answer. |
| `research_agent/subagent.py` | Two-phase sub-agent, structured finding extraction, concurrent orchestrator. |
| `research_agent/tools/registry.py` | Derives tool schemas from typed functions/docstrings, Pydantic argument validation, safe error text. |
| `research_agent/tools/web.py` | `web_search`, `fetch_page`, `read_source`, relevant-window selection, authority-ranked fetch fallback; sub-agents get only `read_source`. |
| `research_agent/tools/builtin.py` | Restricted calculator and a stub demo `search` corpus (examples/demo only). |
| `research_agent/retrieval/search.py` | `SearchBackend` protocol, DuckDuckGo backend (sync `ddgs` via thread), `CachedSearch`. |
| `research_agent/retrieval/fetch.py` | SSRF guard, DNS pinning, redirect/port/content-type/size controls, trafilatura extraction with fallback. |
| `research_agent/retrieval/cache.py` | SQLite TTL cache and `NullCache` ablation backend. |
| `research_agent/evidence.py` | Quote location, evidence records, store dedupe/merge, save/load, citable gate. |
| `research_agent/verify.py` | Support judge and conflict scan, error retry, trust assignment. |
| `research_agent/writer.py` | Writer prompt, brief, citation checks, repair/cleanup, references/appendix, report model. |
| `research_agent/quality.py` | Publication hard/soft gate and markdown quality note. |
| `research_agent/authority.py` | Deterministic primary/community/aggregator/unknown tiers and search ranking. |
| `research_agent/pipeline.py` | Stage orchestration, budget/trace wiring, quality integration, failure capture. |
| `research_agent/tracing.py` | Context-local span tree, listeners, usage/cost aggregation, JSON/HTML trace rendering, wrapping LLM client, budget checks after calls. |
| `web/server.py` | FastAPI app, lifespan pipeline, endpoints, auth/limits, SSE response. |
| `web/events.py` | Tracer listener to SSE bridge, timeout/cancellation, keep-alive. |
| `web/security.py` | Env security config, bearer parsing/constant-time compare, sliding-window rate limiter, concurrency gate. |
| `web/payload.py`, `web/render.py` | Browser payload and safe markdown-to-HTML renderer. |
| `web/static/` | `index.html`, `app.js`, `styles.css` — plain browser client. |
| `evals/dataset.py` | JSONL dataset schema and category counts. |
| `evals/run.py`, `evals/harness.py` | Eval CLI, selection, pipeline construction, per-item execution/artifact writing. |
| `evals/metrics.py`, `evals/compare.py`, `evals/ablation_stats.py` | Metrics, bootstrap intervals, failure taxonomy, summary comparison, paired ablation statistics. |
| `evals/rejudge.py`, `evals/recompute.py` | Offline re-judging with quota-aware selection and summary recomputation. |
| `evals/manifest.py` | Provenance snapshot without recording secret values. |
| `tests/` | 23 offline pytest modules using scripted fakes (288 tests; no API key/network required). |
| `examples/` | `step1`-`step11` scripts demonstrating chat, tools, retrieval, planning, sub-agents, evidence, writer, verify, and tracing; several require a live provider. |

## LLM provider capabilities (actual code)

| Capability | Ollama (`provider="ollama"`) | OpenAI-compatible (`groq`, `openai`, `openrouter`, `gemini`) |
| --- | --- | --- |
| Chat | Yes, `POST /api/chat`, non-streaming (`stream: false`). | Yes, `POST /chat/completions`, non-streaming (`stream: false`). |
| Tool calls | Yes; arguments normalized to dict; Ollama calls without ids get generated ids. | Yes; `tools` + `tool_choice: auto`; JSON-string arguments parsed to dict; malformed arguments raise `LLMError`. |
| Structured output / JSON mode | `format: "json"` when requested. Planner uses plain mode with validation; extractor/judge use `complete_json` ladder. | `response_format: {"type": "json_object"}` when requested, same ladder. |
| Streaming to caller | Not implemented in the adapter; Ollama `think` is a request flag, not token streaming. | Not implemented. |
| Usage reporting | `prompt_eval_count`, `eval_count` -> `Usage`; cost 0. | `prompt_tokens`, `completion_tokens`, `total_tokens` -> `Usage`; adapter initializes cost 0 and tracer applies price table. |
| Reasoning hint | Ignored; `RA_THINK` toggles Ollama's `think` field. | Sent as `reasoning.effort` for OpenRouter or top-level `reasoning_effort` for model families starting `o1`/`o3`/`o4`/`gpt-5` or containing `gpt-oss`. |
| Timeout | 180 s per HTTP call. | 120 s per HTTP call. |
| Retry policy | `max_retries=2`; shared `post_json`. | `max_retries=2`; shared `post_json`. |
| Cancellation | Async httpx task cancellation; no provider-side cancel API or durable resume. | Same. |
| Error behavior | Non-retryable 4xx and provider `error` payloads raise `PermanentLLMError`; retryable statuses retry. | Same. Provider bodies are embedded in exception text. |

Shared retry details in `llm/transport.py`:

- Retryable HTTP statuses: `408, 409, 425, 429, 500, 502, 503, 504` and `httpx.TransportError` (connection/timeout errors).
- Delays use exponential backoff with jitter, capped at 20 s plus jitter, **except** a numeric `Retry-After` is honored verbatim with no upper bound.
- Other 4xx statuses and 2xx payloads with `error` are permanent. Exceptions include up to 300/500 characters of provider response text.
- `structured.complete_json` tries plain JSON parsing, plain with a stricter instruction, then provider JSON mode, accumulating usage across attempts. Exceptions from provider calls are recorded and the next rung runs.

Configured providers are `ollama`, `groq`, `openai`, `openrouter`, and `gemini`. Gemini uses Google's OpenAI-compatible endpoint via the shared `OpenAICompatClient`, with default model `gemini-3.5-flash-lite` and `GEMINI_API_KEY`; Tavily, Firecrawl, and Exa keys may exist in a local `.env` but no adapters read them yet. Search is only DuckDuckGo.

Pricing in `research_agent/pricing.py`: Ollama, Groq, and Gemini are treated as `$0` (free-tier assumption), OpenRouter has entries for two `gpt-oss` models, OpenAI has example entries for `gpt-4o-mini` and `gpt-4o`. Unknown models return `None`; the tracer records them as unpriced rather than free, and a configured cost cap fails closed when a model is unpriced. `RA_PRICE_INPUT` and `RA_PRICE_OUTPUT` override the table only when both are valid numbers.

## Retrieval, fetch, cache, and SSRF controls

### Search

- Interface: `SearchBackend` protocol with async `search(query, max_results)`.
- Only implementation in application wiring: `DuckDuckGoBackend`, using synchronous `ddgs` in `asyncio.to_thread`, timeout from `RA_TIMEOUT` (default 20 s), one retry, raises `SearchError` on failure. Rows without an absolute `http(s)` URL (such as DuckDuckGo's internal relative `/go/v1/...` links) are dropped before fetching.
- `CachedSearch` adds an async cache key: `search:{backend.name}:{max_results}:{query.strip().lower()}`. Its constructor defaults `ttl_s=3600`, and the tool factories do not pass `settings.cache_ttl_s`, so search results use a fixed 3600 s TTL. Empty result lists are not cached, and stale cached entries with non-`http(s)` URLs are refreshed.
- `read_source` asks for 5 results, orders them by deterministic authority tier (primary/community before unknown/aggregator), tries up to five fetches, and returns the first extracted page window. `web_search` and `fetch_page` exist for top-level/demo agents but sub-agents only receive `read_source`.
- `relevant_window` keeps the page head plus keyword-overlapping paragraphs up to a clamped budget (default 2600 chars, min 300, max 8000).

### Fetch and extraction

- URL normalization adds `https://` when no scheme is present and strips the fragment.
- Fetch cache key: `fetch:{normalized_url}`. Fetched documents with non-empty text are stored; default TTL comes from the cache instance (`settings.cache_ttl_s`, default 86,400 s).
- Limits/controls in `retrieval/fetch.py`:
  - Only `http`/`https`; no credentials in URL; no control/whitespace characters in host; only default ports 80/443.
  - Resolves host and rejects any non-global IP; pins the connection to the validated IP while preserving the logical Host header and TLS SNI.
  - Re-validates and re-pins on every redirect (maximum 5 redirects); redirects are not followed automatically.
  - `trust_env=False` so environment proxies do not re-resolve the hostname; `follow_redirects=False`.
  - Streams response bytes and stops at `2,000,000` bytes, setting `truncated` (keeps the prefix, does not download the rest).
  - Allowed content types: `text/html`, `application/xhtml+xml`, `text/plain`, `text/xml`, `application/xml`; HTTP >=400 is an error.
  - Extraction uses trafilatura metadata/text, then an HTMLParser fallback capped at 20,000 chars; no readable text is an error.
- Cache implementation: SQLite table `kv(key_hash, value JSON, expires_at)` with WAL mode, SHA-256 hashed keys, async wrappers via `asyncio.to_thread`, and a `NullCache` with the same interface for `--no-cache` ablations.

### Network/tool safety

- Tool schemas are derived from typed tool functions and validated by Pydantic; validation failures become model-readable `ERROR:` text, not crashes.
- Every tool call is bounded by `Agent.tool_timeout` (60 s) and output truncation (`max_tool_result_chars`, 2800 chars for sub-agents).
- SSRF protection is applied at fetch time, including redirect hops. There is no content sanitization against prompt injection beyond extraction; fetched page text is still passed to the model.

## Web security and lifecycle

- Authentication: bearer token from `RA_WEB_TOKEN`; constant-time comparison; unset token disables `POST /api/research` with 503 (fail closed).
- Rate limiting: in-process sliding window per `request.client.host` (5 requests / 60 s by default); client IP is not derived from proxy headers. Exceeding returns 429 with `Retry-After`.
- Concurrency: in-process gate (2 runs by default); exceeding returns 429 with `Retry-After`.
- Per-run caps: `RA_WEB_MAX_TOKENS` (default 200,000) and `RA_WEB_MAX_COST_USD` (default 1.0), enforced by `RunBudget` before and after every traced model call; unpriced models are refused when a cost cap is set.
- Timeout: `RA_WEB_TIMEOUT` (default 360 s, minimum 30 s). Timeout cancels the runner and returns an error event with a partial trace.
- State: runs are in-memory only. There is no durable job store, run history API, resume endpoint, or cross-process coordination. `/api/health` is process liveness only.
- Output safety: `web/render.py` escapes HTML before applying its limited markdown formatter; citation buttons map to payload passages and stored spans.

## Configuration: variables, defaults, validation, precedence

Precedence: real environment variables win over `.env` (`load_dotenv` only sets keys not already in the environment). `Settings.from_env()` reads generation settings; `web.security.load_web_security()` reads web limits; `web.server._env_timeout()` reads the web timeout. Invalid numeric web settings raise `ValueError` at load time. `RA_WEB_TIMEOUT` is coerced to at least 30 s. The provider name is not validated before `create_client`, which raises for unknown providers.

| Variable | Default | Actual role |
| --- | --- | --- |
| `RA_PROVIDER` | `ollama` in code; `.env.example` sets `groq` | `ollama`, `groq`, `openai`, `openrouter`, or `gemini`. |
| `RA_MODEL` | per provider (`qwen3.5:4b`, `openai/gpt-oss-120b`, `gpt-4.1-mini`, `openai/gpt-oss-20b`, `gemini-3.5-flash-lite`) | Generation model. |
| `RA_JUDGE_MODEL` | per provider (`openai/gpt-oss-20b` for Groq/OpenRouter, `gpt-4.1-nano` for OpenAI, `gemini-3.5-flash-lite` for Gemini, empty for Ollama) | Judge model; empty or equal to main model means use main model. |
| `RA_BASE_URL` | per provider default URL | Overrides adapter base URL. |
| `RA_API_KEY` | none | Explicit key for any hosted provider; takes precedence over provider-specific keys. |
| `GROQ_API_KEY`, `OPENAI_API_KEY`, `OPENROUTER_API_KEY`, `GEMINI_API_KEY` | none | Provider-specific keys; lowercase aliases are also accepted in code. |
| `RA_TEMPERATURE` | `0.2` | Stored in `Settings`; pipeline stages use their own fixed temperatures (planner/sub-agent 0.2, judge 0.0, writer 0.3). |
| `RA_MAX_TOKENS` | unset | Stored in `Settings`; pipeline stages use their own caps (planner 1200, sub-agent 700/outputs, extractor 1200, judge 400, writer 1800 with growth). |
| `RA_THINK` | `false` | Passed as Ollama `think` request field; not token streaming. |
| `RA_NUM_CTX` | `8192` | Passed as Ollama `options.num_ctx`. |
| `RA_CACHE_PATH` | `cache/agent.sqlite3` | SQLite cache path (`Cache(settings.cache_path)`). |
| `RA_CACHE_TTL` | `86400` | Cache TTL for fetches and default cache; search cache is fixed at 3600 s in current wiring. |
| `RA_TIMEOUT` | `20` | Retrieval timeout for DuckDuckGo and page fetch; LLM HTTP timeouts remain hard-coded (120 s OpenAI-compatible, 180 s Ollama). |
| `RA_WEB_TIMEOUT` | `360` | Web run wall-clock timeout; minimum 30 s. |
| `RA_WEB_TOKEN` | none (required) | Bearer token; unset disables research runs with 503. |
| `RA_WEB_RATE_LIMIT` | `5` | Requests per client per window; positive integer. |
| `RA_WEB_RATE_WINDOW_S` | `60` | Sliding-window seconds; positive float. |
| `RA_WEB_MAX_CONCURRENCY` | `2` | Global concurrent web runs; positive integer. |
| `RA_WEB_MAX_TOKENS` | `200000` | Per-run token cap; positive integer. |
| `RA_WEB_MAX_COST_USD` | `1.0` | Per-run cost cap; positive float; unpriced models fail closed. |
| `RA_PRICE_INPUT`, `RA_PRICE_OUTPUT` | unset | USD per 1M tokens; both required to override the price table; invalid values are silently ignored as an override. |

`.env` is gitignored and untracked. Local `.env` may contain provider keys not used by any current adapter; never print or commit its values.

## Existing roadmap overlap (do not duplicate)

| Production roadmap area | Already present in this checkout | Still missing / partial |
| --- | --- | --- |
| Phase 1 contracts/tests | Pydantic schemas, 288 offline tests, citation/verification/retrieval/SSRF/security tests, typed tool schemas. | Contract/schema versioning, broader fault-injection matrix, explicit reconciliation of citation fail-closed wording. |
| Phase 2 adaptive loop | Single-pass planner and parallel sub-agent execution. | Adaptive follow-up, coverage-driven querying, stopping policy, typed research state/iteration loop. |
| Phase 3 retrieval providers | `SearchBackend` abstraction, cached search, DuckDuckGo, authority tiers. | Optional API providers, provider failover, query planning/ranking upgrades, academic discovery. |
| Phase 4 fetch/documents | DNS-pinned SSRF guard, redirect and size limits, content-type filtering, extractor fallback, SQLite cache. | PDF/document support, richer normalization, additional security tests, source canonicalization. |
| Phase 5 evidence/verification | Quote spans, dedupe, support judge, conflict scan, trust tiers, writer citation closure, quality gate, targeted rejudge. | Source independence modeling, richer verification conflict reporting, reconciliation of soft policies. |
| Phase 6 providers/routing | Ollama + OpenAI-compatible adapters, Gemini through the OpenAI-compatible adapter, judge-model routing, structured-output ladder, pricing/budget. | Native Gemini SDK adapter, role-based routing beyond main/judge, streaming, provider capability metadata. |
| Phase 7 reliability/lifecycle | Retries/backoff, tool timeout, web/eval timeouts, RunBudget, partial traces. | Capped Retry-After, durable run state/resume, total LLM call deadlines, idempotent job lifecycle, backpressure. |
| Phase 8 security/privacy | SSRF pinning, auth fail-closed, rate/concurrency limits, safe HTML rendering, key presence masking. | Error-body/secret redaction, prompt-injection defenses, broader application hardening, security scans. |
| Phase 9 observability | Span tree, JSON/HTML traces, SSE partial traces, cost/unpriced reporting, eval manifest. | Provider readiness checks, operational metrics/logging, run inspection endpoints, diagnostics beyond process liveness. |
| Phase 10 evaluation | 30-question dataset, baseline artifacts, repair set, metrics/bootstrap CIs, rejudge/recompute/compare/ablation tooling. | Larger/expanded dataset, fresh control run at current commit, broader metric/quality-program work. |
| Phase 11 API/frontend/UX | FastAPI SSE endpoint, bearer/rate/concurrency controls, plain JS UI, source highlight, conflict/quality display. | Durable jobs/history, richer error states, API versioning, larger UX hardening. |
| Phase 12 deployment/CI | GitHub Actions matrix testing on Python 3.11/3.12. | JS syntax check, type/secret/dependency checks, deployment packaging, operational readiness. |
| Phase 13 docs/DX | README, evals docs, trace docs, examples, old build roadmap. | Production docs alignment, release checklist, config/doc reconciliation. |

## Risks, gaps, and doc/code mismatches

### Reliability risks

1. **Unbounded `Retry-After`** in `llm/transport.py` can sleep far longer than intended; combined with fixed 120/180 s HTTP timeouts and no total-call deadline, a run can stall inside a provider call. This is the leading suspect for the earlier live-run stalls recorded in `docs/quality/baseline.md`.
2. **Provider error bodies are included in exceptions** (up to 300/500 chars). They flow into traces, SSE errors, logs, and eval records; there is no redaction/secret-filtering layer yet.
3. **Conflict scan failure is silent**: `ClaimVerifier.find_conflicts` catches all exceptions and returns `([], Usage())`, which is indistinguishable from a successful scan finding no conflicts and also drops failure usage. The report then reports zero conflicts without an “unscanned” status.
4. **No run lifecycle beyond the process**: web timeout cancellation loses the in-memory result except for the SSE partial trace; there is no resume endpoint, durable queue, or run history.
5. **Single search provider**: DuckDuckGo scraping is synchronous in a worker thread, IP-rate-limited, and has no fallback if `ddgs` breaks or blocks. Missing keys for other providers do not activate capabilities.
6. **Prompt-injection surface**: fetched page text is passed to tool-using and extractor models. SSRF blocks internal network access, but there is no instruction/data separation or page-content filtering beyond extraction.
7. **Runtime/CI mismatch**: local verification uses Python 3.14.1 and Node 24.11.0; CI tests only Python 3.11/3.12 and does not invoke Node or a JS test suite.
8. **No dependency lock**: `pyproject.toml` uses lower bounds only; the exact green baseline in `docs/quality/baseline.md` is not enforced in CI.
9. **No live-provider coverage in tests**: all 288 tests use fakes/offline behavior; provider auth, rate limits, JSON-mode stalls, streaming/cancellation, and real search failures are untested in CI.
10. **Writer/roadmap policy tension**: the new production roadmap calls for critical citation/paragraph validation to fail closed, while the current writer intentionally removes uncited paragraphs after a failed repair and downgrades unresolved `multi_source_required` to warnings; the quality gate labels limited evidence. Do not revert `df04dd6` behavior without an explicit decision.

### Documentation/code mismatches

- `README.md` says `.env.example` documents the same settings as the config table, but `.env.example` omits `OPENAI_API_KEY` and several `RA_*` settings (`RA_BASE_URL`, `RA_API_KEY`, `RA_THINK`, `RA_NUM_CTX`, `RA_CACHE_PATH`).
- `README.md` documents `OPENAI_API_KEY` but `.env.example` does not list it; `RA_CACHE_PATH` is implemented in `config.py` but absent from the README table.
- `RA_CACHE_TTL` / README says cached pages or searches use the configured TTL; search cache uses a fixed 3600 s default because `CachedSearch` is constructed without `ttl_s`.
- `RA_TIMEOUT` is described as a per-request network timeout; it controls retrieval only, not LLM HTTP calls (forced 120 s / 180 s).
- `RA_THINK` is described as streaming reasoning tokens; the adapters always set `stream: false` and never consume a reasoning stream. It only toggles Ollama's `think` option.
- `RA_TEMPERATURE` and `RA_MAX_TOKENS` are documented as pipeline generation controls; the current pipeline stages use their own fixed temperatures/token budgets, while settings values are mainly recorded/stored and used by a demo.
- `README.md` says the local app requires Python 3.11 or newer; local verification ran on 3.14.1, outside the CI matrix.

### Recommended next actions (not performed in Phase 0)

1. Reconcile the citation/paragraph fail-closed wording with the existing writer policy, or explicitly document the intended limited-evidence policy before Phase 1 contract tests.
2. Add tests around `Retry-After` capping, error redaction, conflict-scan failure disclosure, and total-call deadlines.
3. Run a fresh, explicitly approved live smoke/preflight and small control evaluation at the final Phase 1/control commit; do not treat historical `evals/baseline-30/` numbers as current.
4. Align configuration docs/`.env.example` and decide whether settings temperature/max-tokens or per-stage defaults are authoritative.
5. Keep CI additions (JS check, dependency/secret checks) and provider adapters scoped to their roadmap phases rather than bundling them into Phase 1.

## Phase 0 acceptance check

- [x] Branch, commit, working tree, and untracked roadmap inspected.
- [x] README, old roadmap, pyproject, requirements, `.env.example`, CI, and entry points read.
- [x] Source inventory created.
- [x] Real call graph traced from FastAPI/CLI through all stages and serialization.
- [x] Provider capabilities, retrieval/fetch/cache/SSRF behavior, and environment settings recorded.
- [x] Offline lint, full tests, JS syntax check, and eval dry-run executed; results in `docs/quality/baseline.md`.
- [x] No live/paid API calls and no application behavior changes.
- [x] Baseline contains no secret values or personal paths.
