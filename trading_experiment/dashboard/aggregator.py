"""Build state/dashboard/latest.json from per-run artifacts.

Called once per run by the runner (gitignored). Pulls together:

  - Memory log         tradingagents/agents/utils/memory.py (TradingMemoryLog)
  - Full states        <results_dir>/<TICKER>/TradingAgentsStrategy_logs/full_states_log_<date>.json
  - Order journal      state/orders.jsonl
  - Safety state       state/safety_state.json
  - LLM usage          state/llm_usage.jsonl
  - Service status     /status JSON
  - Benchmark prices   yfinance, cached at state/dashboard/prices.jsonl

…and writes a typed pydantic artifact to state/dashboard/latest.json
via temp-file + os.replace (mirroring TradingMemoryLog.update_with_outcome).

Narrative, highlights, alerts, and benchmark each have a dedicated module.
This file is the orchestrator: data in → artifact out → atomic write.
"""

from __future__ import annotations

import json
import logging
import os
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from .schema import (
    Alert,
    CostRollup,
    DashboardArtifact,
    EquityCurve,
    EquityPoint,
    EquityStats,
    Highlight,
    Holding,
    Narrative,
    Ops,
    OpsCheck,
    Order,
    RunMeta,
    Scorecard,
    SignalCell,
    SignalGrid,
    SignalRow,
    SkipBucket,
    SkipTaxonomy,
)

logger = logging.getLogger(__name__)


# ── Paths ──────────────────────────────────────────────────────────────

def _state_dir() -> Path:
    # Honors the runner's TRADING_STATE_DIR (set in .env, absolute) first;
    # falls back to TRADINGAGENTS_STATE_DIR (dashboard-specific) then "state".
    env = os.environ.get("TRADING_STATE_DIR") or os.environ.get("TRADINGAGENTS_STATE_DIR")
    return Path(env) if env else Path("state")


def _dashboard_dir() -> Path:
    d = _state_dir() / "dashboard"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _artifact_path() -> Path:
    return _dashboard_dir() / "latest.json"


def _history_path() -> Path:
    return _dashboard_dir() / "history.jsonl"


# ── Atomic write ───────────────────────────────────────────────────────

def _atomic_write_json(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, default=_json_default)
    os.replace(tmp, path)


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat() if value.tzinfo else value.isoformat()
    if isinstance(value, Path):
        return str(value)
    raise TypeError(f"unserialisable {type(value).__name__}")


# ── Data loaders (forgiving) ───────────────────────────────────────────

def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out: list[dict] = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                logger.warning("skipping unparsable line in %s", path)
    return out


def _read_json(path: Path) -> Optional[dict]:
    if not path.exists():
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("read %s: %s", path, exc)
        return None


def _memory_entries(config: Optional[dict]) -> list[dict]:
    """Load the trading memory log as parsed entries.

    Imported lazily so this module is usable in tests without the full
    tradingagents stack on the import path.
    """
    try:
        from tradingagents.agents.utils.memory import TradingMemoryLog  # type: ignore
        from tradingagents.default_config import DEFAULT_CONFIG  # type: ignore
    except Exception as exc:
        logger.info("memory log unavailable (%s) — signal grid will be empty", exc)
        return []
    log = TradingMemoryLog(config or DEFAULT_CONFIG)
    try:
        return log.load_entries()
    except Exception as exc:
        logger.warning("failed to load memory entries: %s", exc)
        return []


# ── Cost rollup ────────────────────────────────────────────────────────

