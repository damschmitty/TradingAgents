"""
broker/alpaca_executor.py — translate signals → Alpaca orders.

Codex changes vs the original plan:
- paper_only_check() called in __init__ (refuses live without ALLOW_LIVE_TRADING=1)
- client_order_id on every MarketOrderRequest (Alpaca dedupes → safe retries)
- tenacity retry on 5xx and ConnectionError, NEVER on 4xx
- Alpaca calendar checked in addition to clock (early-close days, holidays)
- TIF=DAY only when clock.is_open True (refuse outside RTH)
- OrderJournal write before AND after submission (crash-safe)
"""
from __future__ import annotations

from typing import Optional

import requests
from alpaca.common.exceptions import APIError
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockLatestQuoteRequest
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderSide, TimeInForce
from alpaca.trading.requests import GetCalendarRequest, MarketOrderRequest
from loguru import logger
from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from experiment_config import (
    ALPACA_API_KEY,
    ALPACA_API_SECRET,
    MAX_OPEN_POSITIONS,
    MAX_POSITION_PCT,
    MAX_TOTAL_EXPOSURE_PCT,
    TIER_MIN_DELTA_PCT,
    TRADING_MODE,
    et_today,
    is_known_rating,
    paper_only_check,
    tier_target_fraction,
)
from safety import order_journal


def _should_retry(exc: BaseException) -> bool:
    """Retry on transient network/server errors only — never on client errors."""
    if isinstance(exc, requests.ConnectionError):
        return True
    if isinstance(exc, APIError):
        # alpaca-py APIError exposes status_code; 5xx is transient, 4xx is not
        sc = getattr(exc, "status_code", None) or getattr(exc, "code", None)
        try:
            sc = int(sc) if sc is not None else None
        except (TypeError, ValueError):
            sc = None
        return sc is not None and 500 <= sc < 600
    return False


_alpaca_retry = retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=10),
    retry=retry_if_exception(_should_retry),
    reraise=True,
)


