"""Rule-based highlights.

Each rule is a small function returning ``Optional[Highlight]``;
``compute`` calls them and drops the Nones. Rules are intentionally
small — they describe a single fact, never argue causation.
"""

from __future__ import annotations

from typing import Optional

from .schema import Highlight, Scorecard, SignalGrid


def compute(*, entries, orders, scorecard: Scorecard, signal_grid: SignalGrid) -> list[Highlight]:
    rules = (
        _bias_rule,
        _flow_rule,
        _drag_rule,
        _cost_rule,
        _run_rule,
        _data_rule,
    )
    out: list[Highlight] = []
    for fn in rules:
        h = fn(entries=entries, orders=orders, scorecard=scorecard, signal_grid=signal_grid)
        if h is not None:
            out.append(h)
    return out[:6]


def _bias_rule(*, scorecard, signal_grid, **_) -> Optional[Highlight]:
    buys = scorecard.signals_buy
    sells = scorecard.signals_sell
    total = buys + sells
    if total >= 6 and sells == 0:
        return Highlight(
            tag="BIAS",
            headline=f"{buys}/{total} BUY ratings",
            body="and zero SELLs this session. Possible directional bias — watch over the next few runs.",
        )
    return None


def _flow_rule(*, scorecard, orders, **_) -> Optional[Highlight]:
    total = scorecard.signals_acted + scorecard.signals_skipped
    if scorecard.signals_skipped == 0 or total == 0:
        return None
    return Highlight(
        tag="FLOW",
        headline=f"{scorecard.signals_skipped} of {total} signals skipped",
        body="today — see today's actions for per-ticker reasons.",
    )


def _drag_rule(*, signal_grid, **_) -> Optional[Highlight]:
    # Pick the row with the lowest avg rating; flag if avg <= 2.5
    candidates = [r for r in signal_grid.rows if r.avg is not None]
    if not candidates:
        return None
    weakest = min(candidates, key=lambda r: r.avg)
    if weakest.avg is None or weakest.avg > 2.5:
        return None
    return Highlight(
        tag="DRAG",
        headline=f"{weakest.ticker} avg rating {weakest.avg}",
        body="over the visible window — the weakest name in the watchlist.",
    )


def _cost_rule(*, scorecard, **_) -> Optional[Highlight]:
    today = scorecard.llm_cost_today_usd
    avg = scorecard.llm_cost_7d_avg_usd
    if avg <= 0:
        return None
    ratio = today / avg
    if ratio < 1.5 and ratio > 0.5:
        delta = (ratio - 1) * 100
        return Highlight(
            tag="COST",
            headline=f"${today:.2f} today",
            body=f"({'+' if delta >= 0 else '−'}{abs(delta):.0f}% vs 7-day avg ${avg:.2f}). No spike.",
        )
    return None


def _run_rule(*, scorecard, **_) -> Optional[Highlight]:
    if scorecard.runs_consecutive_ok and scorecard.runs_consecutive_ok == scorecard.runs_consecutive_total:
        return Highlight(
            tag="RUN",
            headline=f"{scorecard.runs_consecutive_ok} consecutive runs ok",
            body="no failures since inception.",
        )
    return None


def _data_rule(*, signal_grid, **_) -> Optional[Highlight]:
    # If any row has more than 2 skipped cells in the trailing window, flag it.
    flagged: list[str] = []
    for r in signal_grid.rows:
        n_skipped = sum(1 for c in r.cells if c.skipped)
        if n_skipped >= 3:
            flagged.append(f"{r.ticker} ({n_skipped})")
    if not flagged:
        return None
    return Highlight(
        tag="DATA",
        headline=f"{len(flagged)} ticker{'s' if len(flagged) != 1 else ''} with frequent skips",
        body=", ".join(flagged) + " — input data may be stale or unavailable.",
    )
