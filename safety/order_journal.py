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
  RECONCILED_NOTFOUND — Alpaca has no record (assume never landed; terminal)
  RECONCILED_ERROR   — reconcile() hit a transient error (NON-terminal; retried next run)
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, asdict
from datetime import date, timedelta
from pathlib import Path
from typing import Iterator, Optional

from loguru import logger
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type
from alpaca.common.exceptions import APIError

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
    """Append a single line with fsync — single-writer durable across crashes.

    This is append+fsync, NOT cross-process atomic; cross-process safety
    relies on RUN_LOCK in service.py serializing all journal writers.
    """
    line = json.dumps(asdict(entry), default=str) + "\n"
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
                    logger.critical("journal: bad line skipped: {}", line[:80])
                    from notify import notify
                    notify("CRITICAL", "order_journal corrupt line", line[:80])


# Statuses that mean an order needs no further reconciliation.
# RECONCILED_ERROR is deliberately NOT here: a non-404 reconcile failure is
# transient, so the entry stays "pending" and is retried on the next run.
_TERMINAL_STATUSES = (
    "SUBMITTED",
    "FAILED",
    "RECONCILED_FILLED",
    "RECONCILED_CANCELED",
    "RECONCILED_NOTFOUND",
)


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
            if e.get("status") not in _TERMINAL_STATUSES]


def pending_unreconciled(max_age_days: int = 7) -> list[dict]:
    """Return still-pending entries across the last ``max_age_days`` ET dates.

    Walks the whole journal (last-write-wins per client_order_id) and keeps
    entries whose latest status is PENDING or RECONCILED_ERROR and whose
    trade_date is no older than ``max_age_days`` days. Unlike pending_for_today,
    this does NOT drop prior-day PENDINGs — the multi-day-outage leak.
    """
    cutoff = et_today() - timedelta(days=max_age_days)
    by_coid: dict[str, dict] = {}
    for e in read_all():
        coid = e.get("client_order_id")
        if not coid:
            continue
        # last write wins
        by_coid[coid] = e
    out = []
    for e in by_coid.values():
        if e.get("status") not in ("PENDING", "RECONCILED_ERROR"):
            continue
        td = e.get("trade_date")
        try:
            if date.fromisoformat(td) < cutoff:
                continue
        except (TypeError, ValueError):
            continue
        out.append(e)
    return out


def reconcile(executor) -> list[dict]:
    """For each pending entry, ask Alpaca whether the order exists.

    Writes a RECONCILED_* entry per pending order. Returns the list of
    reconciled entries for caller logging. A genuine 404 (or "not found")
    is terminal (RECONCILED_NOTFOUND); any other error is NON-terminal
    (RECONCILED_ERROR) and will be retried on the next run.
    """
    pending = pending_unreconciled()
    if not pending:
        return []

    logger.warning("reconcile: {} pending order(s) from a prior incomplete run", len(pending))

    # Alert if any unreconciled order has been hanging for more than a day.
    yesterday = et_today() - timedelta(days=1)
    stale = []
    for p in pending:
        td = p.get("trade_date")
        try:
            if date.fromisoformat(td) < yesterday:
                stale.append(p)
        except (TypeError, ValueError):
            continue
    if stale:
        from notify import notify
        notify("CRITICAL", "Stale pending orders",
               f"{len(stale)} order(s) still unreconciled after 1+ day")

    out = []
    for p in pending:
        coid = p["client_order_id"]

        @retry(
            stop=stop_after_attempt(3),
            wait=wait_exponential(min=1, max=4),
            retry=retry_if_exception_type((APIError, ConnectionError, TimeoutError)),
            reraise=True,
        )
        def _get_order():
            # alpaca-py: get_order_by_client_id raises if not found
            return executor.client.get_order_by_client_id(coid)

        try:
            order = _get_order()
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
            not_found = (
                isinstance(e, APIError) and getattr(e, "status_code", None) == 404
            ) or ("not found" in str(e).lower())
            if not_found:
                # Terminal: Alpaca has no record, assume the order never landed.
                entry = make_entry(
                    run_id=p.get("run_id", "reconcile"),
                    ticker=p["ticker"],
                    intent=p["intent"],
                    client_order_id=coid,
                    status="RECONCILED_NOTFOUND",
                    error=str(e)[:200],
                )
            else:
                # Non-terminal: a transient error must not bury a filled order.
                entry = make_entry(
                    run_id=p.get("run_id", "reconcile"),
                    ticker=p["ticker"],
                    intent=p["intent"],
                    client_order_id=coid,
                    status="RECONCILED_ERROR",
                    error=str(e)[:200],
                )
        write(entry)
        out.append(asdict(entry))
    return out
