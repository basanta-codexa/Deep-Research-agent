# Internal Contracts

This document specifies the internal contracts established and verified in
Phases 1 and 2. It describes the checked-out implementation, not a future
design. Code and tests remain the source of truth; update this document when a
contract changes deliberately.

## Configuration

### Settings and environment

`research_agent.config.Settings` is the single runtime configuration object.
Configuration is read at the edge of the program and passed down; modules do not
call `os.getenv` for generation settings.

- Environment source: real environment variables win over `.env`. The local
  `.env` reader supports comments, blank lines, `export KEY=value`, and single or
  double quoted values. Missing `.env` is a no-op.
- Defaults: provider `ollama`, model `qwen3.5:4b`, base URL
  `http://localhost:11434`, temperature `0.2`, no API key, `think=false`,
  `judge_model=""`, `num_ctx=8192`, cache path `cache/agent.sqlite3`, cache TTL
  `86400`, retrieval timeout `20.0`.
- Adaptive research defaults: adaptive mode disabled
  (`RA_ADAPTIVE_RESEARCH_ENABLED=false`), max 2 rounds
  (`RA_RESEARCH_MAX_ROUNDS`), 3 follow-up tasks per round with a hard cap of 5
  (`RA_RESEARCH_MAX_FOLLOWUP_TASKS_PER_ROUND`), 30 unique sources
  (`RA_RESEARCH_MAX_SOURCES`), 40 fetches (`RA_RESEARCH_MAX_FETCHES`), 5
  sources per domain (`RA_RESEARCH_MAX_PER_DOMAIN`), and no separate loop
  deadline (`RA_RESEARCH_TIME_BUDGET_S=0` or unset). Token and cost caps reuse
  the global per-run limits.
- Provider defaults are defined in `PROVIDER_DEFAULTS` for `ollama`, `groq`,
  `openai`, `openrouter`, and `gemini`. `JUDGE_DEFAULTS` supplies the cheaper
  judge model per provider; empty or equal to the main model means reuse the
  main client.
  Unknown provider names fall back to the Ollama defaults in `Settings` and are
  rejected later by `create_client`.
- API keys: `RA_API_KEY` wins over provider-specific `GROQ_API_KEY`,
  `OPENAI_API_KEY`, `OPENROUTER_API_KEY`, and `GEMINI_API_KEY`. Lowercase aliases
  of the provider-specific names are also accepted. Ollama has no key by
  default.
- Numeric parsing: invalid `RA_TEMPERATURE`, `RA_TIMEOUT`, `RA_MAX_TOKENS`,
  `RA_NUM_CTX`, `RA_CACHE_TTL`, or `RA_RESEARCH_*` numeric settings raises
  `ValueError` naming the variable. Empty `RA_MAX_TOKENS` or `0` means unlimited
  (`None`); a zero adaptive time budget means no separate loop deadline.
  `RA_THINK` is true only for `1`, `true`, `yes`, or `on` (case-insensitive);
  other values are false.
- `Settings.judge_settings()` returns the same object when no distinct judge
  model is configured; otherwise it replaces only the model and preserves
  provider, base URL, key, temperature, token cap, and context size.
- Secret handling: `api_key` is excluded from `repr` and registered for
  redaction on construction. `safe_summary()` masks the key and any credentials
  in `base_url`.

### Web configuration and limits

`web.security.load_web_security()` reads `RA_WEB_*` settings and applies safe
defaults:

| Setting | Default | Contract |
| --- | --- | --- |
| `RA_WEB_TOKEN` | none | Required bearer token; unset disables `POST /api/research` with 503. The token is registered for redaction. |
| `RA_WEB_RATE_LIMIT` | `5` | Positive per-client requests per window. |
| `RA_WEB_RATE_WINDOW_S` | `60` | Positive sliding-window length in seconds. |
| `RA_WEB_MAX_CONCURRENCY` | `2` | Positive maximum simultaneous runs. |
| `RA_WEB_MAX_TOKENS` | `200000` | Positive per-run token cap. |
| `RA_WEB_MAX_COST_USD` | `1.0` | Positive per-run cost cap; unpriced models fail closed. |

Invalid or non-positive web limit values raise `ValueError` naming the variable
at load time. `RA_WEB_TIMEOUT` defaults to `360` seconds and is coerced to at
least `30` seconds by the server.

### Pricing and budgets

`research_agent.pricing` is the single price table and budget implementation.

- `lookup(provider, model)` checks `RA_PRICE_INPUT` / `RA_PRICE_OUTPUT` (both
  required, otherwise ignored), then a model-specific entry, then a
  provider-level entry. Ollama, Groq, and Gemini have provider-level `$0`
  entries for free-tier deployments. Unknown pricing returns `None`, never
  `0.0`.
