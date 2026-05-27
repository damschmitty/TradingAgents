"""Threshold-driven alerts.

Each function returns an ``Alert`` or None. Rendered as a ribbon stack
above the scorecard. The DOM node is absent when no alerts fire.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from .schema import Alert, Scorecard


def compute(*, last_run: dict, scorecard: Scorecard, status: Optional[dict], safety: Optional[dict], now: datetime) -> list[Alert]:
    out: list[Alert] = []
    for fn in (_failed_run, _stale_data, _cost_spike, _service_down, _safety_tripped):
        a = fn(last_run=last_run, scorecard=scorecard, status=status, safety=safety, now=now)
        if a is not None:
            out.append(a)
    return out


def _failed_run(*, last_run, **_) -> Optional[Alert]:
    if (last_run or {}).get("status") != "error":
        return None
    where = last_run.get("failed_at") or last_run.get("node") or "unknown step"
    run_date = last_run.get("date") or (last_run.get("ended_at") or "")[:10]
    log_path = last_run.get("log_path") or "logs/<run>.log"
    return Alert(
        severity="error",
        tag="Run failed",
        message=f"{run_date} run errored at \"{where}\".",
        detail=f"Stack in {log_path}.",
    )


def _stale_data(*, last_run, now, **_) -> Optional[Alert]:
    ended = (last_run or {}).get("ended_at")
    if not ended:
        return None
    try:
        ts = datetime.fromisoformat(str(ended).replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    age_h = (now - ts).total_seconds() / 3600
    if age_h <= 24:
        return None
    return Alert(
        severity="warn",
        tag="Stale data",
        message=f"Last run was {age_h:.0f}h ago.",
        detail="Expected daily at 15:30 ET. Check the scheduler.",
    )


def _cost_spike(*, scorecard, **_) -> Optional[Alert]:
    avg = scorecard.llm_cost_7d_avg_usd
    today = scorecard.llm_cost_today_usd
    if avg <= 0 or today / avg <= 1.5:
        return None
    ratio = today / avg
    return Alert(
        severity="warn",
        tag="Cost spike",
        message=f"LLM cost today is {ratio:.1f}× the 7-day average",
        detail=f"(${today:.2f} vs ${avg:.2f}). Check for retried calls.",
    )


def _service_down(*, status, **_) -> Optional[Alert]:
    if status is None:
        return None
    if status.get("healthy", True):
        return None
    return Alert(
        severity="error",
        tag="Service down",
        message="FastAPI /status reported unhealthy.",
        detail=status.get("reason") or "Investigate immediately.",
    )


def _safety_tripped(*, safety, **_) -> Optional[Alert]:
    if not safety:
        return None
    tripped = [k for k in ("cash_floor_ok", "position_cap_ok", "spread_ok") if safety.get(k) is False]
    if not tripped:
        return None
    return Alert(
        severity="warn",
        tag="Safety triggered",
        message="One or more safety guards tripped today:",
        detail=", ".join(t.removesuffix("_ok").replace("_", " ") for t in tripped) + ".",
    )
