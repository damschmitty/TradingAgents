"""
experiment_config.py — central env loader for the trading experiment.

Single source of truth for paths, sizing limits, and the live-trading
hard gate. Imported by runner, executor, breaker, service.

Per the plan v2:
- STATE_DIR is absolute (no cwd ambiguity between cron / terminal / fastapi)
- et_today() / et_now() are ET-aware (NYSE timezone, DST-correct via pytz)
- paper_only_check() is the hard gate that prevents live trading without
  TRADING_MODE=live AND ALLOW_LIVE_TRADING=1 set explicitly.
"""
from __future__ import annotations

import os
import ssl
from datetime import date, datetime
from pathlib import Path

# ── TLS bootstrap: must run BEFORE anything else imports ────────────
# (1) `truststore` patches Python's ssl module to use the OS cert store.
#     Fixes `requests`, urllib, etc. when corporate/AV TLS interception is
#     in play (the proxy's root CA is in Windows store but not in certifi).
try:
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    pass

# (2) curl_cffi (used by yfinance to bypass Yahoo's bot detection) does NOT
#     read Python's ssl module — it links libcurl directly with its own CA
#     handling via the CURL_CA_BUNDLE / SSL_CERT_FILE env vars.
#     Build a combined PEM (certifi + Windows ROOT + Windows CA stores) once
#     at startup and point those env vars at it.
def _ensure_combined_ca_bundle() -> None:
    if os.name != "nt":
        return  # macOS/Linux: certifi alone is usually fine
    if os.environ.get("CURL_CA_BUNDLE") and os.path.exists(os.environ["CURL_CA_BUNDLE"]):
        return  # operator already provided one
    combined = Path(__file__).parent / "state" / "combined_cacert.pem"
    combined.parent.mkdir(parents=True, exist_ok=True)
    try:
        import certifi
        with open(combined, "wb") as out:
            with open(certifi.where(), "rb") as f:
                out.write(f.read())
            for store in ("ROOT", "CA"):
                try:
                    for cert_der, _, _ in ssl.enum_certificates(store):
                        try:
                            pem = ssl.DER_cert_to_PEM_cert(cert_der)
                            out.write(b"\n" + pem.encode("ascii"))
                        except Exception:
                            continue
                except Exception:
                    continue
        os.environ["CURL_CA_BUNDLE"] = str(combined)
        os.environ["SSL_CERT_FILE"] = str(combined)
        os.environ["REQUESTS_CA_BUNDLE"] = str(combined)
    except Exception:
        # Best-effort: if anything fails, leave env unset and let downstream
        # libraries fall back to their defaults.
        pass


_ensure_combined_ca_bundle()

import pytz
from dotenv import load_dotenv

# Load .env from this file's directory so cwd doesn't matter.
load_dotenv(Path(__file__).parent / ".env")

# ── Mode + hard gate ────────────────────────────────────────────────
TRADING_MODE = os.environ.get("TRADING_MODE", "paper").lower()
ALLOW_LIVE_TRADING = os.environ.get("ALLOW_LIVE_TRADING", "0") == "1"


def paper_only_check() -> None:
    """Refuse to proceed if mode=live without explicit ALLOW_LIVE_TRADING=1."""
    if TRADING_MODE == "live" and not ALLOW_LIVE_TRADING:
        raise RuntimeError(
            "REFUSED: TRADING_MODE=live but ALLOW_LIVE_TRADING != 1. "
            "Set ALLOW_LIVE_TRADING=1 in .env to acknowledge live trading."
        )
    if TRADING_MODE not in ("paper", "live"):
        raise RuntimeError(f"REFUSED: TRADING_MODE must be 'paper' or 'live', got '{TRADING_MODE}'")


# ── Alpaca selection (mode-driven) ──────────────────────────────────
if TRADING_MODE == "live":
    ALPACA_API_KEY = os.environ.get("ALPACA_API_KEY_LIVE", "")
    ALPACA_API_SECRET = os.environ.get("ALPACA_API_SECRET_LIVE", "")
    ALPACA_BASE_URL = os.environ.get("ALPACA_BASE_URL_LIVE", "https://api.alpaca.markets")
else:
    ALPACA_API_KEY = os.environ.get("ALPACA_API_KEY_PAPER", "")
    ALPACA_API_SECRET = os.environ.get("ALPACA_API_SECRET_PAPER", "")
    ALPACA_BASE_URL = os.environ.get("ALPACA_BASE_URL_PAPER", "https://paper-api.alpaca.markets")

# ── Watchlist + sizing + safety ─────────────────────────────────────
WATCHLIST = [t.strip().upper() for t in os.environ.get("WATCHLIST", "AAPL").split(",") if t.strip()]
MAX_POSITION_PCT = float(os.environ.get("MAX_POSITION_PCT", "0.15"))
MAX_TOTAL_EXPOSURE_PCT = float(os.environ.get("MAX_TOTAL_EXPOSURE_PCT", "0.80"))
DAILY_LOSS_LIMIT_PCT = float(os.environ.get("DAILY_LOSS_LIMIT_PCT", "0.05"))
MAX_DRAWDOWN_PCT = float(os.environ.get("MAX_DRAWDOWN_PCT", "0.15"))
MAX_OPEN_POSITIONS = int(os.environ.get("MAX_OPEN_POSITIONS", "5"))