- Unpriced calls remain `cost_usd=0.0` on the call record, carry
  `attributes["priced"] = False`, appear in `unpriced_models`, and force the
  trace total cost to `None` / `n/a`.
- `RunBudget.check(usage, priced=...)` enforces token and cost caps. With a cost
  cap configured, `priced=False` raises `BudgetExceeded` because the cap cannot
  be verified.
- Enforcement is both **pre-flight** and post-call: before a model or tool
  operation, `check_budget` refuses to begin once a cap is already crossed; after
  a model call, the accumulated usage is checked and the crossing call raises
  `BudgetExceeded`. Operations already in flight concurrently when another call
  crosses the cap may finish; every later call is refused before touching the
  provider or tool. Budget crossings are not swallowed by retries because the
  pre-flight check runs again on every logical call.
- Retry loops inside `llm.transport.post_json` are transport retries of one
  logical call and are traced as one LLM span. Pre/post checks apply to that
  logged call; a crossed budget blocks the next logical call or retry attempt at
  the caller.

## LLM clients

### Shared data model

`research_agent/llm/base.py` defines the only message dialect outside the LLM
package: `Message`, `ToolCall`, `Usage`, and `LLMResponse`. Provider wire dicts
do not leave adapters.

- `Message` roles are `system`, `user`, `assistant`, and `tool`; tool results
  carry `tool_call_id` and `tool_name`.
- `ToolCall.arguments` is already-parsed JSON (a dict).
- `ToolCall.extra_content` is opaque provider continuation metadata (for example
  Gemini `thought_signature`). The agent loop carries it untouched; the
  OpenAI-compatible adapter preserves it on tool-call turns so providers that
  require signed tool calls do not fail with HTTP 400.
- `Usage` adds prompt, completion, total tokens, and cost.
- `LLMResponse` carries the assistant `message`, the resolved `model`, `usage`,
  `finish_reason`, `latency_ms`, optional raw payload, and a `truncated` property
  for `length`, `max_tokens`, or `limit`.

### Client interface and adapters

Every adapter implements:

```python
async def chat(
    messages,
    *,
    tools=None,
    temperature=0.2,
    max_tokens=None,
    json_mode=False,
    reasoning_effort=None,
) -> LLMResponse
```

`reasoning_effort` is an optional hint; adapters without support ignore it.
`create_client(settings)` is the only provider-name dispatch point.

- `OllamaClient` talks to raw `/api/chat`, sets `stream: false`, maps `think` and
  `num_ctx` from settings, and normalizes string or dict tool arguments.
- `OpenAICompatClient` talks to `/chat/completions` for Groq, OpenAI,
  OpenRouter, and Gemini, requires an API key, and registers it for redaction.
  `reasoning_effort` uses the nested `reasoning` object for OpenRouter and a
  top-level `reasoning_effort` field for supported OpenAI model families, and is
  omitted for non-reasoning models. Tool-call `extra_content` metadata is parsed
  and echoed back on assistant tool-call turns.
- Error taxonomy: `LLMError` is the base; `TransientLLMError` and
  `PermanentLLMError` classify provider failures. `post_json` retries retryable
  statuses (`408`, `409`, `425`, `429`, `500`, `502`, `503`, `504`) and
  transport errors with backoff; `Retry-After` is honoured when present
  (currently uncapped). Response bodies, malformed JSON, provider error objects,
  transport exception text, and tool-argument parse errors are redacted before
  entering an exception.
- The `TraceLLMClient` wrapper records one span per logical call, applies
  pricing, and runs budget checks around the provider call. It forwards `name`,
  `model`, and `aclose()`.

## Tool calls

`research_agent.tools.registry` derives the JSON schema from the typed Python
function; schemas are never hand-written.

- `@tool` / `Tool.from_function` requires a description or docstring, builds a
  Pydantic validator with `extra="forbid"`, and exposes an OpenAI-style function
  schema from the validator's JSON schema.
- `ToolRegistry.execute` never raises for model mistakes: unknown tools, invalid
  arguments, and tool exceptions become `ERROR: ...` text with credentials
  redacted. Successful results are returned as strings.
- `Agent` runs all tool calls from one model turn concurrently with
  `asyncio.gather`. Each call is checked against the active run budget before
  execution, bounded by `tool_timeout` (default 60 seconds), and truncated to
  `max_tool_result_chars` with a visible truncation marker. A timeout becomes
  readable `ERROR:` feedback and does not cancel sibling calls.
- Cancellation (including task cancellation) propagates as `CancelledError`,
  marks the tool span as an error, and releases resources; `Agent` does not turn
  cancellation into a tool error.
