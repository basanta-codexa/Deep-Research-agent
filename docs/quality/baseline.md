# Quality Baseline — Phase 0

_Reproducible offline baseline captured on 2026-12-24 for the checked-out repository state. No application behavior was changed and no paid/live provider calls were made._

## Repository and runtime

| Item | Value |
| --- | --- |
| Branch | `main` |
| Commit | `df04dd604097cbd47ea633aab11db4e50b9afdee` (`df04dd6`, 2026-12-24 06:42:54 +0530) |
| Working tree at audit start | Only untracked `DEEP_RESEARCH_AGENT_PRODUCTION_ROADMAP.md` |
| OS / shell | Windows (`win32`), PowerShell 5-compatible commands |
| Local Python | CPython 3.14.1 (`venv`) |
| pip | 25.3 |
| Node | v24.11.0 |
| Git | 2.49.0.windows.1 |
| CI Python matrix | 3.11 and 3.12 (`.github/workflows/ci.yml`) |
| Package metadata | `pyproject.toml`: `requires-python = ">=3.11"`, version `0.1.0` |
| Lock file | None; dependencies are range-constrained only |

Local Python 3.14.1 is newer than the versions exercised by CI. The offline commands below passed locally, but CI compatibility evidence exists only for Python 3.11/3.12.

## Installed dependency snapshot (offline venv)

Direct/project-relevant packages and test tooling:

| Package | Version |
| --- | --- |
| fastapi | 0.162.0 |
| starlette | 1.10.0 |
| uvicorn | 0.54.0 |
| pydantic | 2.14.1 |
| pydantic_core | 2.50.1 |
| httpx | 0.28.1 |
| httpcore | 1.0.9 |
| anyio | 4.15.1 |
| ddgs | 9.16.1 |
| trafilatura | 2.3.1 |
| lxml | 6.1.3 |
| lxml_html_clean | 0.4.6 |
| jusText | 3.0.2 |
| htmldate | 1.11.0 |
| courlan | 1.4.0 |
| primp | 2.0.1 |
| certifi | 2026.7.22 |
| pytest | 9.2.0 |
| pluggy | 1.7.0 |
| iniconfig | 2.3.1 |
| ruff | 0.17.5 |
| ollama | 0.6.3 (installed, not used by the custom HTTP adapter) |
| py-spy | 0.4.3 |
| websockets | 17.4 |
| opentelemetry-api | 1.45.2 |

The editable install in the venv points at this repository commit (`df04dd6...`). Full local freeze can be reproduced with `.\venv\Scripts\python.exe -m pip freeze`.

## Exact commands and results

Run from the repository root in the local `venv` (PowerShell uses `;`, not `&&`).

### 1. Ruff lint

```powershell
.\venv\Scripts\python.exe -m ruff check .
```

Result: **passed**, exit 0.

```text
All checks passed!
```

### 2. Full pytest suite

```powershell
.\venv\Scripts\python.exe -m pytest
```

Result: **288 passed, 1 warning**, exit 0, duration **5.55 s**.

```text
platform win32 -- Python 3.14.1, pytest-9.2.0, pluggy-1.7.0
rootdir: <repo root>
configfile: pyproject.toml
plugins: anyio-4.15.1
collected 288 items
...
288 passed, 1 warning in 5.55s
```

The single warning is non-failing and comes from the installed FastAPI/Starlette/httpx combination:

```text
venv\Lib\site-packages\fastapi\testclient.py:1
  StarletteDeprecationWarning: Using `httpx` with `starlette.testclient` is deprecated; install `httpx2` instead.
```

Test distribution by module:

| Test module | Tests |
| --- | ---: |
| `test_ablation_stats.py` | 1 |
| `test_agent.py` | 1 |
| `test_authority.py` | 5 |
| `test_cache.py` | 2 |
| `test_config.py` | 3 |
| `test_eval.py` | 63 |
| `test_evidence.py` | 14 |
| `test_fetch.py` | 17 |
| `test_llm.py` | 3 |
| `test_manifest.py` | 5 |
| `test_pipeline.py` | 14 |
| `test_quality.py` | 6 |
| `test_rejudge.py` | 19 |
| `test_structured.py` | 9 |
| `test_tracing.py` | 25 |
| `test_transport.py` | 2 |
| `test_verify.py` | 11 |
| `test_web_events.py` | 11 |
| `test_web_payload.py` | 8 |
| `test_web_render.py` | 11 |
| `test_web_security.py` | 12 |
| `test_web_server.py` | 9 |
| `test_writer.py` | 37 |
| **Total** | **288** |

The suite uses scripted fake LLM clients and offline retrieval/fetch fixtures; it requires no API key or network access.

### 3. JavaScript syntax check

