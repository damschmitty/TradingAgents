"""Per-run data-quality warnings collector.

Dataflow modules call ``add_warning(kind, detail)`` when a source fails in a
way that gets silently swallowed (returns empty list / placeholder string).
The runner reads + clears these per ticker via ``take_warnings()`` so they
end up in the decision record and the dashboard can surface "data degraded"
alerts.

Module-level state with a lock — TradingAgents runs one ticker at a time
inside the runner loop, so per-ticker scoping happens at the runner level by
calling ``clear()`` before each ticker. The lock just protects against any
threaded dataflow tool inside the graph appending concurrently.
"""
from __future__ import annotations

import threading
from typing import Dict, List

_lock = threading.Lock()
_warnings: List[Dict[str, str]] = []


def add_warning(kind: str, detail: str) -> None:
    """Record a degraded data source.

    Args:
        kind: short stable identifier, e.g. ``"reddit_unauthenticated"``,
            ``"stocktwits_unavailable"``, ``"stockstats_failed"``. The
            dashboard groups + counts by ``kind``, so keep it stable.
        detail: free-form one-liner with context (sub name, ticker, error).
    """
    with _lock:
        _warnings.append({"kind": kind, "detail": str(detail)})


def take_warnings() -> List[Dict[str, str]]:
    """Atomically return + clear the current warnings list.

    Called by the runner after each per-ticker analysis so the warnings
    end up attached to that ticker's decision record.
    """
    with _lock:
        out = list(_warnings)
        _warnings.clear()
    return out


def clear() -> None:
    """Reset before starting a new ticker / run."""
    with _lock:
        _warnings.clear()
