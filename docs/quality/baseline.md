# Quality Baseline (Phase 0)

This document records the offline baseline captured on 2026-12-24 for commit
`df04dd6`. It is a historical audit snapshot of the repository at the start of
the production roadmap work. No application behavior was changed and no paid or
live provider calls were made.

## Repository and runtime

| Item | Value |
| --- | --- |
| Branch | `main` |
| Commit | `df04dd604097cbd47ea633aab11db4e50b9afdee` (`df04dd6`, 2026-12-24 06:42:54 +0530) |
| Working tree at audit start | Only untracked `DEEP_RESEARCH_AGENT_PRODUCTION_ROADMAP.md` |
| OS and shell | Windows (`win32`), PowerShell 5-compatible commands |
| Local Python | CPython 3.14.1 (`venv`) |
| pip | 25.3 |
| Node | v24.11.0 |
| Git | 2.49.0.windows.1 |
| CI Python matrix | 3.11 and 3.12 (`.github/workflows/ci.yml`) |
| Package metadata | `pyproject.toml`: `requires-python = ">=3.11"`, version `0.1.0` |
| Lock file | None; dependencies use ranges only |

Local Python 3.14.1 is newer than the CI matrix. The commands below passed
locally, but CI compatibility evidence exists only for Python 3.11 and 3.12.

## Installed dependency snapshot

Direct project-relevant packages and test tooling in the offline environment:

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
| ollama | 0.6.3 (installed; not used by the custom HTTP adapter) |
| py-spy | 0.4.3 |
| websockets | 17.4 |
| opentelemetry-api | 1.45.2 |

The editable install pointed at this repository commit. A full local freeze can
be reproduced with `.\venv\Scripts\python.exe -m pip freeze`.

## Verification results

Commands were run from the repository root in the local virtual environment.

### Ruff

```powershell
.\venv\Scripts\python.exe -m ruff check .
```

Result: passed, exit 0.

```text
All checks passed!
```

### Pytest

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

The warning was non-failing and came from the installed FastAPI/Starlette/httpx
combination:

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

The suite used scripted fake LLM clients and offline retrieval and fetch
fixtures. It required no API key or network access.

### JavaScript syntax check

```powershell
node --check web/static/app.js
```

Result: passed, exit 0, no output. This was a syntax check only; no JavaScript
test suite existed and CI did not run the command.

### Evaluation dry run

```powershell
.\venv\Scripts\python.exe -m evals.run --dry-run
```

Result: passed, exit 0, no API calls. With no selector, the CLI selected the
first three dataset questions:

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

The full dataset contains 30 questions across 8 categories: asyncio 5,
containers 3, databases 4, http 4, performance 3, python 5, security 3, and
testing 3.

### Repository inspection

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

## Known issues at snapshot time

### Offline suite

- **Test failures:** none (288/288 passed).
- **Non-failing warning:** `StarletteDeprecationWarning` from `fastapi.testclient`
  recommending `httpx2`. It did not affect results and was tracked for a future
  dependency update.

### Earlier live-run observations

These exploratory live attempts occurred before the Phase 0 freeze. No live
calls were made during the baseline run, so they are recorded as observations
rather than current test results:

- Run `cc107ad28d69` for "will AI replace software engineers": planning finished
  in ~1.4 seconds; research finished in ~146.5 seconds with 4 sub-questions, 7
  findings, and 10 sources; evidence took ~0 seconds with 7 kept and 2 unverified
  quotes; the run timed out at 480 seconds during verification.
- Rerun `7c468a70b7c0` with a 900-second timeout stalled before planning
  completed and produced no report artifact.

Suspected contributors at that time were unbounded `Retry-After` handling and
missing total LLM-call deadlines. See `docs/architecture/current-state.md` for
current constraints.

### Historical evaluation artifacts

- `evals/baseline-30/` is a frozen 30-question run from 2026-11-07 (OpenRouter
  `openai/gpt-oss-20b` generation and judge, independent
  `openai/gpt-oss-120b` re-judge). It documents 24/30 published reports and six
  failures, with later fixes documented in `evals/fixes-6/`.
- These artifacts predate commit `df04dd6` and were not regenerated in Phase 0.
  They are historical reference data, not a quality score for that commit.

### Not run

- `python -m evals.run --preflight` (live provider call requiring explicit
  approval and configuration).
- Live web or API runs, network search and fetch smoke tests, and provider
  credit checks.
- Provider key validation for external search or retrieval services without
  adapters.

## Reproducibility notes

- CI runs `python -m ruff check .` and `python -m pytest` on Python 3.11 and
  3.12, but does not run `node --check` or `evals.run --dry-run`.
- Local test duration and dependency versions reflect the snapshot above. There
  is no lock file freezing them for future runs.
- No API keys, `.env` values, or personal paths are included in this document.
  `.env` is gitignored and untracked.
- At the end of Phase 0, working tree changes were limited to
  `docs/architecture/current-state.md` and `docs/quality/baseline.md`; the
  user-owned roadmap file remained unmodified.

## Follow-up items recorded by the audit

These items were open at the end of Phase 0. Later work is tracked in
`docs/architecture/contracts.md` and `docs/architecture/current-state.md`.

1. Bound `Retry-After` handling, add total LLM-call deadlines, redact provider
   error bodies, and disclose conflict-scan degradation.
2. Reconcile the writer's deterministic removal and downgrade policy with
   fail-closed citation requirements before locking contract tests.
3. Align `.env.example` and README configuration tables with actual behavior,
   and add CI coverage for JavaScript syntax and dependency or secret checks.
4. Run an approved live preflight and a fresh control evaluation after Phase 1
   contracts when provider credits are available.
5. Expand Python CI coverage to match supported runtime claims or constrain the
   documented Python versions.