def _cost_rollup(usage: list[dict], today_iso: str) -> tuple[CostRollup, float]:
    """Compute cost rollup; second return is cumulative-since-inception."""
    if not usage:
        return CostRollup(), 0.0

    by_day: dict[str, list[dict]] = {}
    for row in usage:
        ts = row.get("ts") or row.get("timestamp")
        if not ts:
            continue
        day = ts[:10]
        by_day.setdefault(day, []).append(row)

    today_rows = by_day.get(today_iso, [])
    today_cost = sum((r.get("cost_usd") or 0) for r in today_rows)
    today_tokens = sum((r.get("prompt_tokens") or 0) + (r.get("completion_tokens") or 0) for r in today_rows)

    last7 = sorted(by_day.keys())[-7:]
    last7_costs = [sum((r.get("cost_usd") or 0) for r in by_day[d]) for d in last7]
    avg_7d = statistics.mean(last7_costs) if last7_costs else 0.0

    last30 = sorted(by_day.keys())[-30:]
    cum_30d = sum(sum((r.get("cost_usd") or 0) for r in by_day[d]) for d in last30)
    cum_total = sum((r.get("cost_usd") or 0) for r in usage)

    model_costs: dict[str, float] = {}
    for r in usage:
        m = r.get("model") or "unknown"
        model_costs[m] = model_costs.get(m, 0) + (r.get("cost_usd") or 0)
    top_model = None
    top_share = None
    if model_costs and cum_total > 0:
        top_model = max(model_costs, key=model_costs.get)
        top_share = (model_costs[top_model] / cum_total) * 100

    return (
        CostRollup(
            today_usd=round(today_cost, 4),
            today_tokens=int(today_tokens),
            avg_7d_usd=round(avg_7d, 4),
            cum_30d_usd=round(cum_30d, 4),
            cum_inception_usd=round(cum_total, 4),
            top_model=top_model,
            top_model_share_pct=top_share,
        ),
        cum_total,
    )


# ── Signal grid ────────────────────────────────────────────────────────

def _signal_grid(entries: list[dict], tickers: list[str], sessions: int) -> SignalGrid:
    by_pair: dict[tuple[str, str], int] = {}
    skipped: set[tuple[str, str]] = set()
    all_dates: set[str] = set()
    for e in entries:
        t = e.get("ticker")
        # TradingMemoryLog._parse_entry stores the date under "date".
        d = e.get("date") or e.get("trade_date")
        if not t or not d:
            continue
        all_dates.add(d)
        if e.get("skipped") or e.get("rating") in (None, "", "SKIPPED"):
            skipped.add((t, d))
            continue
        # Rating in the log is one of the 5-tier strings (Buy / Overweight /
        # Hold / Underweight / Sell) per tradingagents.agents.utils.rating;
        # the heatmap palette runs h-5 (most bullish) → h-1 (most bearish).
        r = _rating_str_to_int(e["rating"])
        if r is None:
            continue
        by_pair[(t, d)] = r

    dates = sorted(all_dates)[-sessions:]
    rows: list[SignalRow] = []
    for t in tickers:
        cells = []
        ratings_for_avg: list[int] = []
        for d in dates:
            if (t, d) in skipped:
                cells.append(SignalCell(rating=None, skipped=True))
            elif (t, d) in by_pair:
                r = by_pair[(t, d)]
                cells.append(SignalCell(rating=r, skipped=False))
                ratings_for_avg.append(r)
            else:
                cells.append(SignalCell(rating=None, skipped=False))
        avg = round(statistics.mean(ratings_for_avg), 1) if ratings_for_avg else None
        rows.append(SignalRow(ticker=t, cells=cells, avg=avg))
    return SignalGrid(dates=dates, rows=rows)


# ── Skip taxonomy ──────────────────────────────────────────────────────
# The runner's decision actions form the real skip taxonomy. SOP wireframe
# uses "cash floor / position cap / spread guard" but those don't exist in
# this bot — the categories below are what the runner actually emits.

_SKIP_ACTIONS = {
    "SKIP_DUPLICATE":  "duplicate",
    "ANALYSIS_ERROR":  "analysis error",
    "EXECUTION_ERROR": "execution error",
    "HOLD":            "hold (no action)",
    "ABORTED_BREAKER": "circuit breaker",
    "HALTED":          "circuit breaker",
}

_ACTED_ACTIONS = {"BUY", "SELL"}