- Web tool output shapes are stable for sub-agent parsing:
  - `web_search` returns ranked blocks with title, URL, and snippet, or
    `ERROR:` / `No results ...` text.
  - `fetch_page` returns `URL:`, `TITLE:`, `CHARS:` headers followed by
    `\n---\n` and page text.
  - `read_source` searches, ranks by source authority, tries up to five results,
    and returns `URL:`, `TITLE:`, `SOURCE_TIER:`, `PAGE_CHARS:` headers followed
    by `\n---\n` and a focus-relevant window. If every result fails it returns
    `ERROR: every result failed to load:` plus redacted per-URL failures.

## Search backends

`research_agent.retrieval.search` keeps search swappable behind two methods:

```python
class SearchBackend(Protocol):
    name: str
    async def search(self, query: str, max_results: int = 5) -> list[SearchResult]: ...
```

- `SearchResult` fields and `to_dict()` / `from_dict()` wire shape are stable:
  `title`, `url`, `snippet`, `rank`. `rank` defaults to `0` when absent.
- `DuckDuckGoBackend` defaults to name `duckduckgo`, timeout `20.0`, retries `1`.
  It runs the synchronous `ddgs` call off the event loop, retries with a short
  sleep, normalizes rows to `SearchResult` with 1-based rank, skips rows without
  an absolute `http(s)` URL (including DuckDuckGo's internal relative
  `/go/v1/...` redirect links), and wraps exhausted failures in `SearchError`.
- `CachedSearch` composes `name = f"{backend.name}+cache"` and caches under
  `search:{backend.name}:{max_results}:{query.strip().lower()}`. The default
  decorator TTL is `3600` seconds; current tool wiring constructs it without an
  override, so `RA_CACHE_TTL` does not change search cache TTL. Empty result
  lists are not cached, and cached entries with non-`http(s)` URLs are treated
  as misses and refreshed.

## Cache

`research_agent.retrieval.cache` is a SQLite key/value cache satisfying
`CacheBackend` (`aget`, `aset`, `stats`).

- Keys are hashed with SHA-256 for storage; values are JSON. Expired entries are
  misses. Async methods move sqlite work to a thread.
- The default TTL is `86400` seconds, overridden per set or by
  `Settings.cache_ttl_s`. `NullCache` has the same shape, never writes, always
  misses, and still counts lookups for ablation evidence.

## Fetched documents

`research_agent.retrieval.fetch` exposes `Document` and `fetch(url, cache=None,
timeout=20.0)`.

### Document shape

`Document` fields are `url`, `final_url`, `title`, `text`, `status`,
`content_type`, `truncated`, `from_cache`, and `elapsed_ms`. `url` is the
normalized requested URL without its fragment; `final_url` is the final logical
URL after redirects. Cache hits return a `Document` with `from_cache=True` and
`elapsed_ms=0.0`.

- Fetch cache key: `fetch:{normalized_url}`; entries are written only when text
  was extracted, with default TTL from the supplied cache (`Settings.cache_ttl_s`
  in tool wiring).
- Limits: http/https only, default ports only, at most 5 redirects, 2 MB streamed
  body cap with truncation, allowed text/HTML/XML content types, and a
  20,000-character cap on the HTML fallback extractor. Raw HTML is extracted with
  trafilatura, falling back to a small `HTMLParser` text extractor.

### SSRF and failure contract

`pin_public_url` validates before every connection and returns a `PinnedTarget`
with the original logical URL, a connect URL rewritten to the validated IP, the
`Host` header, and TLS SNI hostname.

- Schemes other than http/https, URLs with userinfo, missing hosts, control
  characters in hosts, and non-default ports are rejected.
- Hostnames are resolved on every redirect hop; every resolved address must be
  globally routable. Non-public, loopback, private, link-local, carrier-grade
  NAT, documentation, benchmark, multicast, reserved, unspecified, and broadcast
  ranges are rejected.
- IPv4-mapped, 6to4, Teredo, and NAT64 (`64:ff9b::/96`) IPv6 forms are unwrapped
  and rechecked; local-use NAT64 (`64:ff9b:1::/48`) is rejected. IPv6 zone
  identifiers are stripped before validation.
- Each hop uses a fresh `httpx.AsyncClient` with `trust_env=False` and
  `follow_redirects=False`, so environment proxies cannot re-resolve hosts and
  connections are not reused across hosts.
- Redirect loops, too many redirects, missing `Location`, malformed redirect
  URLs, unsupported schemes after redirect, non-text content types, HTTP errors,
  network/transport errors, unreadable pages, and DNS failures all become
  `FetchError`. Constructor-level redaction ensures exception messages and logs
  never contain URL credentials or query secrets. `httpx.InvalidURL` and
  `httpx.HTTPError` are wrapped rather than leaking raw client exceptions.

## Evidence records

`research_agent.evidence` owns quote location, deduplication, provenance, and
citable policy.

### Quote location

`locate_quote(text, quote)` returns `Span(start, end, match)` without clamping
into fabricated ranges.

