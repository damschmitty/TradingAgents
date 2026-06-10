"""
safety/circuit_breaker.py — daily loss + drawdown halt.

Halts trading and closes all positions when daily loss > limit OR peak
drawdown > limit. State persisted to safety_state.json (absolute path);
manual delete required to resume after review.

Codex changes from original plan:
- Absolute path (STATE_DIR / "safety_state.json"), not cwd-relative
- Atomic write via tempfile + os.replace (no torn files on crash)
"""
from __future__ import annotations

import json
import os
import tempfile
from typing import Optional

from loguru import logger
from tenacity import retry, stop_after_attempt, wait_exponential

from experiment_config import (
    DAILY_LOSS_LIMIT_PCT,
    MAX_DRAWDOWN_PCT,
    SAFETY_STATE_FILE,
)


def _load() -> dict:
    if not SAFETY_STATE_FILE.exists():
        return {"peak_value": None, "halted": False, "halt_reason": None}
    try:
        return json.loads(SAFETY_STATE_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        logger.error("circuit_breaker: state file unreadable, treating as halted: {}", e)
        return {"peak_value": None, "halted": True,
                "halt_reason": f"state file corrupt: {e}"}


def _save_atomic(state: dict) -> None:
    """Write to a temp file in the same dir, then os.replace — atomic on Windows + POSIX."""
    SAFETY_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        dir=str(SAFETY_STATE_FILE.parent),
        prefix=".safety_state_",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, default=str)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, SAFETY_STATE_FILE)
    except Exception:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass
        raise


class CircuitBreaker:
    def __init__(self, executor):
        self.executor = executor
        self.state = _load()

    def is_halted(self) -> bool:
        return bool(self.state.get("halted"))

    def halt_reason(self) -> Optional[str]:
        return self.state.get("halt_reason")

    def check(self, day_start_value: float) -> bool:
        """Return True if trading may proceed; False if halted (now or already)."""
        if self.is_halted():
            logger.critical("⛔ HALTED: {}", self.halt_reason())
            logger.critical("Delete {} after review to resume.", SAFETY_STATE_FILE)
            return False

        current = self.executor.get_account_value()

        # Update running peak
        peak = self.state.get("peak_value")
        if not peak or current > peak:
            self.state["peak_value"] = current
            _save_atomic(self.state)
            peak = current

        # Daily loss check
        daily_loss = (day_start_value - current) / day_start_value if day_start_value else 0.0
        if daily_loss >= DAILY_LOSS_LIMIT_PCT:
            return self._halt(
                f"Daily loss {daily_loss:.2%} >= limit {DAILY_LOSS_LIMIT_PCT:.0%} "
                f"(start={day_start_value:.2f}, now={current:.2f})"
            )

        # Peak drawdown check
        drawdown = (peak - current) / peak if peak else 0.0
        if drawdown >= MAX_DRAWDOWN_PCT:
            return self._halt(
                f"Drawdown {drawdown:.2%} >= limit {MAX_DRAWDOWN_PCT:.0%} "
                f"(peak={peak:.2f}, now={current:.2f})"
            )

        logger.info(
            "circuit_breaker OK | account=${:,.2f} | day={:+.2%} | drawdown={:.2%}",
            current, -daily_loss, drawdown,
        )
        return True

    def _halt(self, reason: str) -> bool:
        logger.critical("⛔ CIRCUIT BREAKER: {}", reason)
        # Persist halt state FIRST so on-disk state is truthful about exposure
        # even if the position close below fails.
        self.state["halted"] = True
        self.state["halt_reason"] = reason
        self.state["close_failed"] = False
        self.state["close_error"] = None
        _save_atomic(self.state)

        @retry(
            stop=stop_after_attempt(3),
            wait=wait_exponential(min=1, max=8),
            reraise=True,
        )
        def _close():
            self.executor.client.close_all_positions(cancel_orders=True)

        try:
            _close()
            logger.critical("All positions closed.")
        except Exception as e:
            self.state["close_failed"] = True
            self.state["close_error"] = f"{type(e).__name__}: {e}"[:200]
            _save_atomic(self.state)
            logger.critical("HALT: close_all_positions FAILED - capital still exposed: {}", e)
            from notify import notify
            notify("CRITICAL", "Halt with positions still open", self.state["close_error"])
        return False