def _skip_taxonomy(history_rows: list[dict], window_days: int = 7, now: Optional[datetime] = None) -> SkipTaxonomy:
    """Compute skip taxonomy from the last N days of history.jsonl summaries.

    Each history row carries a ``decision_counts`` field — one count per
    runner action — built from ``last_run.decisions[]`` at write time. If
    no history exists yet (first run), returns an empty taxonomy.
    """
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=window_days)).date().isoformat()

    in_window = [r for r in history_rows if (r.get("date") or "") >= cutoff]
    if not in_window:
        return SkipTaxonomy(window_days=window_days, total_signals=0, total_skips=0, buckets=[])

    total_signals = 0
    skip_counts: dict[str, int] = {}
    total_skips = 0
    for r in in_window:
        counts = r.get("decision_counts") or {}
        for action, n in counts.items():
            total_signals += n
            if action in _ACTED_ACTIONS:
                continue
            label = _SKIP_ACTIONS.get(action, action.lower().replace("_", " "))
            skip_counts[label] = skip_counts.get(label, 0) + n
            total_skips += n

    if not skip_counts:
        return SkipTaxonomy(window_days=window_days, total_signals=total_signals, total_skips=0, buckets=[])

    buckets = [
        SkipBucket(label=label, pct=round(count / total_skips * 100, 1))
        for label, count in sorted(skip_counts.items(), key=lambda kv: -kv[1])
    ]
    return SkipTaxonomy(
        window_days=window_days,
        total_signals=total_signals,
        total_skips=total_skips,
        buckets=buckets,
    )


def _summarise_decisions(decisions: list[dict]) -> dict[str, int]:
    """Bucket last_run.decisions[] by action, for the skip taxonomy rollup."""
    out: dict[str, int] = {}
    for d in decisions or []:
        action = (d.get("action") or "").upper()
        if not action:
            continue
        out[action] = out.get(action, 0) + 1
    return out


# ── Equity curve ───────────────────────────────────────────────────────

def _equity_curve(history_jsonl: Path) -> EquityCurve:
    rows = _read_jsonl(history_jsonl)
    points: list[EquityPoint] = []
    for r in rows:
        d = r.get("date") or (r.get("generated_at") or "")[:10]
        if not d:
            continue
        points.append(
            EquityPoint(
                date=d,
                portfolio_pct=float(r.get("portfolio_pct", 0.0)),
                spy_pct=r.get("spy_pct"),
                eqw_pct=r.get("eqw_pct"),
            )
        )

    # Hydrate the SPY series from yfinance prices (cached on disk).
    # Best-effort: failure leaves spy_pct untouched and the template flips
    # to "benchmark unavailable".
    if points:
        try:
            from . import benchmark as _bench
            inception = points[0].date
            spy_curve = dict(_bench.spy_pct_curve(inception))  # {date_iso: pct}
            for p in points:
                if p.spy_pct is None and p.date in spy_curve:
                    p.spy_pct = round(spy_curve[p.date], 2)
        except Exception as exc:
            logger.info("SPY benchmark hydration skipped: %s", exc)

    stats = EquityStats()
    if len(points) >= 2:
        port = [(p.date, p.portfolio_pct) for p in points]
        # session-over-session deltas (% point)
        deltas = [(b[0], b[1] - a[1]) for a, b in zip(port, port[1:])]
        if deltas:
            best = max(deltas, key=lambda x: x[1])
            worst = min(deltas, key=lambda x: x[1])
            stats.best_session_pct = round(best[1], 2)
            stats.best_session_date = best[0]
            stats.worst_session_pct = round(worst[1], 2)
            stats.worst_session_date = worst[0]
        peak_val, peak_date = -1e9, port[0][0]
        max_dd, dd_peak, dd_trough = 0.0, port[0][0], port[0][0]
        for d, v in port:
            if v > peak_val:
                peak_val, peak_date = v, d
            dd = v - peak_val
            if dd < max_dd:
                max_dd, dd_peak, dd_trough = dd, peak_date, d
        if max_dd < 0:
            stats.max_drawdown_pct = round(max_dd, 2)
            stats.drawdown_peak_date = dd_peak
            stats.drawdown_trough_date = dd_trough

    bench_available = any(p.spy_pct is not None for p in points)
    return EquityCurve(points=points, stats=stats, benchmark_available=bench_available)


# ── Run health ─────────────────────────────────────────────────────────