```powershell
node --check web/static/app.js
```

Result: **passed**, exit 0, no output.

This is a syntax parse only; there is no JS test suite and CI does not run this command.

### 4. Offline evaluation dry-run

```powershell
.\venv\Scripts\python.exe -m evals.run --dry-run
```

Result: **passed**, exit 0, no API calls. With no selector, the CLI's default limit selects the first 3 dataset questions:

```text
dataset: 3 question(s)
  asyncio      3

asyncio-gather-failure  [asyncio]
  When one coroutine passed to asyncio.gather() raises an exception, are the other coroutines cancelled?
  must mention: return_exceptions

asyncio-taskgroup  [asyncio]
  How does asyncio.TaskGroup differ from asyncio.gather() when one child task fails?
  must mention: TaskGroup, ExceptionGroup

asyncio-cancelled-error  [asyncio]
  Why does asyncio.CancelledError inherit from BaseException rather than Exception in Python 3.8+?
  must mention: BaseException
```

The full dataset contains **30** questions across 8 categories: asyncio 5, containers 3, databases 4, http 4, performance 3, python 5, security 3, testing 3.

### 5. Repository inspection

```powershell
git status --short
git branch --show-current
git log -1 --format='%H%n%h %s%n%ci'
```

Observed at audit start:

- Branch: `main`
- HEAD: `df04dd604097cbd47ea633aab11db4e50b9afdee` — `fix(writer): drop uncited paragraphs after failed repair`
- Untracked: `DEEP_RESEARCH_AGENT_PRODUCTION_ROADMAP.md`
- No tracked application changes

## Known failures and warnings

### Offline suite

- **Test failures:** none (288/288 pass).
- **Non-failing warning:** `StarletteDeprecationWarning` from `fastapi.testclient` recommending `httpx2`. Track for dependency/API compatibility cleanup; it does not change current test results.

### Live/operational failures observed earlier (not rerun in Phase 0)

These were exploratory live attempts before the Phase 0 freeze; no live calls were made while producing this baseline, so they are recorded as known unresolved behavior rather than current test results:

- Run `cc107ad28d69` for “will AI replace software engineers”: plan completed in ~1.4 s; research completed in ~146.5 s with 4 sub-questions, 7 findings, and 10 sources; evidence took ~0 s with 7 kept and 2 unverified quotes; the run timed out at 480 s during verification.
- Rerun `7c468a70b7c0` with a 900 s timeout stalled before plan completion and showed no further outbound activity; no report was produced.
- No live report artifact exists for either run. Suspected hotspot: unbounded `Retry-After` handling and lack of a total LLM-call deadline (see `docs/architecture/current-state.md`).

### Historical eval artifacts (not current baseline evidence)

- `evals/baseline-30/` is a frozen historical 30-question run from 2026-11-07 (OpenRouter `openai/gpt-oss-20b` generation/judge, independent `openai/gpt-oss-120b` re-judge). Its README documents 24/30 reports published and six historical failures, with later fixes and a six-question repair run in `evals/fixes-6/`.
- Those artifacts predate commit `df04dd6` and were **not** regenerated in Phase 0. Do not cite them as the current commit's live quality score.

### Explicitly not run

- `python -m evals.run --preflight` (live provider call; requires explicit approval/configuration).
- Any live web/API run, search/fetch network smoke, or provider credit check.
- Provider key validation for Gemini, Tavily, Firecrawl, or Exa (no code adapters exist for them yet).

## Reproducibility notes

- CI runs the equivalent Linux commands `python -m ruff check .` and `python -m pytest` on Python 3.11 and 3.12, but does not run `node --check` or `evals.run --dry-run`.
- The local test duration and exact dependency versions reflect the snapshot above; no lock file freezes them for future runs.
- No API keys, `.env` values, or personal paths are included in these results. `.env` remains gitignored and untracked.
- Working tree changes after Phase 0 are limited to the two Phase 0 documents (`docs/architecture/current-state.md` and `docs/quality/baseline.md`); the roadmap file remains user-owned and unmodified.

## Recommended next actions

1. Fix or explicitly constrain the reliability risks found in Phase 0 in the appropriate later phases: cap `Retry-After`, add total LLM-call deadlines, redact provider error bodies, and disclose conflict-scan degradation.
2. Reconcile the roadmap's fail-closed citation/paragraph wording with the current writer's deterministic removal/downgrade policy before writing Phase 1 contract tests.
3. Align `.env.example` and README configuration tables with actual behavior, and add CI coverage for the JS syntax check and (when appropriate) dependency/secret checks.
4. Run an explicitly approved live preflight and fresh control evaluation after Phase 1 contracts, if provider credits are available.
5. Expand Python CI coverage to match supported runtime claims, or constrain supported versions explicitly.