- Exact match first (`exact`), then normalized matching (`normalized`):
  lowercase, collapsed whitespace, typographic quotes/dashes and non-breaking
  spaces normalized, with offsets mapped back to the original text. Unicode case
  expansion (for example `İ` → `i` + combining dot) maps every emitted character
  back to its source index and stays in bounds.
- Editorial ellipses split the quote into fragments of at least 15 characters;
  each fragment must still match in order, producing a `fragments` span covering
  first through last fragment. Rewritten words fail as `missing`.
- Empty source/quote, absent text, or out-of-range text returns `missing` with
  `None` offsets. Ambiguous duplicate quotes deterministically return the first
  match.

### Stored record

`Evidence` fields are `id`, `claim`, `quote`, `url`, `title`, `sub_questions`,
`confidence`, `span_start`, `span_end`, `match`, `support`, `support_reason`,
`trust`, and `created_at`. `to_dict()` adds the derived `verified` boolean and
redacts secrets.

- IDs are `ev_` plus the first 8 hex characters of a SHA-1 key over URL and the
  normalized first 400 quote characters.
- `register_source` keeps the longest registered text for a URL and the first
  title. `add` strips claim/quote, rejects empty fields, merges exact duplicates
  by URL+quote, and merges near-duplicates by URL with claim token Jaccard
  similarity ≥ 0.85.
- If a quote is not in the registered window, it is checked against
  `full_sources[url]`. A hit there is stored as `outside_window` (offsets into
  the full page, tracked separately, never `verified`).
- Provenance properties: `verified` means match in `exact`, `normalized`, or
  `fragments`; `exists_in_source` means verified or `outside_window`.
- `citable()` requires `verified` provenance **and** support not in
  `{"unsupported", "contradicted", "unjudged"}`. `partial` and `supported` are
  citable; `unchecked` remains citable for standalone stages, while the full
  pipeline always judges before writing.
- `save`/`load` round-trip evidence fields and stats; sources are not persisted,
  so a loaded store can renumber/render but cannot re-verify quotes.

## Verification results

`research_agent.verify` defines:

- `Verdict = Literal["supported", "partial", "unsupported", "contradicted"]`.
- `SupportJudgement(verdict, reason)` (reason capped at 400 chars and redacted).
- `Contradiction(ids, why)`.
- `VerificationReport(judgements, contradictions, errors, usage)` with `counts()`
  zero-filled for all four verdicts.

### Support judging

`ClaimVerifier.judge` prompts with only claim, quote, source domain, and trust
tier, parses strict JSON, and validates the verdict. `verify_items` bounds
concurrency with an `asyncio.Semaphore` (default 4; at least 1). A failing item
is recorded in `report.errors` with a redacted `TypeName: message`; it does not
crash the batch or lose usage from successful items.

`verify_store` judges only `verified_items`; if any errors occur, it retries those
items once with concurrency 1. Items still failing are applied as
`support="unjudged"` by `apply_verification`, removing them from `citable()`.
Deterministic `trust` is assigned from the source domain tier (`primary`,
`community`, `aggregator`, `unknown`).

### Conflict detection

`find_conflicts` sends up to 24 claims in one call and accepts only dict entries
with a list of IDs that resolve to the chosen claims. IDs are stringified,
deduplicated, and groups with fewer than two remaining known IDs are dropped.
Malformed payloads or entries degrade to no conflict; reasons are strings capped
at 300 chars and redacted. A scan failure degrades to `([], Usage())` so a
successful support run is not destroyed; **current limitation:** that result is
not distinguishable from a successful empty scan and failure usage is not
reported. Near-conflicts (different versions/functions/libraries or merely
narrower claims) are explicitly excluded by the conflict prompt and tests.

## Writer and citation policy

`research_agent.writer` never gives the model URLs or page text: the model sees
only citable evidence IDs, claims, quotes/context, source domains, trust tiers,
coverage, gaps, and conflict notes.

- `check_draft(body, allowed, source_by_id=None)` is deterministic and works on
  normalized citation brackets (ASCII, full-width, and look-alike brackets).
  Errors: `unknown_citation`, `no_citations`, `raw_url`, `missing_title`,
  `missing_section` (requires `Summary`, `Limitations`, and at least two content
  sections), `uncited_paragraph` (non-Limitations prose blocks ≥ 40 chars with
  no bracketed ID; fenced code is skipped), and `multi_source_required` for
  important generalized/comparative/controversial/causal sentences backed by
  only one source domain when two domains are available and no explicit hedge or
  attribution is present.
- `ReportWriter.write` requires at least one citable item, otherwise raises
  `WriterError`. Empty or provider-truncated completions get one fresh retry with
  a larger token budget; an empty draft then becomes `empty_draft`.
