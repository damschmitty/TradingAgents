"""Daily benchmark prices via yfinance with disk cache.

The aggregator calls ``ensure_prices(tickers, start_date)`` once per run.
Prices land in ``state/dashboard/prices.jsonl`` — one row per (date, symbol).
The browser never calls yfinance.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import date, datetime
from pathlib import Path
from typing import Iterable, Optional

logger = logging.getLogger(__name__)


def _prices_path() -> Path:
    state = Path(os.environ.get("TRADING_STATE_DIR") or os.environ.get("TRADINGAGENTS_STATE_DIR", "state"))
    p = state / "dashboard" / "prices.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _load_existing() -> dict[tuple[str, str], float]:
    path = _prices_path()
    if not path.exists():
        return {}
    out: dict[tuple[str, str], float] = {}
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                out[(row["symbol"], row["date"])] = float(row["close"])
            except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                continue
    return out


def _append_new(new_rows: list[dict]) -> None:
    if not new_rows:
        return
    path = _prices_path()
    with open(path, "a", encoding="utf-8") as f:
        for r in new_rows:
            f.write(json.dumps(r) + "\n")


def ensure_prices(symbols: Iterable[str], start_iso: str, *, end_iso: Optional[str] = None) -> dict[tuple[str, str], float]:
    """Fetch any missing (symbol, date) closes, append to disk, return full map.

    Best-effort: if yfinance is unavailable or rate-limits, we log and
    return whatever's already cached. The aggregator treats missing
    benchmark data as ``benchmark_available=False``, which the template
    handles via the "no benchmark" state.
    """
    existing = _load_existing()
    today = end_iso or date.today().isoformat()

    new_rows: list[dict] = []
    try:
        import yfinance as yf  # type: ignore
    except Exception as exc:
        logger.warning("yfinance unavailable (%s); using cached prices only", exc)
        return existing

    for sym in symbols:
        have_dates = {d for (s, d) in existing if s == sym}
        try:
            df = yf.Ticker(sym).history(start=start_iso, end=today, interval="1d")
        except Exception as exc:
            logger.warning("yfinance fetch %s failed: %s", sym, exc)
            continue
        if df is None or df.empty:
            continue
        for ts, row in df.iterrows():
            d = ts.date().isoformat() if hasattr(ts, "date") else str(ts)[:10]
            if d in have_dates:
                continue
            close = float(row.get("Close", 0) or 0)
            if close <= 0:
                continue
            entry = {"symbol": sym, "date": d, "close": close}
            new_rows.append(entry)
            existing[(sym, d)] = close

    _append_new(new_rows)
    return existing


def spy_pct_curve(start_iso: str) -> list[tuple[str, float]]:
    """Return [(date, pct_from_start)] for SPY using cached + fetched prices."""
    prices = ensure_prices(["SPY"], start_iso)
    spy = sorted(((d, c) for (s, d), c in prices.items() if s == "SPY"), key=lambda x: x[0])
    if not spy:
        return []
    base = spy[0][1]
    return [(d, (c - base) / base * 100) for d, c in spy]