class AlpacaExecutor:
    def __init__(self):
        # HARD GATE — refuses to instantiate in live mode without explicit acknowledgement.
        paper_only_check()

        paper = TRADING_MODE == "paper"
        if not ALPACA_API_KEY or not ALPACA_API_SECRET:
            raise RuntimeError(
                f"Alpaca credentials missing for mode={TRADING_MODE}. Check .env."
            )

        self.client = TradingClient(
            api_key=ALPACA_API_KEY,
            secret_key=ALPACA_API_SECRET,
            paper=paper,
        )
        self.data_client = StockHistoricalDataClient(
            api_key=ALPACA_API_KEY,
            secret_key=ALPACA_API_SECRET,
        )
        logger.info("AlpacaExecutor ready: {} mode", "PAPER" if paper else "LIVE")

    # ── Account state (retried) ─────────────────────────────────────
    @_alpaca_retry
    def _get_account(self):
        return self.client.get_account()

    def get_account_value(self) -> float:
        return float(self._get_account().portfolio_value)

    def get_buying_power(self) -> float:
        return float(self._get_account().buying_power)

    @_alpaca_retry
    def _get_positions(self):
        return self.client.get_all_positions()

    def get_open_positions(self) -> dict[str, float]:
        return {p.symbol: float(p.market_value) for p in self._get_positions()}

    def get_total_exposure(self) -> float:
        return sum(self.get_open_positions().values())

    @_alpaca_retry
    def _get_latest_quote(self, symbol: str):
        req = StockLatestQuoteRequest(symbol_or_symbols=symbol)
        return self.data_client.get_stock_latest_quote(req)

    def get_latest_price(self, symbol: str) -> float:
        quote = self._get_latest_quote(symbol)
        q = quote[symbol]
        # Prefer ask (what we'd pay for a market BUY), fall back to bid.
        return float(q.ask_price or q.bid_price)

    # ── Market hours (clock + calendar) ────────────────────────────
    @_alpaca_retry
    def _get_clock(self):
        return self.client.get_clock()

    @_alpaca_retry
    def _get_today_calendar(self):
        today = et_today()
        cal = self.client.get_calendar(GetCalendarRequest(start=today, end=today))
        return cal[0] if cal else None

    def market_state(self) -> dict:
        """Return a snapshot useful for runner pre-flight."""
        clock = self._get_clock()
        cal = self._get_today_calendar()
        return {
            "is_open_now": bool(clock.is_open),
            "trading_today": cal is not None,
            "session_open": str(getattr(cal, "open", None)) if cal else None,
            "session_close": str(getattr(cal, "close", None)) if cal else None,
            "next_open": str(clock.next_open),
            "next_close": str(clock.next_close),
        }

    # ── Submit (retried, journaled) ────────────────────────────────
    @_alpaca_retry
    def _submit_order(self, req: MarketOrderRequest):
        return self.client.submit_order(req)

    @_alpaca_retry
    def _close_position(self, symbol: str):
        return self.client.close_position(symbol)

    # ── Public API ─────────────────────────────────────────────────
    def execute_signal(
        self,
        symbol: str,
        signal: str,
        run_id: str,
        reason: str = "",
        raw_rating: Optional[str] = None,
        pending_notional_baseline: float = 0.0,
    ) -> dict:
        """Compute target position from the agent's 5-tier rating, submit
        the delta to Alpaca, always journal.

        Replaces the prior 0/full binary logic with graduated sizing:
          - Buy        -> 100% of MAX_POSITION_PCT
          - Overweight ->  75%
          - Hold       -> no rebalance (keep current allocation)
          - Underweight -> 25%
          - Sell       ->   0% (full exit)

        Each run, delta = target_value - current_value. Skip if the delta is
        within TIER_MIN_DELTA_PCT of target (avoids micro-trades) or if it
        rounds to < 1 share. Bearish ratings (Underweight/Sell) on a non-held
        ticker are no-ops — we don't "open small" on a below-benchmark call.

        ``signal`` is kept for journal/display compatibility but is now derived
        from ``raw_rating``. If ``raw_rating`` is missing, falls back to using
        ``signal`` as the rating (best-effort).
        """
        # Resolve the rating: prefer the explicit 5-tier rating, fall back to
        # the normalized 3-tier signal if the runner didn't pass one (which
        # would mean we're being called by older code).
        rating_for_sizing = raw_rating if raw_rating else signal
        target_frac = tier_target_fraction(rating_for_sizing)

        # target_frac is None for BOTH "hold" (intentional no-op) and an
        # unknown/garbled rating. Distinguish them: a known rating means Hold
        # (keep current allocation); anything else is a parse failure we should
        # surface rather than silently treat as Hold.
        if target_frac is None:
            if is_known_rating(rating_for_sizing):
                return {
                    "symbol": symbol, "action": "HOLD",
                    "raw_rating": rating_for_sizing,
                }
            from tradingagents.runtime_warnings import add_warning
            add_warning("unknown_rating", str(rating_for_sizing))
            return {
                "symbol": symbol, "action": "SKIP_UNKNOWN_RATING",
                "raw_rating": rating_for_sizing,
            }

        # Pre-trade: market hours.
        clock = self._get_clock()
        if not clock.is_open:
            logger.warning(
                "{}: market closed (next_open={}) - skip rebalance to {} target",
                symbol, clock.next_open, rating_for_sizing,
            )
            return {
                "symbol": symbol, "action": "SKIP_MARKET_CLOSED",
                "raw_rating": rating_for_sizing,
            }

        # Snapshot account + positions in a single Alpaca call so the
        # exposure check is consistent with the current_value used below.
        account_value = self.get_account_value()
        positions = self._get_positions()
        pos_by_symbol = {p.symbol: p for p in positions}
        current_value = float(pos_by_symbol[symbol].market_value) if symbol in pos_by_symbol else 0.0
        current_qty = abs(float(pos_by_symbol[symbol].qty)) if symbol in pos_by_symbol else 0.0
        total_exposure = sum(float(p.market_value) for p in positions)

        # Bearish ratings on non-held tickers: skip. We don't open a position
        # just because the agent rated the ticker Underweight/Sell. Those
        # ratings are "be below benchmark weight" — and we already are (at 0).
        rating_lower = (rating_for_sizing or "").strip().lower()
        if rating_lower in ("sell", "underweight") and current_qty == 0:
            return {
                "symbol": symbol, "action": "SKIP_NOT_HELD",
                "raw_rating": rating_for_sizing,
            }

        # Compute target and delta.
        target_value = account_value * MAX_POSITION_PCT * target_frac
        delta_value = target_value - current_value

        # Tolerance check — for non-zero targets, ignore drift inside the band.
        # For target_frac == 0 (Sell), always close fully regardless of delta.
        if target_frac > 0.0 and abs(delta_value) < target_value * TIER_MIN_DELTA_PCT:
            return {
                "symbol": symbol, "action": "SKIP_AT_TARGET",
                "raw_rating": rating_for_sizing,
                "target_value": round(target_value, 2),
                "current_value": round(current_value, 2),
            }

        # Resolve to integer share count.
        price = self.get_latest_price(symbol)
        if price <= 0:
            return {
                "symbol": symbol, "action": "SKIP_TOO_SMALL",
                "raw_rating": rating_for_sizing, "price": price,
            }

        # Full exit (Sell). Route through close_position so we liquidate 100%
        # of the position — including any fractional dust — in one call instead
        # of submitting a computed negative-quantity MarketOrderRequest that can
        # leave a stray share. Preserve crash-safe journaling (PENDING before,
        # SUBMITTED after, FAILED on exception) exactly like the submit path.
        if target_frac == 0.0 and current_qty > 0:
            qty_abs = current_qty
            intent = "SELL"
            action_name = "SELL"
            client_order_id = f"{et_today()}_{symbol}_{action_name}_{run_id}"

            journal_write_failed = False
            try:
                order_journal.write(order_journal.make_entry(
                    run_id=run_id, ticker=symbol, intent=intent,
                    client_order_id=client_order_id, status="PENDING", qty=qty_abs,
                ))
            except Exception:
                logger.exception("{}: PENDING journal write failed (close)", symbol)

            try:
                order = self._close_position(symbol)
            except Exception as e:
                try:
                    order_journal.write(order_journal.make_entry(
                        run_id=run_id, ticker=symbol, intent=intent,
                        client_order_id=client_order_id, status="FAILED",
                        qty=qty_abs, error=str(e)[:300],
                    ))
                except Exception:
                    logger.exception("{}: FAILED journal write failed (close)", symbol)
                logger.error("{}: {} close failed: {}", symbol, action_name, e)
                return {
                    "symbol": symbol, "action": "ERROR",
                    "raw_rating": rating_for_sizing, "error": str(e)[:300],
                }

            try:
                order_journal.write(order_journal.make_entry(
                    run_id=run_id, ticker=symbol, intent=intent,
                    client_order_id=client_order_id, status="SUBMITTED",
                    qty=qty_abs, alpaca_order_id=str(order.id),
                ))
            except Exception:
                logger.exception("{}: SUBMITTED journal write failed (close)", symbol)
                journal_write_failed = True

            dollar_value = qty_abs * price
            logger.success(
                "{}: {} {} @ ~${:.2f} (~${:,.0f}) | full exit | id={}",
                symbol, action_name, qty_abs, price, dollar_value, order.id,
            )

            result = {
                "symbol": symbol,
                "action": action_name,
                "raw_rating": rating_for_sizing,
                "target_pct_of_max": round(target_frac, 2),
                "target_value": round(target_value, 2),
                "current_value": round(current_value, 2),
                "qty": qty_abs,
                "price": round(price, 2),
                "order_id": str(order.id),
                "client_order_id": client_order_id,
            }
            if journal_write_failed:
                result["journal_write_failed"] = True
            return result

        delta_qty = int(delta_value / price)
        # For full exits, use the exact current share count so we don't leave
        # a single share dangling due to price drift between snapshot and order.
        if target_frac == 0.0:
            delta_qty = -int(current_qty)

        if abs(delta_qty) < 1:
            return {
                "symbol": symbol, "action": "SKIP_AT_TARGET",
                "raw_rating": rating_for_sizing,
                "target_value": round(target_value, 2),
                "current_value": round(current_value, 2),
            }

        # Direction-specific guards.
        if delta_qty > 0:
            # ADD or OPEN. Only block on guards that apply to growing exposure.
            if symbol not in pos_by_symbol and len(pos_by_symbol) >= MAX_OPEN_POSITIONS:
                return {
                    "symbol": symbol, "action": "SKIP_MAX_POSITIONS",
                    "raw_rating": rating_for_sizing,
                }
            # Count prior same-run BUYs (pending_notional_baseline) toward the
            # exposure limit so a multi-ticker BUY day can't overshoot
            # MAX_TOTAL_EXPOSURE_PCT one order at a time.
            new_exposure = total_exposure + pending_notional_baseline + (delta_qty * price)
            if account_value > 0 and (new_exposure / account_value) > MAX_TOTAL_EXPOSURE_PCT:
                logger.warning(
                    "{}: new exposure {:.1%} > limit - skip {}",
                    symbol, new_exposure / account_value, rating_for_sizing,
                )
                return {
                    "symbol": symbol, "action": "SKIP_EXPOSURE_LIMIT",
                    "raw_rating": rating_for_sizing,
                    "new_exposure_pct": round(new_exposure / account_value, 4),
                }
            side = OrderSide.BUY
            intent = "BUY"
            action_name = "BUY_ADD" if symbol in pos_by_symbol else "BUY"
        else:
            # TRIM or full CLOSE. Safety: never sell more than we hold.
            if abs(delta_qty) > current_qty:
                delta_qty = -int(current_qty)
            side = OrderSide.SELL
            intent = "SELL"
            action_name = "SELL" if abs(delta_qty) >= current_qty else "SELL_TRIM"

        qty_abs = abs(delta_qty)
        client_order_id = f"{et_today()}_{symbol}_{action_name}_{run_id}"

        req = MarketOrderRequest(
            symbol=symbol, qty=qty_abs,
            side=side, time_in_force=TimeInForce.DAY,
            client_order_id=client_order_id,
        )

        try:
            order_journal.write(order_journal.make_entry(
                run_id=run_id, ticker=symbol, intent=intent,
                client_order_id=client_order_id, status="PENDING", qty=qty_abs,
            ))
        except Exception:
            logger.exception("{}: PENDING journal write failed", symbol)

        try:
            order = self._submit_order(req)
        except Exception as e:
            try:
                order_journal.write(order_journal.make_entry(
                    run_id=run_id, ticker=symbol, intent=intent,
                    client_order_id=client_order_id, status="FAILED",
                    qty=qty_abs, error=str(e)[:300],
                ))
            except Exception:
                logger.exception("{}: FAILED journal write failed", symbol)
            logger.error("{}: {} submit failed: {}", symbol, action_name, e)
            return {
                "symbol": symbol, "action": "ERROR",
                "raw_rating": rating_for_sizing, "error": str(e)[:300],
            }

        journal_write_failed = False
        try:
            order_journal.write(order_journal.make_entry(
                run_id=run_id, ticker=symbol, intent=intent,
                client_order_id=client_order_id, status="SUBMITTED",
                qty=qty_abs, alpaca_order_id=str(order.id),
            ))
        except Exception:
            logger.exception("{}: SUBMITTED journal write failed", symbol)
            journal_write_failed = True

        dollar_value = qty_abs * price
        logger.success(
            "{}: {} {} @ ~${:.2f} (~${:,.0f}) | target={:.0%} of MAX | id={}",
            symbol, action_name, qty_abs, price, dollar_value, target_frac, order.id,
        )

        result = {
            "symbol": symbol,
            "action": action_name,
            "raw_rating": rating_for_sizing,
            "target_pct_of_max": round(target_frac, 2),
            "target_value": round(target_value, 2),
            "current_value": round(current_value, 2),
            "qty": qty_abs,
            "price": round(price, 2),
            "order_id": str(order.id),
            "client_order_id": client_order_id,
        }
        if journal_write_failed:
            result["journal_write_failed"] = True
        return result
