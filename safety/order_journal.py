"""
safety/order_journal.py — append-only journal of every trade intent.

Codex flagged that without a durable per-order journal, a crash mid-run
leaves ambiguous state ("did the order land?"). This journal writes
BEFORE and AFTER each Alpaca submission so reconciliation is possible.

Each line is one JSON object. Status values:
  PENDING   — about to submit (written before submit_order)
  SUBMITTED — submit_order returned (written after, with order_id)
  FAILED    — submit_order raised
  RECONCILED_FILLED  — reconcile() found the order filled at Alpaca
  RECONCILED_CANCELED — reconcile() found the order canceled
  RECONCILED_NOTFOUND — Alpaca has no record (assume never landed)
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Iterator, Optional

from loguru import logger

from experiment_config import ORDER_JOURNAL_FILE, et_now, et_today


@dataclass
class JournalEntry:
    ts: str                       # ISO ET timestamp
    trade_date: str               # ET date the run was for
    run_id: str
    ticker: str
    intent: str                   # BUY | SELL | HOLD
    client_order_id: str
    alpaca_order_id: Optional[str] = None
    status: str = "PENDING"
    qty: Optional[float] = None
    error: Optional[str] = None


def _append_atomic(entry: JournalEntry) -> None:
    """Append a single line with fsync — durable across crashes."""
    line = json.dumps(asdict(entry), default=str) + "\n"
    # Open in append+binary mode to guarantee atomic single write on POSIX/Windows.
    with open(ORDER_JOURNAL_FILE, "ab") as f:
        f.write(line.encode("utf-8"))
        f.flush()
        os.fsync(f.fileno())


def write(entry: JournalEntry) -> None:
    _append_atomic(entry)
    logger.debug("journal: {} {} {}", entry.status, entry.ticker, entry.client_order_id)


def make_entry(*, run_id: str, ticker: str, intent: str, client_order_id: str,
               status: str = "PENDING", **extra) -> JournalEntry:
    return JournalEntry(
        ts=et_now().isoformat(),
        trade_date=str(et_today()),
        run_id=run_id,
        ticker=ticker,
        intent=intent,
        client_order_id=client_order_id,
        status=status,
        **extra,
    )


def read_all() -> Iterator[dict]:
    if not ORDER_JOURNAL_FILE.exists():
        return iter([])
    with open(ORDER_JOURNAL_FILE, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    logger.warning("journal: bad line skipped: {}", line[:80])


def pending_for_today() -> list[dict]:
    """Return entries from today's ET date whose terminal status was never written.

    A ticker is "pending" if its most recent entry (by ts) is PENDING and there's
    no later SUBMITTED/FAILED/RECONCILED_* for the same client_order_id.
    """
    today = str(et_today())
    by_coid: dict[str, dict] = {}
    for e in read_all():
        if e.get("trade_date") != today:
            continue
        coid = e.get("client_order_id")
        if not coid:
            continue
        # last write wins
        by_coid[coid] = e
    return [e for e in by_coid.values()
            if e.get("status") not in ("SUBMITTED",
                                        "FAILED",
                                        "RECONCILED_FILLED",
                                        "RECONCILED_CANCELED",
                                        "RECONCILED_NOTFOUND")]


def reconcile(executor) -> list[dict]:
    """For each PENDING entry, ask Alpaca whether the order exists.

    Writes a RECONCILED_* entry per pending order. Returns the list of
    reconciled entries for caller logging.
    """
    pending = pending_for_today()
    if not pending:
        return []

    logger.warning("reconcile: {} pending order(s) from a prior incomplete run", len(pending))
    out = []
    for p in pending:
        coid = p["client_order_id"]
        try:
            # alpaca-py: get_order_by_client_id raises if not found
            order = executor.client.get_order_by_client_id(coid)
            new_status = (
                "RECONCILED_FILLED" if str(order.status).lower() in ("filled", "partially_filled")
                else "RECONCILED_CANCELED" if str(order.status).lower() in ("canceled", "expired", "rejected")
                else f"RECONCILED_OPEN_{order.status}"
            )
            entry = make_entry(
                run_id=p.get("run_id", "reconcile"),
                ticker=p["ticker"],
                intent=p["intent"],
                client_order_id=coid,
                status=new_status,
                alpaca_order_id=str(order.id),
            )
        except Exception as e:
            entry = make_entry(
                run_id=p.get("run_id", "reconcile"),
                ticker=p["ticker"],
                intent=p["intent"],
                client_order_id=coid,
                status="RECONCILED_NOTFOUND",
                error=str(e)[:200],
            )
        write(entry)
        out.append(asdict(entry))
    return out
