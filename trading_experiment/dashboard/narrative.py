"""LLM-generated narrative paragraph.

Generated in the aggregator (server-side, once per run), persisted on
the artifact, and rendered as static markup. Browser never calls LLM.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Optional

from .schema import DashboardArtifact, Narrative

logger = logging.getLogger(__name__)


_SYSTEM_PROMPT = """\
You write a one-paragraph daily summary for a trading-agent monitoring
dashboard. You are given a JSON snapshot of today's run.

Rules — these are HARD constraints:
- Ground every claim in the supplied data. No claims you cannot point
  back to a number in the JSON.
- Tone: precise, dry, factual. No marketing language. No emoji.
- Flag uncertainty with "possible" or "worth watching" — never "is biased",
  "will recover", etc.
- No price forecasts. No trade recommendations.
- Soft cap: ~110 words, one paragraph.
- Highlight numeric figures by wrapping them in marker syntax so the
  renderer can style them:
    {accent}+0.22%{/accent}        — neutral / positive numeric accent
    {accent.neg}−$41{/accent}      — negative
    {accent.warn}12 BUYs, 0 SELLs{/accent} — caution
  Use markers only on figures from the JSON. Free-text gets no marker.
"""


def _compact_payload(artifact: DashboardArtifact) -> dict:
    sc = artifact.scorecard
    return {
        "scorecard": {
            "day_pnl_usd": sc.day_pnl_usd,
            "day_pnl_pct": sc.day_pnl_pct,
            "spy_day_pct": sc.spy_day_pct,
            "signals_buy": sc.signals_buy,
            "signals_sell": sc.signals_sell,
            "signals_acted": sc.signals_acted,
            "signals_skipped": sc.signals_skipped,
            "deployed_pct": sc.deployed_pct,
            "llm_cost_today_usd": sc.llm_cost_today_usd,
            "llm_cost_7d_avg_usd": sc.llm_cost_7d_avg_usd,
        },
        "holdings": [
            {
                "ticker": h.ticker,
                "day_pnl_usd": h.day_pnl_usd,
                "total_pnl_usd": h.total_pnl_usd,
                "rating": h.rating,
            }
            for h in artifact.holdings
        ],
        "skip_taxonomy": [
            {"label": b.label, "pct": b.pct} for b in artifact.skip_taxonomy.buckets
        ],
        "signal_grid_avgs": [
            {"ticker": r.ticker, "avg": r.avg} for r in artifact.signal_grid.rows
        ],
    }


def _fallback_text(artifact: DashboardArtifact) -> str:
    """Deterministic narrative used when the LLM client is unavailable.

    Mirrors the SOP's canonical example structure so the fixture-driven
    standalone preview is meaningful without API credentials.
    """
    sc = artifact.scorecard
    pnl = "+" if sc.day_pnl_pct >= 0 else "−"
    pnl_marker = f"{{accent}}{pnl}{abs(sc.day_pnl_pct):.2f}%{{/accent}}"
    spy_marker = f"{{accent}}{'+' if (sc.spy_day_pct or 0) >= 0 else '−'}{abs(sc.spy_day_pct or 0):.2f}%{{/accent}}" if sc.spy_day_pct is not None else "{accent}—{/accent}"
    bias = f"{{accent.warn}}{sc.signals_buy} BUY ratings and {sc.signals_sell} SELL ratings{{/accent}}" if sc.signals_sell == 0 and sc.signals_buy >= 6 else f"{{accent}}{sc.signals_buy} BUYs, {sc.signals_sell} SELLs{{/accent}}"

    worst = max(
        (h for h in artifact.holdings if h.day_pnl_usd is not None),
        key=lambda h: -(h.day_pnl_usd or 0),
        default=None,
    )
    best = max(
        (h for h in artifact.holdings if h.day_pnl_usd is not None),
        key=lambda h: (h.day_pnl_usd or 0),
        default=None,
    )

    parts = [
        f"The portfolio gained {pnl_marker} against SPY's {spy_marker}.",
        f"The agent issued {bias} this session.",
    ]
    if best and (best.day_pnl_usd or 0) > 0:
        parts.append(f"Largest contributor was {best.ticker} at {{accent}}+${best.day_pnl_usd:.0f}{{/accent}}.")
    if worst and (worst.day_pnl_usd or 0) < 0:
        parts.append(f"Largest drag was {worst.ticker} at {{accent.neg}}−${abs(worst.day_pnl_usd):.0f}{{/accent}}.")
    if artifact.skip_taxonomy.buckets:
        top = max(artifact.skip_taxonomy.buckets, key=lambda b: b.pct)
        parts.append(f"Dominant skip reason this week is the {{accent}}{top.label}{{/accent}} guard at {{accent}}{top.pct:.0f}%{{/accent}}.")
    return " ".join(parts)


def generate(artifact: DashboardArtifact, *, config: Optional[dict] = None) -> Narrative:
    """Return a Narrative for the artifact.

    Tries the OpenAIClient quick-think model; on any failure, falls back
    to a deterministic template based on the artifact itself.
    """
    payload = _compact_payload(artifact)
    text: Optional[str] = None
    model_name: Optional[str] = None
    cost_usd: Optional[float] = None

    try:
        from tradingagents.llm_clients import create_llm_client  # type: ignore
        from tradingagents.default_config import DEFAULT_CONFIG  # type: ignore

        cfg = config or DEFAULT_CONFIG
        provider = cfg.get("llm_provider", "openai")
        model_name = cfg.get("quick_think_llm")
        if not model_name:
            raise RuntimeError("quick_think_llm not configured")

        client = create_llm_client(provider=provider, model=model_name)
        llm = client.get_llm()
        from langchain_core.messages import HumanMessage, SystemMessage

        result = llm.invoke([
            SystemMessage(content=_SYSTEM_PROMPT),
            HumanMessage(content=json.dumps(payload)),
        ])
        text = result if isinstance(result, str) else getattr(result, "content", None)
    except Exception as exc:
        logger.info("LLM narrative unavailable (%s); using deterministic fallback", exc)
        text = _fallback_text(artifact)

    return Narrative(
        text=text,
        generated_at=datetime.now(timezone.utc),
        model=model_name,
        cost_usd=cost_usd,
    )
