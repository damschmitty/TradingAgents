# Trading Bot Dashboard — Implementation Plan

## Context

Edison runs an LLM-driven paper trading bot (TradingAgents → Alpaca paper, 6-ticker watchlist, daily 15:30 ET runs) out of this repo. The framework lives at `tradingagents/`; the bot's FastAPI app, scheduled runner, safety state, and order journal live under this same working dir but are gitignored (`state/`, `logs/`). Current state: -1.02% since inception, 90% deployed, agent has signaled BUY 12/12 across the last 2 runs.

He has no view onto whether the bot is working. He needs a dashboard that answers three questions at a glance: **is it making money, is the LLM any good, is the system healthy?** A previous content pass produced a six-tier panel breakdown; Edison's feedback added a glanceable executive summary at the top. This plan turns that content design into code.

Three design decisions, already resolved:
- **Hosting** — FastAPI route in this repo (reuses the bot's process, no new runtime).
- **Benchmarks** — yfinance (already a dependency, free, daily bars).
- **LLM cost** — wrap the OpenAI client to log per-call usage.

Data the dashboard needs is already persisted by existing code (no instrumentation gap except cost):
- `tradingagents/agents/utils/memory.py` (`TradingMemoryLog`) — per-(ticker, date) 5-tier rating + decision text in `~/.tradingagents/memory/trading_memory.md`.
- `tradingagents/graph/trading_graph.py:_log_state` — per-run analyst writeups at `<results_dir>/<ticker>/TradingAgentsStrategy_logs/full_states_log_<date>.json`.
- Bot infra (gitignored) — `state/safety_state.json`, `state/last_run.json`, `state/orders.jsonl`, `/status` endpoint.

## Architecture

The dashboard is a thin reader over an artifact that the runner produces at the end of each run. No live recompute, no LLM call from the browser path.

```
 ┌─────────────────── per-run (15:30 ET, scheduled) ──────────────────┐
 │                                                                    │
 │  runner ──► TradingAgentsGraph.propagate()                         │
 │              │   writes ~/.tradingagents/memory/trading_memory.md  │
 │              │   writes <results_dir>/<TICKER>/.../full_states_*.json│
 │              ▼                                                     │
 │  runner ──► OpenAIClient (wrapped) ──► state/llm_usage.jsonl       │
 │              ▼                                                     │
 │  runner ──► dashboard.aggregator.build_and_persist(run_id):        │
 │              │  pulls: memory log, full_states, order journal,     │
 │              │         safety_state, llm_usage, yfinance prices,   │
 │              │         /status snapshot                            │
 │              │  computes: scorecard, equity curve, signal grid,    │
 │              │            holdings, skip taxonomy, cost rollup     │
 │              │  generates: narrative (LLM), highlights (rules),    │
 │              │             alerts (thresholds)                     │
 │              ▼                                                     │
 │     state/dashboard/latest.json   (atomic temp+rename)             │
 │     state/dashboard/history.jsonl (append: one line per run)       │
 └────────────────────────────────────────────────────────────────────┘

 ┌─────────────────── on page load (browser) ─────────────────────────┐
 │   GET /dashboard ──► reads latest.json + history.jsonl             │
 │                  ──► renders Jinja template + Chart.js             │
 │                  ──► HTMX polls /dashboard/fragment every 60s for  │
 │                      a soft refresh (re-reads same files)          │
 └────────────────────────────────────────────────────────────────────┘
```

Key invariant: the browser never calls the LLM and never calls yfinance. Everything expensive happens once per run, behind the artifact boundary.

## Files

New package, alongside `tradingagents/`:

```
trading_experiment/dashboard/
  __init__.py
  app.py              # FastAPI APIRouter, mounted by the existing app
  aggregator.py       # build_and_persist(run_id) → latest.json + history.jsonl
  narrative.py        # LLM narrative; reuses OpenAIClient + uses cheap quick_think model
  highlights.py       # rule-based bullets (buy-bias, concentration, skip dominance, ...)
  alerts.py           # threshold-driven (failed run, stale data, cost spike, ...)
  benchmark.py        # yfinance feed with disk cache at state/dashboard/prices.jsonl
  schema.py           # pydantic models for the artifact (typed contract)
  templates/
    dashboard.html    # full page
    _scorecard.html   # exec-summary KPI tiles
    _narrative.html   # narrative paragraph
    _highlights.html  # rule-based bullets
    _alerts.html      # ribbon (rendered only when non-empty)
    _equity_curve.html
    _signal_heatmap.html
    _holdings.html
    _orders.html
    _ops.html
  static/
    dashboard.css
    dashboard.js      # Chart.js wiring; equity curve + skip-reason pie
```

Edits to existing files:
- `tradingagents/llm_clients/openai_client.py` — add a usage recorder around the underlying client call (after the existing `use_responses_api` block). On every completion, append `{ts, run_id, model, prompt_tokens, completion_tokens, cost_usd}` to `state/llm_usage.jsonl`. `run_id` is read from a `TRADINGAGENTS_RUN_ID` env var set by the runner; absence is fine (logged as `null`). Pricing table lives next to the recorder — start with the 3-4 models the bot actually uses, fall back to `null` for cost on unknown models. Keep it ~30 LOC; do not touch `BaseLLMClient` or other providers.
- The existing FastAPI app (gitignored, but it's where `/status` is served) — one `app.include_router(dashboard.app.router, prefix="/dashboard")` line and one `app.mount("/dashboard/static", ...)`.
- The existing scheduled runner (gitignored) — after a successful run, call `aggregator.build_and_persist(run_id)`. Wrap in try/except so a dashboard build failure never breaks a trading run; log the failure and continue.

## Implementation order

Sequenced so each step is independently shippable and verifiable.

1. **Artifact schema + aggregator skeleton** (`schema.py`, `aggregator.py`)
   - Define the pydantic shape of `latest.json`: scorecard, narrative, highlights[], alerts[], equity_curve, signal_grid, holdings[], orders[], skip_taxonomy, cost_rollup, ops.
   - Implement `build_and_persist(run_id)` that fills only the fields readable from already-persisted data (memory log, full_states, order journal, safety_state). Stub narrative/highlights/alerts/benchmarks as empty for now.
   - Write to `state/dashboard/latest.json` via temp-file + `os.replace` (mirror the pattern in `TradingMemoryLog.update_with_outcome`).
   - Append a one-line summary to `state/dashboard/history.jsonl`.
   - Verify: run aggregator manually against existing memory log; inspect `latest.json` for shape.

2. **Reader-side: route, template, scorecard, holdings, signal heatmap** (`app.py`, templates, `static/`)
   - `GET /dashboard` reads `latest.json`, passes to Jinja. `GET /dashboard/fragment` returns the page body for HTMX polling.
   - Render scorecard tiles, holdings table, and signal heatmap from the artifact. No Chart.js yet — start with plain tables/divs to confirm the data path.
   - Verify: open `/dashboard` in a browser, confirm panels populate from a real run's artifact.

3. **Equity curve + benchmarks** (`benchmark.py`, `_equity_curve.html`, `dashboard.js`)
   - `benchmark.py` fetches daily closes for SPY + the 6 watchlist tickers via yfinance, persists to `state/dashboard/prices.jsonl` (one row per (date, symbol)). Aggregator joins these with order fills to compute the portfolio curve and the equal-weight benchmark.
   - Render with Chart.js. Three lines: portfolio, SPY, equal-weight buy-and-hold.
   - Verify: equity curve renders three lines, hand-check the day-1 P&L against `/status`.

4. **LLM cost capture** (`tradingagents/llm_clients/openai_client.py`)
   - Add the usage recorder as described above. Add `cost_rollup` to the aggregator (today's cost, 7-day average, cumulative since inception).
   - Verify: trigger a small run, confirm a new line appears in `state/llm_usage.jsonl` with non-null tokens and cost.

5. **Rule-based highlights** (`highlights.py`)
   - Encode the rules listed in the content plan (buy-bias warning, cash deployment, top-contributor drag, no-SELL streak, dominant skip reason, last/next run). Each rule is a small function returning `Optional[str]`; aggregator calls them and collects the non-None results.
   - Verify: highlights match what you'd say after manually skimming today's data; buy-bias bullet fires given the 12/12 BUY streak.

6. **Threshold alerts** (`alerts.py`)
   - Failed run, stale data (>24h on a trading day), cost spike (>1.5× 7-day avg), service down (last `/status` check failed), safety guard triggered (read from `safety_state.json`).
   - Render the ribbon only when alerts is non-empty.
   - Verify: simulate a stale-data condition by backdating `last_run.json`; confirm the ribbon appears.

7. **LLM-generated narrative** (`narrative.py`)
   - Reuse `OpenAIClient` with the cheaper `quick_think_llm` model. Prompt receives a compact JSON of scorecard + holdings + signal grid + skip taxonomy. Prompt enforces the guardrails: ground every claim in supplied data, flag uncertainty ("possible bias", not "is biased"), no price forecasts, no trade recommendations.
   - Cache result on the artifact (`narrative.text`, `narrative.generated_at`); never regenerate at render time.
   - Failure mode: on any narrative-generation error, store `narrative.text = None` and surface a small "Narrative unavailable for this run" banner; everything else still renders.
   - Verify: trigger a run, confirm a paragraph lands in `latest.json`, manually read for any forecast / recommendation language.

8. **Wire into the runner**
   - Add the `build_and_persist(run_id)` call at the end of the runner's daily job, behind a try/except.
   - Add `TRADINGAGENTS_RUN_ID` to the runner's env so the usage recorder can attribute costs.

## Verification (end-to-end)

After step 8 ships:

1. Trigger an unscheduled run via the existing runner CLI: `python -m trading_experiment.runner --once`.
2. Inspect freshly written `state/dashboard/latest.json` — confirm scorecard, equity curve, signal grid, holdings, cost, narrative, highlights, alerts all present.
3. Open `/dashboard` in a browser. Read it cold for 30 seconds.
4. Cross-check three specific things:
   - Day's P&L on the scorecard equals `/status`'s value.
   - Signal heatmap's most-recent column matches the ratings written to `trading_memory.md` for that run.
   - Cost on the scorecard equals the sum of today's lines in `state/llm_usage.jsonl`.
5. Sanity-read the narrative: no price forecasts, no "you should buy/sell", every factual claim traces back to a number visible elsewhere on the page.
6. Force-fail a run (kill the runner mid-way), wait 24h equivalent (or backdate `last_run.json`), reload `/dashboard` — alerts ribbon should appear.

## Out of scope (deferred)

- Sharpe / Sortino — wait until ≥30 days of returns; sample too small until then.
- Hit-rate panel — wait until round-trips exist.
- Push channels (email/Slack/SMS) — the artifact boundary makes adding a publisher process trivial later; not needed for v1.
- Cloud hosting — file artifacts under `state/` will sync to S3/R2 unchanged when the time comes.
- Section 6 context (earnings dates, news headlines) — nice-to-have, not in v1.
