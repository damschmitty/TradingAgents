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
import shutil
import signal
import uuid
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, Header, HTTPException, status
from loguru import logger

from experiment_config import (
    LAST_RUN_FILE,
    SAFETY_STATE_FILE,
    STATE_DIR,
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

RUN_LOCK = asyncio.Lock()

# Graceful-shutdown signal — set by OS signal handlers registered in lifespan.
_shutdown = asyncio.Event()

# git SHA captured ONCE at import; "unknown" on any failure. Used by /healthz so
# operators can confirm the live worker is running the deployed code. Read
# straight from .git rather than shelling out to `git` — the LocalSystem service
# has no git on its PATH, which is why the subprocess form always returned
# "unknown".
def _read_git_sha() -> str:
    try:
        git_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".git")
        with open(os.path.join(git_dir, "HEAD"), "r", encoding="utf-8") as f:
            head = f.read().strip()
        if not head.startswith("ref:"):
            return head[:12] if head else "unknown"  # detached HEAD = raw SHA
        ref = head[4:].strip()
        ref_path = os.path.join(git_dir, *ref.split("/"))
        if os.path.exists(ref_path):
            with open(ref_path, "r", encoding="utf-8") as f:
                return f.read().strip()[:12]
        packed = os.path.join(git_dir, "packed-refs")  # ref may be packed
        if os.path.exists(packed):
            with open(packed, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith(("#", "^")) and line.endswith(ref):
                        return line.split()[0][:12]
        return "unknown"
    except Exception:
        return "unknown"


_GIT_SHA = _read_git_sha()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup: register graceful-shutdown signal handlers + reconcile-on-boot.
    Shutdown: best-effort drain of any in-flight run before the loop exits so
    NSSM sees a clean stop instead of killing a mid-trade worker."""
    loop = asyncio.get_running_loop()
    for _sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        _sig = getattr(signal, _sig_name, None)
        if _sig is None:
            continue
        try:
            loop.add_signal_handler(_sig, _shutdown.set)
        except (NotImplementedError, ValueError):
            # add_signal_handler is unsupported on Windows event loops / off-thread.
            pass

    # Reconcile-on-boot: a restart immediately heals the order journal so a filled
    # order from a prior (crashed/restarted) run isn't left dangling. Fully guarded
    # and run off-thread so a slow/broken Alpaca never blocks service startup.
    try:
        from safety import order_journal
        from broker.alpaca_executor import AlpacaExecutor

        await asyncio.to_thread(order_journal.reconcile, AlpacaExecutor())
    except Exception:
        logger.exception("reconcile-on-boot failed (non-fatal)")

    yield

    # Best-effort drain on shutdown.
    try:
        await asyncio.wait_for(RUN_LOCK.acquire(), timeout=10)
        RUN_LOCK.release()
    except (asyncio.TimeoutError, TimeoutError):
        logger.warning("shutdown drain: run still in progress after 10s; exiting anyway")


app = FastAPI(
    title="trading-experiment service",
    docs_url=None,
    redoc_url=None,
    lifespan=lifespan,
)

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


# ── /healthz — liveness + business probe ────────────────────────────
@app.get("/healthz")
async def healthz() -> dict:
    """Liveness + business probe. No auth so DeerFlow skill can probe before /run.

    Every read below is independently wrapped so a single broken state file can
    never turn /healthz into a 500 — the probe must stay green-or-degraded, never
    error, so the supervisor can always reach it.
    """
    out: dict = {"ok": True, "mode": TRADING_MODE, "git_sha": _GIT_SHA}

    try:
        import runner

        out["runner_module_mtime"] = os.path.getmtime(runner.__file__)
    except Exception as e:
        out["runner_module_mtime_error"] = str(e)[:200]

    try:
        if LAST_RUN_FILE.exists():
            _lr = json.loads(LAST_RUN_FILE.read_text(encoding="utf-8"))
            out["last_run_status"] = _lr.get("status")
            out["last_run_finished_at"] = _lr.get("finished_at")
    except Exception as e:
        out["last_run_error"] = str(e)[:200]

    try:
        if SAFETY_STATE_FILE.exists():
            _ss = json.loads(SAFETY_STATE_FILE.read_text(encoding="utf-8"))
            out["breaker_halted"] = _ss.get("halted")
            out["breaker_reason"] = _ss.get("halt_reason")
    except Exception as e:
        out["breaker_error"] = str(e)[:200]

    try:
        out["disk_free_gb"] = shutil.disk_usage(STATE_DIR).free // 1024**3
    except Exception as e:
        out["disk_free_error"] = str(e)[:200]

    return out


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
    run_id = uuid.uuid4().hex[:8]
    try:
        await asyncio.wait_for(RUN_LOCK.acquire(), timeout=300)
    except asyncio.TimeoutError:
        raise HTTPException(
            status_code=409, detail="another run held the lock >5min; aborted"
        )
    try:
        from runner import run_daily

        result = await asyncio.to_thread(run_daily, run_id, ignore_window=ignore_window)
        if result.get("status") in {"FAILED", "HALTED", "DEGRADED", "INFRA_ERROR"}:
            raise HTTPException(status_code=503, detail=result)
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("run_daily crashed (run_id={})", run_id)
        raise HTTPException(status_code=500, detail=f"run failed: {e}")
    finally:
        RUN_LOCK.release()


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