- Citation failures get at most one repair turn (`repair_attempts=1` by default)
  with the exact problem list. Final validation remains fail-closed for
  `unknown_citation`, `raw_url`, `no_citations`, missing structure, and
  `empty_draft`; the report is `ok=False` and the pipeline fails the write stage.
- Intentional limited-evidence policy: after failed repair, remaining
  `uncited_paragraph` blocks are removed and reported as
  `uncited_paragraph_removed` warnings; unresolved `multi_source_required`
  problems are downgraded to warnings. The final body is rechecked and cannot
  contain uncited paragraphs. The publication quality gate may still block
  reports below minimum source/cited-claim/coverage thresholds, and soft issues
  label the report limited.
- References and the evidence appendix are generated from the store, never from
  model prose. `renumber` numbers sources (unique URLs) and collapses adjacent
  citations; `cited_ids`/`unused_ids` are derived from the final body.
- `Report` fields: `markdown`, `body`, `errors`, `initial_errors`, `warnings`,
  `cited_ids`, `unused_ids`, `usage`, `repaired`, `sections`, `word_count`;
  `ok` means no errors.

## Pipeline results

`ResearchPipeline.run(question, on_stage=None, tracer=None)` returns
`PipelineResult`; stage failures are recorded, not raised. The only exception
that propagates is cancellation (`CancelledError`).

`PipelineResult` fields: `question`, `plan`, `batch`, `store`, `verification`,
`report`, `quality`, `research`, `error`, `stage_errors`, `usage`, `timings`,
`trace`. `ok` is true only when `error is None`, a report exists, and
`report.ok`. `research` is `None` in one-shot mode and holds the
`ResearchLoopResult` in adaptive mode.

- Stages run in order: plan → research → evidence → verify → write. A failure
  fills `error` as `stage: TypeName: message`, adds `stage_errors[stage]`,
  marks the current span error, and returns the result with its partial trace.
  `pipeline.last_trace` retains the trace even if cancellation escapes.
- `PipelineConfig` defaults: concurrency 2, max steps 5, plan max tokens 1200,
  writer max tokens 1800, judge concurrency 4, conflicts on, quality minimums
  2 sources / 3 cited claims / 3 citable claims / 0.5 coverage, no budgets,
  verification on, single-agent off, adaptive research off with the adaptive
  defaults from `Settings` (2 rounds, 3 follow-ups/round, 30 sources, 40
  fetches, 5 per domain, no loop deadline, 900 follow-up planner max tokens).
- `single_agent_plan` deliberately constructs a one-question plan for the
  ablation without weakening the public 3–5-question `Plan` schema.
- Pipeline `usage` sums planner, research, verification, and writer usage;
  cost is refreshed from the trace's LLM-only total. The trace remains the
  authority for unpriced calls and cost visibility.
- The publication quality gate adds `Problem` entries to `report.errors` for
  hard issues, appends warnings/notes for limited evidence, and annotates the
  markdown.

## Adaptive research controller

`research_agent.research_loop.ResearchController` is optional; when
`PipelineConfig.adaptive_research` is false the pipeline keeps the one-shot
research path and never constructs the controller.

### Scheduling and stop reasons

- The initial `Plan` schema remains strict 3–5 sub-questions and is not reused
  for follow-ups. The controller runs the initial plan in round 1, merges
  evidence into one accumulated `EvidenceStore`, verifies only newly landed
  evidence, rescans conflicts over the accumulated verified set, and builds a
  deterministic coverage assessment from stored records, not model claims.
- A round has a stable `round_id` (`round_N`), kind (`initial` or `follow_up`),
  start/end timestamps, task list, results, status, and terminal reason.
- Coverage requires no uncovered sub-questions, no open gaps, at least
  `min_citable_claims`, at least `min_sources` distinct sources, no
  unsupported/partial/unjudged claims, and no unresolved contradictions. Gaps
  resolve only when new verified supported or partial evidence from the
  gap-targeted task lands; unresolved gaps remain in `context.gaps`.
- Follow-up tasks are proposed through a separate structured schema and are
  deterministically validated: known initial parent, supported reason, gap or
  missing-perspective match, claim/conflict evidence ID checks, no URL or
  search-operator (`site:`, boolean, leading `-`) queries, no duplicate queries
  or objectives, global cap 5 per round. Only literal search queries are
  created; LLM-proposed URLs are never fetched directly.
- `ResearchLoopConfig` clamps `max_rounds >= 1`, follow-up cap to
  `0..5`, source/fetch/per-domain limits `>= 1`, and time budget to `None` when
  non-positive. Limits are global across rounds. The loop stops with an
  explicit reason: `coverage_sufficient`, `max_rounds`, `source_limit`,
  `fetch_limit`, `token_budget`, `cost_budget`, `time_budget`,
  `no_useful_followups`, `provider_unavailable`,
  `followup_planning_failed`, or `cancelled`. Planning/provider failures are
  converted to explicit stop reasons rather than discarded.