_OK_STATUSES = {"OK", "SKIPPED"}  # SKIPPED includes weekends, holidays, outside-window — not a failure

# Error actions that mean a row is NOT ok even if its status reads OK/SKIPPED.
# Source of truth is experiment_config.ERROR_ACTIONS (the runner uses the same
# set in compute_run_status); we import it so the dashboard can't diverge, and
# fall back to a local copy if experiment_config isn't on the path (e.g. tests
# without the full stack). Keep the members in lockstep with experiment_config.
try:
    from experiment_config import ERROR_ACTIONS  # type: ignore
except Exception:  # pragma: no cover - import fallback
    ERROR_ACTIONS = frozenset(
        {"EXECUTION_ERROR", "ANALYSIS_ERROR", "ABORTED_BREAKER", "ERROR"}
    )


def _row_is_ok(row: dict) -> bool:
    """A run row counts as ok only if its status is OK/SKIPPED (or blank, for
    legacy rows) AND it has no decision whose action is an ERROR_ACTION.

    Guards against the P0 #1 lie: a 6/6-errored day could still carry
    status=OK, which would otherwise inflate runs_consecutive_ok.
    """
    status = (row.get("status") or "").upper()
    if status not in _OK_STATUSES and status != "":
        return False
    counts = row.get("decision_counts") or {}
    if any(counts.get(action) for action in ERROR_ACTIONS):
        return False
    decisions = row.get("decisions") or []
    if any((d.get("action") or "").upper() in ERROR_ACTIONS for d in decisions):
        return False
    return True


def _run_health(history_rows: list[dict]) -> tuple[int, int]:
    """Consecutive successful runs at the tail, total runs.

    last_run.json statuses are uppercase per runner.py: OK | SKIPPED |
    HALTED | (any failure). We treat OK / SKIPPED as healthy, but a row with
    any ERROR_ACTION decision is never counted ok (see _row_is_ok).
    """
    if not history_rows:
        return 0, 0
    total = len(history_rows)
    ok = 0
    for r in reversed(history_rows):
        if _row_is_ok(r):
            ok += 1
        else:
            break
    return ok, total


# ── Ops strip ──────────────────────────────────────────────────────────

