"""Typed contract for state/dashboard/latest.json.

The artifact is built once per run by ``aggregator.build_and_persist``;
the FastAPI route renders it without recomputation. Field names match
the Design SOP's ``latest.json`` shape exactly so the template doesn't
have to know about model objects.
"""

from __future__ import annotations

from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field


# ── Scorecard tiles ────────────────────────────────────────────────────

class Scorecard(BaseModel):
    portfolio_value_usd: float
    inception_pnl_usd: float
    inception_pnl_pct: float

    day_pnl_usd: float
    day_pnl_pct: float
    spy_day_pct: Optional[float] = None

    deployed_pct: float
    cash_usd: float
    open_positions: int

    signals_buy: int
    signals_sell: int
    signals_acted: int
    signals_skipped: int

    llm_cost_today_usd: float
    llm_cost_7d_avg_usd: float
    llm_cost_cum_usd: float

    runs_consecutive_ok: int
    runs_consecutive_total: int


# ── Narrative ──────────────────────────────────────────────────────────

class Narrative(BaseModel):
    text: Optional[str] = None
    generated_at: Optional[datetime] = None
    model: Optional[str] = None
    cost_usd: Optional[float] = None


# ── Highlights ─────────────────────────────────────────────────────────

class Highlight(BaseModel):
    tag: str = Field(..., max_length=4)  # BIAS · FLOW · DRAG · COST · RUN · DATA
    headline: str  # the boldened figure
    body: str      # the rest of the sentence


# ── Alerts ─────────────────────────────────────────────────────────────

class Alert(BaseModel):
    severity: Literal["warn", "error"] = "warn"
    tag: str  # short label, UPPER
    message: str
    detail: Optional[str] = None


# ── Equity curve ───────────────────────────────────────────────────────

class EquityPoint(BaseModel):
    date: str  # YYYY-MM-DD
    portfolio_pct: float
    spy_pct: Optional[float] = None
    eqw_pct: Optional[float] = None


class EquityStats(BaseModel):
    best_session_pct: Optional[float] = None
    best_session_date: Optional[str] = None
    worst_session_pct: Optional[float] = None
    worst_session_date: Optional[str] = None
    max_drawdown_pct: Optional[float] = None
    drawdown_peak_date: Optional[str] = None
    drawdown_trough_date: Optional[str] = None


class EquityCurve(BaseModel):
    points: List[EquityPoint] = Field(default_factory=list)
    stats: EquityStats = Field(default_factory=EquityStats)
    benchmark_available: bool = True


# ── Signal heatmap ─────────────────────────────────────────────────────

class SignalCell(BaseModel):
    # rating 1..5, or None when no rating was produced.
    rating: Optional[int] = None
    # True when the run skipped this ticker entirely (no rating produced).
    skipped: bool = False


class SignalRow(BaseModel):
    ticker: str
    cells: List[SignalCell]
    avg: Optional[float] = None


class SignalGrid(BaseModel):
    dates: List[str] = Field(default_factory=list)  # column headers
    rows: List[SignalRow] = Field(default_factory=list)


# ── Holdings ───────────────────────────────────────────────────────────

class Holding(BaseModel):
    ticker: str
    qty: int
    avg_cost: Optional[float] = None
    last_price: float
    market_value_usd: float
    day_pnl_usd: Optional[float] = None
    total_pnl_usd: Optional[float] = None
    weight_pct: float
    rating: Optional[int] = None
    rating_label: Optional[str] = None  # "BUY" / "HOLD" / "SELL" / ...


# ── Orders (today's actions) ───────────────────────────────────────────

class Order(BaseModel):
    when: str           # "HH:MM:SS"
    kind: Literal["BUY", "SELL", "SKIP"]
    ticker: str
    qty: Optional[int] = None
    price: Optional[float] = None
    reason: str         # "rating 5 · acted" / "cash floor · < $5k reserve" / ...


# ── Skip taxonomy & cost rollup ────────────────────────────────────────

class SkipBucket(BaseModel):
    label: str    # "cash floor", "position cap", "spread guard", "other"
    pct: float    # 0..100


class SkipTaxonomy(BaseModel):
    window_days: int = 7
    total_signals: int = 0
    total_skips: int = 0
    buckets: List[SkipBucket] = Field(default_factory=list)


class CostRollup(BaseModel):
    today_usd: float = 0.0
    today_tokens: int = 0
    avg_7d_usd: float = 0.0
    cum_30d_usd: float = 0.0
    cum_inception_usd: float = 0.0
    top_model: Optional[str] = None
    top_model_share_pct: Optional[float] = None


# ── Ops strip ──────────────────────────────────────────────────────────

class OpsCheck(BaseModel):
    label: str
    value: str
    status: Literal["ok", "warn", "bad", "neutral"] = "neutral"


class Ops(BaseModel):
    checks: List[OpsCheck] = Field(default_factory=list)


# ── Run metadata ───────────────────────────────────────────────────────

class RunMeta(BaseModel):
    run_id: Optional[str] = None
    last_run_at: Optional[datetime] = None
    next_run_at: Optional[datetime] = None
    last_run_status: Literal["ok", "error", "running", "unknown"] = "unknown"
    service_healthy: bool = True


# ── Top-level artifact ─────────────────────────────────────────────────

class DashboardArtifact(BaseModel):
    schema_version: int = 1
    generated_at: datetime
    run_meta: RunMeta
    scorecard: Scorecard
    narrative: Narrative = Field(default_factory=Narrative)
    highlights: List[Highlight] = Field(default_factory=list)
    alerts: List[Alert] = Field(default_factory=list)
    equity_curve: EquityCurve = Field(default_factory=EquityCurve)
    signal_grid: SignalGrid = Field(default_factory=SignalGrid)
    holdings: List[Holding] = Field(default_factory=list)
    orders: List[Order] = Field(default_factory=list)
    skip_taxonomy: SkipTaxonomy = Field(default_factory=SkipTaxonomy)
    cost_rollup: CostRollup = Field(default_factory=CostRollup)
    ops: Ops = Field(default_factory=Ops)