- The writer runs only after the loop stops. Partial loop results are never
  presented as complete: the pipeline adds a `research_incomplete` warning,
  downgrades an otherwise `ok` quality status to `limited`, adds a quality
  note, and inserts a `> **Research incomplete.** ...` note before References.
  If adaptive research yields no verified evidence, the evidence stage fails
  closed with the loop's stop label and detail.
- Incremental verification reuses `judge_items` / `scan_conflicts` /
  `apply_verification`; the pipeline's verify stage records
  `attributes["incremental"] = True` and does not rerun `verify_store`.
  Deadline timeouts keep completed partial worker results, mark new items
  `unjudged`, and skip further judge/conflict/planner calls.
- Trace spans add `research_round`, `coverage_assessment`, and
  `follow_up_planning` with bounded attributes for round deltas, coverage,
  planning decisions, and stop state; the `research` stage span carries
  `adaptive`, round counts, stop fields, and retrieval counters.

### Run-scoped retrieval limits

`research_agent.retrieval.limits.RetrievalLimits` is activated through a
`ContextVar` for one run and read by `web_search`/`fetch_page`/`read_source`.
Concurrent runs are isolated; outside activation the limiter is `None` and
behavior stays unlimited.

- `canonical_url` lowercases scheme/host, drops `www.`, fragments, and a
  trailing slash on non-root paths, while preserving query parameters.
  `content_hash` hashes whitespace-normalized lowercase text so syndicated
  copies count once.
- `begin_fetch` atomically checks duplicates, fetch cap, unique source cap, and
  per-domain cap, reserving in-flight slots so parallel tasks cannot exceed
  caps. It returns an explicit reason (`duplicate_url`, `fetch_limit`,
  `source_limit`, `per_domain_limit`, `invalid_url`). `complete_fetch` records
  `"new"`, `"duplicate_url"`, or `"duplicate_content"`; `fail_fetch` releases
  reservations. Blocked fetches produce readable `ERROR:` tool text.
- `stats()` exposes caps, fetch/source counts, duplicate counts, domain
  counts, `blocked_fetches`, and strongest `limit_hit`
  (`fetch_limit`/`source_limit`/`per_domain_limit`). The controller maps
  source/fetch hits to explicit stop reasons.

## Traces

`research_agent.tracing` uses a `ContextVar` for the active tracer and per-tracer
span stack, so concurrent sub-agents attach to the right parent without
threading tracer arguments.

- `Span` fields: `id`, `name`, `kind` (`pipeline`, `stage`, `subagent`, `llm`,
  `tool`), `start_ms`, `parent_id`, `end_ms`, `status`, `error`, `model`,
  `attributes`, `usage`. Exceptions including cancellation mark the span error
  and redact the error text.
- `Tracer.to_dict()` is the stable artifact shape: `trace_id`, `name`,
  `started_at`, `attributes`, `spans`, and `summary`, all redacted.
- Summary keys: `duration_ms`, `span_count`, `llm_calls`, `tool_calls`,
  `errors`, `tokens` (`prompt`, `completion`, `total`), `cost_usd`,
  `unpriced_models`, `by_model`, `by_stage`, `by_kind`, `slowest`,
  `critical_path`.
- Token totals count **LLM spans only**, exactly once; stage and pipeline spans
  never contribute usage, so parallel calls and rollups are not double-counted.
  Each stage/model row carries `priced`; any unpriced call makes the model and
  stage rows `priced=false`, puts the model in `unpriced_models`, and makes the
  total `cost_usd=None`.
- `to_html()` renders the same data, escapes model output, embeds the JSON, and
  renders unknown costs as `n/a` (including stage/model rows) rather than
  `$0.0000`; it also lists unpriced models and uses the redacted trace name.
- Listeners are best-effort: listener exceptions are swallowed so observability
  cannot break a run. `span()` is a no-op outside an active tracer.

## SSE events and browser payload

`web.events.stream_run(pipeline, question, timeout=360)` is the wire contract:

- `sse(payload)` emits `event: <type>\ndata: <json>\n\n`; every payload and
  span field is passed through central redaction.
- Event sequence: `start` (`question`, `trace_id`, `model`), zero or more `span`
  events (`phase` `start`/`end`, `span` payload), then either:
  - success: `report` (`data` = browser payload) then `done` (`ok: true`), or
  - failure/timeout: `error` (message, optional `stage_errors`, partial `trace`
    summary) then `done` (`ok: false`).