def _ops(last_run: dict, safety: Optional[dict], memory_log_path: Optional[Path], artifact_age_seconds: float) -> Ops:
    """Six ops cells. No live /status snapshot exists on disk; we infer from
    the data we DO have (last_run.json + safety_state.json + memory log mtime).
    """
    checks: list[OpsCheck] = []

    status = (last_run.get("status") or "").upper() if last_run else ""
    run_mode = (last_run or {}).get("mode", "paper")
    if status in _OK_STATUSES:
        checks.append(OpsCheck(label="Last run", value=f"{status.lower()}", status="ok"))
    elif status:
        checks.append(OpsCheck(label="Last run", value=status.lower(), status="bad"))
    else:
        checks.append(OpsCheck(label="Last run", value="never run", status="warn"))

    checks.append(OpsCheck(label=f"Alpaca {run_mode}", value="see /status", status="neutral"))

    if memory_log_path and memory_log_path.exists():
        mtime = datetime.fromtimestamp(memory_log_path.stat().st_mtime, tz=timezone.utc)
        age_h = (datetime.now(timezone.utc) - mtime).total_seconds() / 3600
        mem_ok = age_h < 30
        checks.append(OpsCheck(
            label="Memory log",
            value=f"updated {mtime.strftime('%d %b %H:%M')}",
            status="ok" if mem_ok else "warn",
        ))
    else:
        checks.append(OpsCheck(label="Memory log", value="missing", status="bad"))

    if safety:
        halted = bool(safety.get("halted"))
        if halted:
            reason = (safety.get("halt_reason") or "halted")[:32]
            checks.append(OpsCheck(label="Circuit breaker", value=f"tripped · {reason}", status="bad"))
        else:
            peak = safety.get("peak_value")
            peak_s = f" · peak ${peak:,.0f}" if peak else ""
            checks.append(OpsCheck(label="Circuit breaker", value=f"green{peak_s}", status="ok"))
    else:
        checks.append(OpsCheck(label="Circuit breaker", value="state unknown", status="warn"))

    checks.append(OpsCheck(label="Scheduled job", value="Windows Task Scheduler", status="neutral"))

    age_min = int(artifact_age_seconds // 60)
    age_s = int(artifact_age_seconds % 60)
    checks.append(OpsCheck(label="Artifact age", value=f"{age_min}m {age_s:02d}s", status="neutral"))
    return Ops(checks=checks)


# ── Top-level builder ──────────────────────────────────────────────────

def build_artifact(
    run_id: Optional[str] = None,
    *,
    tickers: Optional[Iterable[str]] = None,
    sessions: int = 14,
    now: Optional[datetime] = None,
    config: Optional[dict] = None,
) -> DashboardArtifact:
    """Compose a DashboardArtifact from on-disk inputs.

    Pure: does not write. Use ``build_and_persist`` for the side-effecting
    wrapper that drops latest.json + history.jsonl.
    """
    from . import alerts as alerts_mod
    from . import highlights as highlights_mod

    now = now or datetime.now(timezone.utc)
    state = _state_dir()

    usage = _read_jsonl(state / "llm_usage.jsonl")
    orders_raw = _read_jsonl(state / "orders.jsonl")
    safety = _read_json(state / "safety_state.json")
    last_run = _read_json(state / "last_run.json") or {}
    status_snapshot = _read_json(state / "status.json")

    today_iso = now.astimezone().date().isoformat()
    cost_rollup, _cum_cost = _cost_rollup(usage, today_iso)

    entries = _memory_entries(config)
    if tickers is None:
        # Prefer the runner's WATCHLIST env (single source of truth);
        # fall back to whatever tickers appear in the memory log.
        env_watch = os.environ.get("WATCHLIST", "")
        if env_watch:
            tickers = [t.strip().upper() for t in env_watch.split(",") if t.strip()]
        else:
            tickers = sorted({e.get("ticker") for e in entries if e.get("ticker")})
    tickers = list(tickers)
    grid = _signal_grid(entries, tickers, sessions=sessions)

    history_rows = _read_jsonl(_history_path())
    skip_tax = _skip_taxonomy(history_rows, window_days=7, now=now)
    eq = _equity_curve(_history_path())
    runs_ok, runs_total = _run_health(history_rows)

    holdings = _holdings_from_last_run(last_run, entries, status_snapshot)
    orders_today = _orders_today_from_last_run(last_run, orders_raw, now)
    scorecard = _scorecard(holdings, orders_today, last_run, eq, cost_rollup, runs_ok, runs_total, status_snapshot)

    last_run_at = last_run.get("finished_at") or last_run.get("started_at")
    last_run_status_raw = (last_run.get("status") or "unknown").upper()
    # Map runner statuses to the schema's enum (ok/error/running/unknown).
    if last_run_status_raw in _OK_STATUSES:
        last_run_status = "ok"
    elif last_run_status_raw in ("HALTED", "FAILED"):
        last_run_status = "error"
    else:
        last_run_status = "unknown"

    run_meta = RunMeta(
        run_id=run_id or last_run.get("run_id"),
        last_run_at=_parse_iso(last_run_at),
        next_run_at=None,  # Windows Task Scheduler; no in-process knowledge of next fire
        last_run_status=last_run_status,
        service_healthy=last_run_status != "error" and not (safety or {}).get("halted", False),
    )

    memory_log = None
    try:
        from tradingagents.default_config import DEFAULT_CONFIG  # type: ignore
        memory_log = Path(DEFAULT_CONFIG.get("memory_log_path", "")).expanduser() if DEFAULT_CONFIG.get("memory_log_path") else None
    except Exception:
        pass
    ops = _ops(last_run, safety, memory_log, artifact_age_seconds=0.0)

    artifact = DashboardArtifact(
        generated_at=now,
        run_meta=run_meta,
        scorecard=scorecard,
        narrative=Narrative(),
        highlights=highlights_mod.compute(entries=entries, orders=orders_raw, scorecard=scorecard, signal_grid=grid),
        alerts=alerts_mod.compute(last_run=last_run, scorecard=scorecard, status=None, safety=safety, now=now),
        equity_curve=eq,
        signal_grid=grid,
        holdings=holdings,
        orders=orders_today,
        skip_taxonomy=skip_tax,
        cost_rollup=cost_rollup,
        ops=ops,
    )

    # Narrative is the most expensive — generate last so a failure
    # doesn't lose the rest of the artifact.
    try:
        from . import narrative as narrative_mod
        artifact.narrative = narrative_mod.generate(artifact, config=config)
    except Exception as exc:
        logger.warning("narrative generation failed: %s", exc)
        artifact.narrative = Narrative(text=None)

    return artifact


def _holdings_from_last_run(last_run: dict, memory_entries: list[dict], status_snapshot: Optional[dict] = None) -> list[Holding]:
    """Build holdings from a status snapshot or last_run.positions.

    Source priority: ``status_snapshot`` (state/status.json, written by the
    runner after each daily run) → ``last_run["positions"]`` (if persisted
    inline) → empty list. The status snapshot is preferred because it
    carries the Alpaca-side day_pnl and current_price that last_run lacks.
    """
    positions = []
    if status_snapshot and status_snapshot.get("positions"):
        positions = status_snapshot["positions"]
    elif last_run.get("positions"):
        positions = last_run["positions"]
    if not positions:
        return []
    out: list[Holding] = []
    total_mv = sum(p.get("market_value") or p.get("value") or 0 for p in positions) or 1
    latest_by_ticker = _latest_rating_by_ticker(memory_entries)
    for p in positions:
        ticker = p.get("symbol") or p.get("ticker")
        if not ticker:
            continue
        market_value = float(p.get("market_value") or p.get("value") or 0)
        rating = latest_by_ticker.get(ticker)
        out.append(
            Holding(
                ticker=ticker,
                qty=int(p.get("qty") or 0),
                avg_cost=p.get("avg_cost"),
                last_price=float(p.get("last_price") or p.get("current_price") or 0),
                market_value_usd=market_value,
                day_pnl_usd=p.get("day_pnl"),
                total_pnl_usd=p.get("unrealized_pl") or p.get("total_pnl"),
                weight_pct=round((market_value / total_mv) * 100, 1) if total_mv else 0.0,
                rating=rating,
                rating_label=_rating_label(rating),
            )
        )
    return out


def _latest_rating_by_ticker(entries: list[dict]) -> dict[str, int]:
    """Most-recent integer rating per ticker, keyed by date from the memory log."""
    out: dict[str, tuple[str, int]] = {}
    for e in entries:
        t = e.get("ticker")
        if not t:
            continue
        r = _rating_str_to_int(e.get("rating"))
        if r is None:
            continue
        d = e.get("date") or e.get("trade_date") or ""
        prev = out.get(t)
        if prev is None or d > prev[0]:
            out[t] = (d, r)
    return {t: v[1] for t, v in out.items()}


_RATING_LABELS = {5: "BUY", 4: "BUY", 3: "HOLD", 2: "REDUCE", 1: "AVOID"}

_RATING_STR_TO_INT = {
    "buy":         5,
    "overweight":  4,
    "hold":        3,
    "underweight": 2,
    "sell":        1,
}


def _rating_label(rating: Optional[int]) -> Optional[str]:
    if rating is None:
        return None
    return _RATING_LABELS.get(rating)


def _rating_str_to_int(rating: Any) -> Optional[int]:
    """Map a 5-tier rating string from the memory log to 1..5.

    Accepts a string ('Buy', 'Overweight', etc., case-insensitive) or an int
    that's already 1..5. Anything else returns None.
    """
    if isinstance(rating, int) and 1 <= rating <= 5:
        return rating
    if isinstance(rating, str):
        return _RATING_STR_TO_INT.get(rating.strip().lower())
    return None


def _orders_today_from_last_run(last_run: dict, orders_raw: list[dict], now: datetime) -> list[Order]:
    """Build today's order strip by joining last_run.decisions[] with orders.jsonl.

    last_run.decisions[] is the authoritative list of per-ticker outcomes
    (BUY / SELL / HOLD / SKIP_DUPLICATE / ANALYSIS_ERROR / EXECUTION_ERROR).
    orders.jsonl holds the Alpaca submissions (PENDING → SUBMITTED) with qty.
    We render one row per decision, in decision order, in the SOP's three
    kinds (BUY/SELL/SKIP). Errors and HOLD render as SKIP with the action
    name in the reason column.
    """
    decisions = last_run.get("decisions") or []
    if not decisions:
        return []

    # Find this run's orders, keyed by ticker.
    run_id = last_run.get("run_id")
    orders_by_ticker: dict[str, dict] = {}
    for o in orders_raw:
        if run_id and o.get("run_id") != run_id:
            continue
        t = o.get("ticker")
        if not t:
            continue
        # Prefer the latest status (SUBMITTED beats PENDING).
        prior = orders_by_ticker.get(t)
        if prior is None or (o.get("ts") or "") > (prior.get("ts") or ""):
            orders_by_ticker[t] = o

    when_default = (last_run.get("finished_at") or last_run.get("started_at") or "")[11:19]

    out: list[Order] = []
    for d in decisions:
        ticker = d.get("ticker") or d.get("symbol") or "?"
        action = (d.get("action") or "").upper()
        signal = (d.get("signal") or "").upper()
        order_row = orders_by_ticker.get(ticker)

        when = (order_row.get("ts") if order_row else "")[11:19] if order_row else when_default
        qty = order_row.get("qty") if order_row else None
        price = order_row.get("filled_avg_price") or order_row.get("price") if order_row else None

        if action in ("BUY", "SELL"):
            kind: str = action
            reason = f"signal {signal.lower()} · {order_row.get('status', '').lower() if order_row else 'no order row'}"
        elif action == "HOLD":
            kind = "SKIP"
            reason = "agent rated HOLD"
        elif action == "SKIP_DUPLICATE":
            kind = "SKIP"
            reason = f"duplicate {signal.lower()} signal" if signal else "duplicate signal"
        elif action == "ANALYSIS_ERROR":
            kind = "SKIP"
            err = (d.get("error") or "")[:60]
            reason = f"analysis error{(' · ' + err) if err else ''}"
        elif action == "EXECUTION_ERROR":
            kind = "SKIP"
            err = (d.get("error") or "")[:60]
            reason = f"execution error{(' · ' + err) if err else ''}"
        elif action in ("HALTED", "ABORTED_BREAKER"):
            kind = "SKIP"
            reason = "circuit breaker tripped"
        else:
            kind = "SKIP"
            reason = action.lower().replace("_", " ") if action else "no action"

        out.append(
            Order(
                when=when or "—",
                kind=kind,  # type: ignore[arg-type]
                ticker=ticker,
                qty=int(qty) if qty is not None else None,
                price=float(price) if price not in (None, "") else None,
                reason=reason,
            )
        )
    return out


_INCEPTION_VALUE_DEFAULT = 100_000.0


def _scorecard(
    holdings: list[Holding],
    orders_today: list[Order],
    last_run: dict,
    eq: EquityCurve,
    cost: CostRollup,
    runs_ok: int,
    runs_total: int,
    status_snapshot: Optional[dict] = None,
) -> Scorecard:
    """Compose the six scorecard tiles from last_run.json + status snapshot.

    Portfolio value priority: status_snapshot["portfolio_value"] → last_run.end_value
    Cash priority: status_snapshot["cash"] → derived from portfolio - holdings_mv
    """
    portfolio_value = 0.0
    cash = 0.0
    if status_snapshot:
        portfolio_value = float(status_snapshot.get("portfolio_value") or 0.0)
        cash = float(status_snapshot.get("cash") or 0.0)
    if not portfolio_value:
        portfolio_value = float(last_run.get("end_value") or last_run.get("start_value") or 0.0)
    if not portfolio_value and holdings:
        portfolio_value = sum(h.market_value_usd for h in holdings)

    inception_value = float(os.environ.get("TRADINGAGENTS_INCEPTION_VALUE", _INCEPTION_VALUE_DEFAULT))
    inception_pnl = portfolio_value - inception_value
    inception_pct = (inception_pnl / inception_value) * 100 if inception_value else 0.0

    day_pnl = float(last_run.get("pnl") or 0.0)
    day_pct = (day_pnl / portfolio_value) * 100 if portfolio_value else 0.0

    # SPY day pct from the last two history rows, if present.
    spy = None
    if len(eq.points) >= 2 and eq.points[-1].spy_pct is not None and eq.points[-2].spy_pct is not None:
        spy = round(eq.points[-1].spy_pct - eq.points[-2].spy_pct, 2)

    holdings_mv = sum(h.market_value_usd for h in holdings)
    deployed_pct = (holdings_mv / portfolio_value * 100) if portfolio_value else 0.0
    if not cash and portfolio_value:
        cash = max(0.0, portfolio_value - holdings_mv)

    # Signal counts from the run's decisions
    decisions = last_run.get("decisions") or []
    signals_buy = sum(1 for d in decisions if (d.get("signal") or "").upper() == "BUY")
    signals_sell = sum(1 for d in decisions if (d.get("signal") or "").upper() == "SELL")
    acted = sum(1 for o in orders_today if o.kind in ("BUY", "SELL"))
    skipped = sum(1 for o in orders_today if o.kind == "SKIP")

    return Scorecard(
        portfolio_value_usd=round(portfolio_value, 2),
        inception_pnl_usd=round(inception_pnl, 2),
        inception_pnl_pct=round(inception_pct, 2),
        day_pnl_usd=round(day_pnl, 2),
        day_pnl_pct=round(day_pct, 2),
        spy_day_pct=spy,
        deployed_pct=round(deployed_pct, 1),
        cash_usd=round(cash, 2),
        open_positions=sum(1 for h in holdings if h.qty > 0),
        signals_buy=signals_buy,
        signals_sell=signals_sell,
        signals_acted=acted,
        signals_skipped=skipped,
        llm_cost_today_usd=cost.today_usd,
        llm_cost_7d_avg_usd=cost.avg_7d_usd,
        llm_cost_cum_usd=cost.cum_inception_usd,
        runs_consecutive_ok=runs_ok,
        runs_consecutive_total=runs_total,
    )


def _parse_iso(s: Any) -> Optional[datetime]:
    if not s:
        return None
    if isinstance(s, datetime):
        return s
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def build_and_persist(
    run_id: Optional[str] = None,
    *,
    tickers: Optional[Iterable[str]] = None,
    config: Optional[dict] = None,
) -> Path:
    """Build the artifact and write it atomically.

    Also appends a one-line summary to ``state/dashboard/history.jsonl``
    so the equity curve has fresh data on the next run. Safe to call
    inside a try/except in the runner — never raises beyond what the
    inputs themselves cause.
    """
    artifact = build_artifact(run_id=run_id, tickers=tickers, config=config)

    out_path = _artifact_path()
    payload = json.loads(artifact.model_dump_json())
    _atomic_write_json(out_path, payload)

    last_run = _read_json(_state_dir() / "last_run.json") or {}
    decision_counts = _summarise_decisions(last_run.get("decisions") or [])

    history_line = {
        "run_id": run_id,
        "generated_at": payload["generated_at"],
        "date": payload["generated_at"][:10],
        "status": payload["run_meta"]["last_run_status"],
        "portfolio_value": artifact.scorecard.portfolio_value_usd,
        "portfolio_pct": artifact.scorecard.inception_pnl_pct,
        "spy_pct": artifact.scorecard.spy_day_pct,
        "day_pnl": artifact.scorecard.day_pnl_usd,
        "day_pnl_pct": artifact.scorecard.day_pnl_pct,
        "cost_usd": artifact.cost_rollup.today_usd,
        "decision_counts": decision_counts,
    }
    with open(_history_path(), "a", encoding="utf-8") as f:
        f.write(json.dumps(history_line, default=_json_default) + "\n")

    return out_path
