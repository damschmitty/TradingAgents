"""
service.py — FastAPI HTTP wrapper for the trading runtime.

Endpoints:
  GET  /healthz   — liveness probe (no auth)
  POST /run       — trigger run_daily() (X-Token gated, single-flight)
  GET  /status    — Alpaca account + last_run.json (X-Token gated)

Codex corrections folded in:
  - asyncio.Lock for single-flight on /run (409 if a run is in progress)
  - run_daily executed via asyncio.to_thread so the event loop stays unblocked
  - /status returns degraded JSON instead of 500 if Alpaca is unreachable
  - day_pnl computed as (equity - last_equity), the actual day P&L
  - paper_only_check() runs at module import — service refuses to start in
    live mode without ALLOW_LIVE_TRADING=1
  - Bind to 127.0.0.1 only; never 0.0.0.0
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from typing import Optional

from fastapi import FastAPI, Header, HTTPException, status
from loguru import logger

from experiment_config import (
    LAST_RUN_FILE,
    TRADING_MODE,
    TRADING_SERVICE_TOKEN,
    paper_only_check,
)

# Hard gate at import time — refuses to load if mode=live without acknowledgement.
paper_only_check()

if not TRADING_SERVICE_TOKEN or len(TRADING_SERVICE_TOKEN) < 16:
    raise RuntimeError(
        "TRADING_SERVICE_TOKEN missing or too short (need ≥16 chars). Check .env."
    )

app = FastAPI(title="trading-experiment service", docs_url=None, redoc_url=None)
RUN_LOCK = asyncio.Lock()

# Monitoring dashboard at /dashboard. Unauthenticated by intention — service
# binds 127.0.0.1 only (see uvicorn startup), so localhost-only access is the
# security boundary. The token-gated /run + /status remain unchanged.
try:
    from trading_experiment.dashboard import router as _dashboard_router, mount_static as _mount_dashboard_static
    app.include_router(_dashboard_router, prefix="/dashboard")
    _mount_dashboard_static(app, prefix="/dashboard/static")
except Exception as _dash_exc:
    logger.warning("dashboard not mounted: {}", _dash_exc)


def _auth(x_token: Optional[str]) -> None:
    if not x_token or x_token != TRADING_SERVICE_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")


# ── /healthz — liveness ─────────────────────────────────────────────
@app.get("/healthz")
async def healthz() -> dict:
    """Liveness probe. No auth so DeerFlow skill can probe before /run."""
    return {"ok": True, "mode": TRADING_MODE}


# ── /run — trigger daily run (single-flight) ────────────────────────
@app.post("/run")
async def run(
    x_token: Optional[str] = Header(default=None, alias="X-Token"),
    ignore_window: bool = False,
) -> dict:
    """Trigger run_daily.

    Query param `ignore_window=true` bypasses the ET window guard. Use ONLY for
    operator-initiated dry-runs (e.g. validating the pipeline mid-day during market
    hours). The Alpaca clock + calendar checks still apply, so live orders won't
    submit when the market is closed.
    """
    _auth(x_token)
    if RUN_LOCK.locked():
        raise HTTPException(status_code=409, detail="another run is in progress")
    run_id = uuid.uuid4().hex[:8]
    async with RUN_LOCK:
        from runner import run_daily
        try:
            return await asyncio.to_thread(run_daily, run_id, ignore_window=ignore_window)
        except Exception as e:
            logger.exception("run_daily crashed (run_id={})", run_id)
            raise HTTPException(status_code=500, detail=f"run failed: {e}")


# ── /status — Alpaca account + last_run snapshot ────────────────────
@app.get("/status")
async def get_status(x_token: Optional[str] = Header(default=None, alias="X-Token")) -> dict:
    _auth(x_token)

    # Alpaca section — degrade gracefully if unreachable.
    account_block: dict
    positions_block: list
    market_block: Optional[dict] = None
    alpaca_error: Optional[str] = None
    try:
        from broker.alpaca_executor import AlpacaExecutor
        executor = AlpacaExecutor()
        acct = executor._get_account()      # already retried
        positions = executor._get_positions()
        # Real day P&L = equity - last_equity (Alpaca exposes last_equity = prior close)
        equity = float(acct.equity)
        last_equity = float(getattr(acct, "last_equity", equity))
        account_block = {
            "portfolio_value": float(acct.portfolio_value),
            "cash": float(acct.cash),
            "buying_power": float(acct.buying_power),
            "equity": equity,
            "last_equity": last_equity,
            "day_pnl": equity - last_equity,
        }
        positions_block = [
            {
                "symbol": p.symbol,
                "qty": float(p.qty),
                "value": float(p.market_value),
                "pnl_pct": float(p.unrealized_plpc),
                "unrealized_pl": float(p.unrealized_pl),
            }
            for p in positions
        ]
        try:
            market_block = executor.market_state()
        except Exception as e:
            market_block = {"error": str(e)[:200]}
    except Exception as e:
        logger.warning("status: Alpaca section failed: {}", e)
        account_block = {"error": str(e)[:200]}
        positions_block = []

    # last_run.json section — best-effort
    last_run = {}
    if LAST_RUN_FILE.exists():
        try:
            last_run = json.loads(LAST_RUN_FILE.read_text(encoding="utf-8"))
        except Exception as e:
            last_run = {"error": f"unreadable last_run.json: {e}"}

    return {
        "mode": TRADING_MODE,
        "account": account_block,
        "positions": positions_block,
        "market": market_block,
        "last_run": last_run,
    }
