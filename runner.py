"""
runner.py — single daily pass over the watchlist.

Called by service.py (FastAPI) and by Windows Task Scheduler (via curl).
Returns a JSON-serialisable summary dict; also writes state/last_run.json.

Codex corrections folded in:
- 5-tier rating mapping (Buy/Overweight → BUY, Hold → HOLD, Underweight/Sell → SELL)
- ET-aware date (et_today()), runner refuses to act outside ET window
- TradingAgents config: checkpoint_enabled=True so a crashed run can resume
- Journal reconciliation at startup (asks Alpaca about pending orders from prior crash)
- selected_analysts = ["market", "social", "news", "fundamentals"] (the only valid set)
"""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime
from pathlib import Path

from loguru import logger

from experiment_config import (
    LAST_RUN_FILE,
    LOGS_DIR,
    TRADING_MODE,
    WATCHLIST,
    et_now,
    et_today,
    paper_only_check,
)
from broker.alpaca_executor import AlpacaExecutor
from safety import order_journal
from safety.circuit_breaker import CircuitBreaker
from tradingagents.runtime_warnings import clear as clear_data_warnings, take_warnings

# ── Logging setup ────────────────────────────────────────────────────
logger.add(
    LOGS_DIR / "runner_{time:YYYY-MM-DD}.log",
    rotation="1 day",
    retention="90 days",
    enqueue=True,
)

# ── 5-tier signal mapping (Codex finding #1) ─────────────────────────
# TradingAgents' signal_processing.parse_rating returns one of:
#   Buy / Overweight / Hold / Underweight / Sell
_RATING_MAP = {
    "BUY": "BUY",
    "OVERWEIGHT": "BUY",
    "HOLD": "HOLD",
    "UNDERWEIGHT": "SELL",
    "SELL": "SELL",
}


def _normalize_signal(processed_signal: str | None, raw_decision: str | None = None) -> str:
    """Map TradingAgents 5-tier rating → BUY/SELL/HOLD. Default HOLD on ambiguity."""
    key = (processed_signal or "").strip().upper()
    if key in _RATING_MAP:
        return _RATING_MAP[key]
    # Fallback: scan for whole-word tokens (in case provider wraps the rating)
    haystack = f"{key} {(raw_decision or '').upper()}"
    for token, mapped in _RATING_MAP.items():
        if re.search(rf"\b{token}\b", haystack):
            return mapped
    return "HOLD"


# ── ET window guard ──────────────────────────────────────────────────
# Belt-and-braces against scheduler firing at the wrong wall-clock time.
ET_WINDOW_START = (15, 0)   # 15:00 ET
ET_WINDOW_END   = (15, 59)  # 15:59 ET (extends past 15:30 to allow late triggers)


def _within_et_window(now=None) -> bool:
    n = now or et_now()
    return (
        ET_WINDOW_START <= (n.hour, n.minute) <= ET_WINDOW_END
    )


# ── TradingAgents pipeline factory ───────────────────────────────────
def _build_graph():
    """Construct TradingAgentsGraph using the only valid analyst set."""
    from tradingagents.default_config import DEFAULT_CONFIG
    from tradingagents.graph.trading_graph import TradingAgentsGraph

    config = {
        **DEFAULT_CONFIG,
        # checkpoint_enabled also picked up via TRADINGAGENTS_CHECKPOINT_ENABLED
        # in env, but we set it explicitly here to be safe.
        "checkpoint_enabled": True,
    }
    return TradingAgentsGraph(
        selected_analysts=["market", "social", "news", "fundamentals"],
        config=config,
        debug=False,
    )


# ── Per-ticker analysis ──────────────────────────────────────────────
def _analyse_ticker(graph, ticker: str, trade_date: str) -> dict:
    """Run TradingAgents for one ticker. Returns {signal, raw_decision, plan}."""
    final_state, processed_signal = graph.propagate(ticker, trade_date)
    raw_decision = final_state.get("final_trade_decision", "")
    investment_plan = final_state.get("investment_plan", "")
    signal = _normalize_signal(processed_signal, raw_decision)

    # Record the path of the per-ticker state log TradingAgents wrote
    # (default_config: results_dir = ~/.tradingagents/logs)
    from tradingagents.default_config import DEFAULT_CONFIG
    state_log_path = (
        Path(DEFAULT_CONFIG["results_dir"])
        / ticker
        / "TradingAgentsStrategy_logs"
        / f"full_states_log_{trade_date}.json"
    )

    return {
        "signal": signal,
        "raw_processed_signal": processed_signal or "",
        "raw_decision": raw_decision[:2000],
        "investment_plan": investment_plan[:1000],
        "state_log_path": str(state_log_path),
    }