- Optional adaptive events (`round`, `coverage`, `follow_up`, `stop`) are
  emitted immediately after their corresponding `span` event, derived from
  redacted span attributes by `web.adaptive_events.adaptive_events`. Each is
  Pydantic-validated, bounded (list lengths, string lengths, non-negative
  counters, priority range 1–5) and skipped if malformed; unrelated/one-shot
  spans yield no event. Old streams emit none of these types and old clients
  can ignore unknown types.
- `span_payload` names are truncated to 90 chars; errors, model, attributes,
  logs, start question, trace name, stage errors, and runner exceptions are
  redacted. Idle waits emit `: keep-alive\n\n` comment frames. The runner is
  created only after the first frame is yielded. Timeout cancels the runner and
  returns the partial trace; client disconnect cancels in `finally`.
- `web.payload.build_payload(result)` requires a report. It reuses the writer's
  `renumber` so HTML numbers and source numbers cannot drift; sends only cited
  sources and passages; and includes `question`, `html`, `markdown`, `sources`
  (with source text and passage spans), `quality`, `conflicts`, `research`
  (compact adaptive summary or `None`), `stats`, `verdicts`, `usage`,
  `timings`, `trace` summary, `cost_usd`, `unpriced_models`, and `run`
  metadata. Adaptive stats include `adaptive_research`,
  `research_stop_reason`, `research_complete`, and `research_rounds`. The whole
  payload is redacted.
- Stored passage spans are used only when they are integer, in bounds, non-empty,
  and still match the quote (exact or whitespace-normalized). Otherwise the quote
  is relocated; if not found, `span` is `None`. Invalid spans are never clamped
  into fabricated highlights. Redaction preserves source text length, so masked
  text keeps span offsets aligned.

## Central redaction

`research_agent.redaction` owns masking for logs, errors, traces, SSE frames,
payloads, and serialized artifacts.

- `redact_text` masks registered runtime secrets, likely secret environment
  values (env names containing key/token/secret/password/credential/api-key
  parts), auth headers (`Authorization`, `Proxy-Authorization`, `Cookie`,
  `Set-Cookie`), `Bearer`/`Basic` schemes, URL userinfo, sensitive query
  parameters, key/value credentials, and common provider token prefixes.
- Masks are length-preserving (`*` per character) so evidence/source offsets and
  highlight ranges stay valid.
- `redact_value` recursively redacts strings and replaces non-placeholder values
  under sensitive mapping keys (`api_key`, `token`, `secret`, `password`,
  `authorization`, cookies, and suffixed forms).
- Presence placeholders such as `""`, `set`, `missing`, `none`, `unset`,
  `present`, `absent`, `configured`, `not configured`, `redacted`,
  `<redacted>`, and `***` survive so metadata (for example manifest
  `api_key: "set"`) remains useful.
- Registration points include `Settings.api_key`,
  `OpenAICompatClient.api_key`, and `RA_WEB_TOKEN`. Boundaries with redaction
  tests: `FetchError`, tool errors, Agent/tool spans, LLM adapter/traceback
  messages, structured/sub-agent parse errors, verification reasons/errors,
  evidence serialization, trace JSON/HTML/SSE, web payload, eval artifacts and
  manifest fields, pipeline failures, and SSE/log output.

## Concurrency, cancellation, and timeouts

- Sub-agent batch concurrency is bounded by `ResearchOrchestrator.concurrency`
  (minimum 1). Results preserve input order; a failing sub-agent is recorded
  without cancelling siblings; cancellation propagates to all children and
  releases semaphore slots.
- `ClaimVerifier.verify_items` bounds judge calls with a semaphore and handles
  per-item exceptions/cancellation without leaking active slots; remaining
  judges continue.
- `Agent` bounds each tool call with `asyncio.wait_for(tool_timeout)`; tool
  exceptions and timeouts return readable feedback. Cancellation propagates and
  runs tool cleanup.
- `web.server` uses a `ConcurrencyGate` with an idempotent release and a
  per-client sliding-window limiter. `stream_run` enforces the outer run timeout
  and cancels the runner (the pipeline keeps its partial trace).
- Budget checks run before tools and before/after LLM calls; in-flight calls can
  finish after another call crosses a cap, but no new call starts.

## Defect fixes covered by Phase 1

Phase 1 behavior changes were limited to defects demonstrated by regression
tests:

1. **Unicode case expansion offsets** — normalized quote matching could emit
   out-of-range offsets when lowercasing expanded one code point. The index map
   now records one origin index per emitted character.
2. **SSRF address gaps** — `ipaddress.is_global` alone accepted multicast and
   IPv6 transition forms embedding private IPv4 addresses. The guard now rejects
   multicast and recursively validates IPv4-mapped, 6to4, Teredo, and NAT64
   embedded addresses (and rejects local-use NAT64).
3. **Fetch error containment** — malformed redirects (`httpx.InvalidURL`) and
   HTTP/network client failures (`httpx.HTTPError`) escaped `fetch` as raw
   exceptions, and `FetchError` messages could carry URL secrets. They are now
   wrapped as `FetchError` and redacted at the exception boundary.