# ── 5-tier rating → target fraction of MAX_POSITION_PCT ─────────────
# The agent emits a 5-tier rating (Buy/Overweight/Hold/Underweight/Sell).
# These fractions translate conviction into a target position size:
#     target_value = account_value * MAX_POSITION_PCT * TIER_TARGET
# Defaults follow the institutional quartile convention: each tier is a
# distinct quarter step in conviction (1.00 / 0.75 / keep / 0.25 / 0.00).
#   - Buy        = full target              (1.00)
#   - Overweight = above-mid conviction     (0.75)
#   - Hold       = no rebalance, keep current allocation (None)
#   - Underweight= below-mid conviction     (0.25)
#   - Sell       = exit                     (0.00)
# Tunable per env so the experiment can sweep without code changes.
TIER_TARGET_BUY = float(os.environ.get("TIER_TARGET_BUY", "1.00"))
TIER_TARGET_OVERWEIGHT = float(os.environ.get("TIER_TARGET_OVERWEIGHT", "0.75"))
TIER_TARGET_UNDERWEIGHT = float(os.environ.get("TIER_TARGET_UNDERWEIGHT", "0.25"))

# Skip orders whose delta value is smaller than this fraction of the target,
# to avoid micro-trades when positions drift naturally within their target
# band. 0.05 = 5% — small enough to keep us close to target without spamming
# Alpaca with 1-share rebalances.
TIER_MIN_DELTA_PCT = float(os.environ.get("TIER_MIN_DELTA_PCT", "0.05"))


def tier_target_fraction(raw_rating: str | None) -> float | None:
    """Map a 5-tier rating to the target fraction of MAX_POSITION_PCT.

    Returns:
        0.0 to 1.0 for Buy/Overweight/Underweight/Sell (concrete sizing intent)
        None     for Hold (meaning: do not rebalance, preserve current value)
        None     for unknown/empty ratings (safe default: do not act)
    """
    key = (raw_rating or "").strip().lower()
    if key == "buy":
        return TIER_TARGET_BUY
    if key == "overweight":
        return TIER_TARGET_OVERWEIGHT
    if key == "hold":
        return None
    if key == "underweight":
        return TIER_TARGET_UNDERWEIGHT
    if key == "sell":
        return 0.0
    return None  # unknown rating → no action (safe default)


def is_known_rating(raw_rating: str | None) -> bool:
    """True iff the rating is one of the 5 recognized tiers.

    Lets the executor distinguish an intentional Hold (known rating, no
    rebalance) from a garbled/unknown rating (should warn) — both of which
    map to None via tier_target_fraction.
    """
    return (raw_rating or "").strip().lower() in {
        "buy",
        "overweight",
        "hold",
        "underweight",
        "sell",
    }


# ── Run-status hub (shared by runner.py and the dashboard aggregator) ─
# One helper both the runner and the aggregator import so they cannot
# diverge on what counts as a healthy/failed/degraded run.
ERROR_ACTIONS = frozenset({"EXECUTION_ERROR", "ANALYSIS_ERROR", "ABORTED_BREAKER", "ERROR"})
EXECUTED_ACTIONS = frozenset({"BUY", "BUY_ADD", "SELL", "SELL_TRIM"})


def compute_run_status(
    decisions,
    *,
    breaker_halted: bool = False,
    infra_error: bool = False,
    degraded_data: bool = False,
) -> str:
    """Derive a single run-status string from a run's decisions + flags.

    `decisions` is a list of dicts each (usually) carrying an "action" key;
    a missing "action" is treated as a non-error decision.

    Precedence:
        "INFRA_ERROR" if infra_error
        "HALTED"      if breaker_halted
        "FAILED"      if decisions and every decision action is in ERROR_ACTIONS
        "DEGRADED"    if any decision action is in ERROR_ACTIONS, or degraded_data
        "OK"          otherwise
    (SKIPPED is set by callers on their own early-return paths, not here.)
    """
    if infra_error:
        return "INFRA_ERROR"
    if breaker_halted:
        return "HALTED"
    if decisions and all(d.get("action") in ERROR_ACTIONS for d in decisions):
        return "FAILED"
    if any(d.get("action") in ERROR_ACTIONS for d in decisions) or degraded_data:
        return "DEGRADED"
    return "OK"


# ── Service ─────────────────────────────────────────────────────────
TRADING_SERVICE_HOST = os.environ.get("TRADING_SERVICE_HOST", "127.0.0.1")
TRADING_SERVICE_PORT = int(os.environ.get("TRADING_SERVICE_PORT", "8765"))
TRADING_SERVICE_TOKEN = os.environ.get("TRADING_SERVICE_TOKEN", "")

# ── Absolute state directory (per plan: no cwd ambiguity) ───────────
_state_env = os.environ.get("TRADING_STATE_DIR")
if not _state_env:
    raise RuntimeError("TRADING_STATE_DIR is not set in .env — required for state-file safety")
STATE_DIR = Path(_state_env).resolve()
STATE_DIR.mkdir(parents=True, exist_ok=True)

# Convenience paths used elsewhere
SAFETY_STATE_FILE = STATE_DIR / "safety_state.json"
LAST_RUN_FILE = STATE_DIR / "last_run.json"
ORDER_JOURNAL_FILE = STATE_DIR / "orders.jsonl"

# ── Timezone helpers (NYSE) ─────────────────────────────────────────
ET = pytz.timezone("America/New_York")


def et_now() -> datetime:
    """Current wall-clock time in America/New_York (DST-aware)."""
    return datetime.now(ET)


def et_today() -> date:
    """Today's date in America/New_York (DST-aware)."""
    return et_now().date()


# ── Logging dir ─────────────────────────────────────────────────────
LOGS_DIR = (Path(__file__).parent / "logs").resolve()
LOGS_DIR.mkdir(parents=True, exist_ok=True)