# ── Main entry ───────────────────────────────────────────────────────
def run_daily(run_id: str | None = None, *, ignore_window: bool = False) -> dict:
    """One pass over WATCHLIST. Called by FastAPI / cron / dry-run.

    Args:
        run_id: short id stamped onto every order's client_order_id.
                If None, generated here. Pass a value when called from FastAPI.
        ignore_window: dry-run flag — skip the ET window guard.
    """
    paper_only_check()
    run_id = run_id or uuid.uuid4().hex[:8]
    # Exposed to the LLM cost recorder in tradingagents.llm_clients.openai_client
    # so per-call token usage in state/llm_usage.jsonl is attributed to this run.
    import os as _os
    _os.environ["TRADINGAGENTS_RUN_ID"] = run_id
    trade_date = str(et_today())
    started_at = et_now().isoformat()

    logger.info("═══ Run {} | {} | mode={} ═══", run_id, trade_date, TRADING_MODE.upper())

    # ── ET window guard ─────────────────────────────────────────────
    if not ignore_window and not _within_et_window():
        n = et_now()
        msg = f"refusing to run outside ET window: now={n.strftime('%H:%M')} ET"
        logger.warning(msg)
        return {
            "run_id": run_id, "status": "SKIPPED",
            "reason": "outside_et_window", "et_now": n.isoformat(),
            "date": trade_date,
        }

    # ── Boot executor + breaker ─────────────────────────────────────
    executor = AlpacaExecutor()

    # Reconcile any pending orders from a prior crashed run.
    reconciled = order_journal.reconcile(executor)
    if reconciled:
        logger.warning("reconciled {} pending order(s) from prior run", len(reconciled))

    breaker = CircuitBreaker(executor)
    start_value = executor.get_account_value()
    logger.info("Account start value: ${:,.2f}", start_value)

    if not breaker.check(start_value):
        return {
            "run_id": run_id, "status": "HALTED",
            "reason": "circuit_breaker_already_tripped",
            "halt_reason": breaker.halt_reason(),
            "date": trade_date, "mode": TRADING_MODE,
        }

    # ── Market open + calendar check ────────────────────────────────
    market = executor.market_state()
    if not market["trading_today"]:
        logger.info("Market not trading today (holiday) — skip.")
        return {
            "run_id": run_id, "status": "SKIPPED",
            "reason": "market_holiday", "date": trade_date,
            "mode": TRADING_MODE, "market": market,
        }
    if not market["is_open_now"]:
        logger.info("Market not open right now — skip until next session.")
        return {
            "run_id": run_id, "status": "SKIPPED",
            "reason": "market_closed", "date": trade_date,
            "mode": TRADING_MODE, "market": market,
        }

    # ── Build TradingAgents pipeline ────────────────────────────────
    graph = _build_graph()

    # ── Per-ticker ──────────────────────────────────────────────────
    decisions: list[dict] = []
    for ticker in WATCHLIST:
        if not breaker.check(start_value):
            logger.critical("Mid-run circuit breaker tripped — stopping.")
            decisions.append({"ticker": ticker, "action": "ABORTED_BREAKER"})
            break

        # Reset the silent-failure collector before each ticker so the
        # warnings we attach to this ticker's record only describe its run.
        clear_data_warnings()

        logger.info("Analysing {}…", ticker)
        try:
            analysis = _analyse_ticker(graph, ticker, trade_date)
        except Exception as e:
            logger.exception("{}: analysis failed", ticker)
            err_record = {"ticker": ticker, "action": "ANALYSIS_ERROR", "error": str(e)[:300]}
            ticker_warnings = take_warnings()
            if ticker_warnings:
                err_record["data_warnings"] = ticker_warnings
            decisions.append(err_record)
            continue

        # Collect any silent-failure warnings that fired during analysis
        # (Reddit 403, StockTwits down, StockStats indicator failed, etc.).
        ticker_warnings = take_warnings()
        if ticker_warnings:
            logger.warning(
                "{}: {} data-quality warning(s) during analysis: {}",
                ticker,
                len(ticker_warnings),
                sorted({w["kind"] for w in ticker_warnings}),
            )

        signal = analysis["signal"]
        logger.info("{}: signal={} (raw={!r})", ticker, signal, analysis["raw_processed_signal"])

        try:
            result = executor.execute_signal(
                symbol=ticker,
                signal=signal,
                run_id=run_id,
                reason=analysis["raw_decision"],
                raw_rating=analysis["raw_processed_signal"],
            )
        except Exception as e:
            logger.exception("{}: execution failed", ticker)
            result = {"symbol": ticker, "action": "EXECUTION_ERROR", "error": str(e)[:300]}

        result["ticker"] = ticker
        result["signal"] = signal
        result["raw_processed_signal"] = analysis["raw_processed_signal"]
        result["state_log_path"] = analysis["state_log_path"]
        if ticker_warnings:
            result["data_warnings"] = ticker_warnings
        decisions.append(result)

    # ── Wrap up ─────────────────────────────────────────────────────
    end_value = executor.get_account_value()

    # Roll up data-quality warnings across all tickers so the dashboard can
    # render a single "today's run had N data issues across M tickers" line
    # without re-scanning every decision record.
    all_warnings: list[dict] = []
    warnings_by_kind: dict[str, int] = {}
    for d in decisions:
        for w in d.get("data_warnings", []):
            entry = {"ticker": d.get("ticker"), **w}
            all_warnings.append(entry)
            warnings_by_kind[w["kind"]] = warnings_by_kind.get(w["kind"], 0) + 1

    summary = {
        "run_id": run_id,
        "status": "OK",
        "date": trade_date,
        "started_at": started_at,
        "finished_at": et_now().isoformat(),
        "mode": TRADING_MODE,
        "start_value": round(start_value, 2),
        "end_value": round(end_value, 2),
        "pnl": round(end_value - start_value, 2),
        "reconciled_pending": reconciled,
        "decisions": decisions,
        "data_warnings": all_warnings,
        "data_warnings_count": len(all_warnings),
        "data_warnings_by_kind": warnings_by_kind,
    }

    if all_warnings:
        logger.warning(
            "Run {}: {} data-quality warning(s) across {} ticker(s) — kinds: {}",
            run_id,
            len(all_warnings),
            sum(1 for d in decisions if d.get("data_warnings")),
            warnings_by_kind,
        )

    LAST_RUN_FILE.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")

    # Status snapshot for the dashboard — written once per run so /dashboard
    # can read holdings + cash without calling Alpaca on every request.
    try:
        acct = executor._get_account()
        positions = executor._get_positions()
        snapshot = {
            "as_of": et_now().isoformat(),
            "portfolio_value": float(acct.portfolio_value),
            "cash": float(acct.cash),
            "equity": float(acct.equity),
            "last_equity": float(getattr(acct, "last_equity", acct.equity)),
            "day_pnl": float(acct.equity) - float(getattr(acct, "last_equity", acct.equity)),
            "positions": [
                {
                    "symbol": p.symbol,
                    "qty": float(p.qty),
                    "avg_cost": float(getattr(p, "avg_entry_price", 0) or 0),
                    "last_price": float(getattr(p, "current_price", 0) or 0),
                    "market_value": float(p.market_value),
                    "day_pnl": float(getattr(p, "unrealized_intraday_pl", 0) or 0),
                    "total_pnl": float(p.unrealized_pl),
                }
                for p in positions
            ],
        }
        from experiment_config import STATE_DIR
        (STATE_DIR / "status.json").write_text(json.dumps(snapshot, indent=2, default=str), encoding="utf-8")
    except Exception:
        logger.exception("status snapshot failed (non-fatal)")

    # Build the dashboard artifact. Wrapped so a dashboard hiccup never
    # propagates back into the trading run summary.
    try:
        from trading_experiment.dashboard.aggregator import build_and_persist
        build_and_persist(run_id)
    except Exception:
        logger.exception("dashboard aggregator failed (non-fatal)")

    logger.info("Run {} complete. PnL: ${:,.2f}", run_id, summary["pnl"])
    return summary


if __name__ == "__main__":
    import sys
    # CLI dry-run: ignore the ET window guard so we can test outside trading hours.
    ignore = "--ignore-window" in sys.argv
    result = run_daily(ignore_window=ignore)
    print(json.dumps(result, indent=2, default=str))
    sys.exit(0 if result.get("status") in ("OK", "SKIPPED") else 1)
