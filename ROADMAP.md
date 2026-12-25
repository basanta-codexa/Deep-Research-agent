# Roadmap

## Objective

Build a research agent whose reports are traceable to retrieved evidence. Every
factual claim in the final report should map to a stored source passage, and the
system should measure whether that passage actually supports the claim.

The project is intended to be inspectable and reproducible: the agent loop,
provider adapters, retrieval stack, tracing, and evaluation harness are
implemented directly in this repository without an agent framework.

## Design principles

- **Evidence before prose.** The writer receives stored claims and quotes, not
  raw page text, and may cite only records that passed provenance and support
  checks.
- **Provider neutral.** Generation and judging go through a small `LLMClient`
  interface. Ollama, Groq, OpenAI, OpenRouter, and Gemini are supported without
  changing pipeline code.
- **Measure behavior.** Evaluation records success, support quality, citation
  coverage, keyword recall, failures, token usage, latency, and cost with
  cluster-bootstrap intervals.
- **Fail safely.** Retrieval enforces SSRF controls, budgets fail closed for
  unpriced models, secrets are redacted at output boundaries, and stage errors
  produce partial results and traces instead of crashing the process.
- **Prefer explicit contracts.** Internal data shapes and policies are covered
  by deterministic offline tests.

## Architecture

```text
question
  -> Planner                 3-5 sub-questions with search queries
  -> ResearchOrchestrator    bounded parallel sub-agents
       -> SubAgent           read_source loop + structured extraction
            -> Search        DuckDuckGo (cached, authority-ranked)
            -> Fetch         SSRF-guarded HTTP fetch + text extraction
  -> EvidenceStore           quote location, spans, deduplication, provenance
  -> ClaimVerifier           support verdicts + conflict scan
  -> ReportWriter            citation-gated draft, repair, references
  -> Quality gate            publish, reject, or mark limited evidence
  -> Artifacts               report, evidence, plan, trace, summary
```

## Milestones

| Phase | Steps | Scope | Status |
| --- | --- | --- | --- |
| Core runtime | 1-3 | Provider interface and adapters, ReAct loop with step limits, typed tool registry | Complete |
| Retrieval | 4-7 | Search, fetch, extraction, SQLite cache, planning, parallel sub-agents, evidence store | Complete |
| Synthesis | 8-9 | Citation-gated writer with repair, claim verification, conflict detection | Complete |
| Evaluation and tracing | 10-12 | 30-question dataset, metrics, independent re-judging, traces and cost accounting, ablation tooling | Complete; ablation runs pending provider credit |
| Packaging and documentation | 13-14 | Package metadata, offline test suite, CI, usage and architecture documentation | Complete; documentation maintained alongside changes |
| Production hardening | -- | Reliability, retrieval breadth, evaluation coverage, and deployment work | In progress |

### Completed capabilities

- **Provider layer:** Ollama plus an OpenAI-compatible adapter used by Groq,
  OpenAI, OpenRouter, and Gemini. Retries, timeouts, usage accounting, tool-call
  metadata preservation, and error redaction live in the shared layer.
- **Agent runtime:** planner, parallel sub-agents with isolated context,
  structured output fallback, tool validation, per-tool timeouts, and loop
  detection.
- **Retrieval:** DuckDuckGo search with cache and URL validation, SSRF-hardened
  fetch with DNS pinning, trafilatura extraction, and deterministic source
  authority tiers.
- **Evidence and writing:** deterministic quote spans, citable policy, support
  judging, conflict scanning, citation checks, one repair attempt, deterministic
  cleanup of uncited paragraphs, and a publication quality gate.
- **Web application:** FastAPI SSE endpoint with bearer authentication, rate and
  concurrency limits, per-run budgets, timeout handling, and a dependency-free
  browser client.
- **Evaluation and observability:** dataset runner, independent re-judge,
  summary comparison, paired ablation statistics, JSON/HTML traces, and redacted
  provenance manifests.

### Near-term priorities

1. Cap provider `Retry-After` delays and add total LLM-call deadlines.
2. Report conflict-scan failures explicitly instead of returning an empty list.
3. Expand live-provider smoke coverage and rerun post-fix evaluation baselines.
4. Run the planned ablations against a fresh control run.
5. Continue documentation and configuration reconciliation as behavior changes.

## Non-goals

- Training or fine-tuning base models.
- A proprietary search index or crawler.
- Replacing deterministic evidence checks with model self-assessment.
- Supporting arbitrary agent frameworks or orchestration layers inside the
  pipeline.