4. **Invalid integer settings** — malformed `RA_MAX_TOKENS`, `RA_NUM_CTX`, or
   `RA_CACHE_TTL` raised a bare `int()` error. `_env_int` now raises
   `ValueError` naming the variable and value, matching float parsing.
5. **Unbracketed citation detection in cleanup** — draft validation and the
   post-repair uncited-paragraph remover could disagree because one path searched
   raw IDs and the other bracketed IDs. Both now use bracketed `extract_ids`,
   preventing removal/validation drift.
6. **Malformed conflict payloads** — conflict parsing assumed dict entries and
   list IDs and could duplicate IDs; it now drops malformed entries, deduplicates
   IDs, drops groups with fewer than two known IDs, and redacts reasons.
7. **Secret leaks across boundaries** — provider errors, tool/fetch errors,
   verification reasons, traces, SSE frames/logs, payloads, and eval artifacts
   could serialize API keys or bearer tokens. Central length-preserving redaction
   is now applied at those boundaries, with presence placeholders preserved.
8. **Unpriced trace display** — trace stage/model rows lacked a `priced` flag and
   HTML could show unpriced calls as `$0.0000`. Rows now mark `priced=false` and
   render `n/a`; total cost stays `None` when any call is unpriced.
9. **Budget checks after swallowed failures/retries** — only post-call checks
   meant a stage that swallowed `BudgetExceeded` could spend again. Pre-flight
   checks now run before LLM calls and tool execution, with post-call checks
   retained.
10. **Browser payload span fabrication** — invalid persisted spans could be
    clamped into a wrong highlight. Spans are now validated against text and
    quote, relocated when possible, and otherwise omitted.
11. **Web span/log secret leaks** — `web.events` logged raw questions, span
    names/models, errors, attributes, stage errors, and exceptions, and did not
    redact SSE payloads. All of those paths now redact.

## Regression coverage

The test suite is deterministic and offline, using fake clients, mock
transports, and injected resolvers. Coverage by contract:

| Area | Test files |
| --- | --- |
| Provenance, Unicode, whitespace, fragments, ambiguity, citable policy | `tests/test_evidence.py` |
| Writer citation closure, repair/downgrade policy, soft vs hard failures | `tests/test_writer.py` |
| Verdict matrix, conflict parsing/near-conflicts, unjudged fail-closed, concurrency | `tests/test_verify.py` |
| Budget pre/post checks, retries, parallel agents, trace totals/unpriced display | `tests/test_tracing.py`, `tests/test_pipeline.py` |
| Tool timeouts, cancellation, budget precheck, error redaction | `tests/test_agent.py` |
| Semaphore bounds, exception/cancellation cleanup | `tests/test_subagent.py`, `tests/test_verify.py` |
| SSRF IP matrix, redirects, DNS failures/rebinding, fetch document/cache contract | `tests/test_fetch.py` |
| Search backend/result/cache contract | `tests/test_search.py` |
| Env compatibility, defaults, aliases, validation, secret summary | `tests/test_config.py` |
| Central redaction behavior/preservation | `tests/test_redaction.py` |
| Adapter and transport error redaction | `tests/test_llm.py`, `tests/test_transport.py`, `tests/test_structured.py` |
| Browser payload span safety/redaction | `tests/test_web_payload.py` |
| SSE/span/log redaction, stream lifecycle, adaptive SSE events/order | `tests/test_web_events.py` |
| Adaptive controller matrix, coverage, follow-up validation, stop reasons, budgets | `tests/test_research_loop.py`, `tests/test_pipeline.py` |
| Run-scoped retrieval caps, URL/content dedupe, concurrency isolation | `tests/test_retrieval_limits.py` |
| Web auth/rate/concurrency/timeout and eval artifact redaction | `tests/test_web_server.py`, `tests/test_web_security.py`, `tests/test_manifest.py`, `tests/test_eval.py` |

## Known limitations

- Automated tests do not call live providers or run the evaluation preflight;
  provider authentication, rate limits, and live retrieval remain untested in
  CI.
- `Retry-After` is uncapped and LLM HTTP timeouts remain fixed per adapter;
  total-call deadlines are future reliability work.
- A failed conflict scan still degrades to an empty conflict list without an
  `unscanned` marker or failure usage.
- `PipelineConfig` comments describe post-call budget checks; the actual
  contract is pre-flight plus post-call as described above.
- Adaptive research is offline-tested only and defaults off; live evaluation,
  provider-switch checks, and ablation baselines for adaptive mode remain open.
- Remaining later-phase features (expanded document handling, provider routing,
  durable jobs, prompt-injection defenses, and broader CI coverage) are outside
  the current contract.
