"""One-shot dashboard artifact builder for ad-hoc preview.

Snapshots live Alpaca to state/status.json (mirror of what runner.py does
post-run), then invokes the aggregator's build_and_persist. Side-effect:
state/dashboard/latest.json + state/dashboard/history.jsonl append.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    # Live Alpaca snapshot
    try:
        from broker.alpaca_executor import AlpacaExecutor
        from experiment_config import STATE_DIR, et_now

        ex = AlpacaExecutor()
        acct = ex._get_account()
        positions = ex._get_positions()
        snap = {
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
        (STATE_DIR / "status.json").write_text(json.dumps(snap, indent=2, default=str), encoding="utf-8")
        print(f"status.json:  ${snap['portfolio_value']:,.2f} portfolio  ·  ${snap['cash']:,.2f} cash  ·  {len(snap['positions'])} positions")
    except Exception as e:
        print(f"status snapshot skipped: {e}")

    from trading_experiment.dashboard.aggregator import build_and_persist
    out = build_and_persist(run_id="ad-hoc-preview")
    print(f"artifact:     {out}  ({out.stat().st_size} bytes)")

    data = json.loads(out.read_text(encoding="utf-8"))
    sc = data["scorecard"]
    print(f"  portfolio:  ${sc['portfolio_value_usd']:,.2f}")
    print(f"  day pnl:    ${sc['day_pnl_usd']:.2f}  ({sc['day_pnl_pct']:.2f}%)")
    print(f"  signals:    {sc['signals_buy']} BUY / {sc['signals_sell']} SELL  ·  {sc['signals_acted']} acted  ·  {sc['signals_skipped']} skipped")
    print(f"  positions:  {sc['open_positions']}  ·  {sc['deployed_pct']:.0f}% deployed")
    print(f"  runs:       {sc['runs_consecutive_ok']}/{sc['runs_consecutive_total']} ok")
    print(f"  llm cost:   ${sc['llm_cost_today_usd']:.2f} today  ·  ${sc['llm_cost_cum_usd']:.2f} cumulative")
    print(f"  holdings:   {len(data['holdings'])} rows")
    print(f"  orders:     {len(data['orders'])} rows")
    print(f"  highlights: {len(data['highlights'])} fired")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
