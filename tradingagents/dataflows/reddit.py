"""Reddit search fetcher for ticker-specific discussion posts.

History (chronological):
  - Pre-2023: anonymous reddit.com/r/<sub>/search.json worked.
  - 2023: Reddit's API crackdown — anonymous JSON returns 403, OAuth
    becomes mandatory.
  - 2025: Reddit added a pre-approval gate to the official Data API
    (2-4 week wait, may be rejected). PullPush.io was the obvious
    successor — until its ingestion stopped around 2025-05.
  - 2026-06: we landed here. Arctic-Shift (photon-reddit.com) keeps
    a fresh index — posts from minutes ago — with no auth, no key,
    same fields. So this module talks to Arctic-Shift.

Returns formatted plaintext blocks ready for prompt injection. Degrades
gracefully — returns a placeholder string rather than raising, and
records a ``data_warning`` via ``runtime_warnings`` so the runner can
attach it to the decision record and the dashboard can surface
"Reddit data degraded today" alerts.

Migration to the official Reddit Data API later:
  1. Apply for non-commercial Data API access via
     https://support.reddithelp.com/hc/en-us/articles/14945211791892
     (2-4 week approval window in 2026).
  2. Once approved, create a "script" app at https://www.reddit.com/prefs/apps
     and copy client_id (14 chars under the app name) + client_secret
     (27 chars in the secret field).
  3. Set REDDIT_CLIENT_ID, REDDIT_CLIENT_SECRET, REDDIT_USER_AGENT in .env.
  4. Swap _SOURCE_URL / params / response parsing in this file back to
     the OAuth client-credentials flow — git history preserves what
     that looked like (commit prior to the 2026-06-01 Arctic-Shift swap).
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

logger = logging.getLogger(__name__)

# Module-relative import — keep this consistent with the other dataflow
# modules that import siblings from tradingagents.* paths.
from tradingagents.runtime_warnings import add_warning

# Arctic-Shift maintains a near-real-time mirror of Reddit submissions.
# Same shape as Reddit's own API — title / score / num_comments /
# created_utc / selftext / subreddit / author — but no auth required.
_SOURCE_URL = "https://arctic-shift.photon-reddit.com/api/posts/search"
_UA_DEFAULT = "tradingagents/0.2 (+https://github.com/TauricResearch/TradingAgents)"

# Default subreddits ordered roughly by signal density for ticker-specific
# discussion. wallstreetbets has the most volume but most noise; stocks /
# investing trend more measured. Caller can override.
DEFAULT_SUBREDDITS = ("wallstreetbets", "stocks", "investing")


def _user_agent() -> str:
    # Honour the existing env var so .env doesn't need a rename.
    return os.environ.get("REDDIT_USER_AGENT") or _UA_DEFAULT


def _fetch_subreddit(
    ticker: str,
    sub: str,
    limit: int,
    timeout: float,
) -> list[dict]:
    """Hit Arctic-Shift for the most recent ``limit`` posts mentioning
    ``ticker`` in ``sub``. Returns a list of post dicts in the standard
    Reddit shape (title / score / num_comments / created_utc / selftext /
    author / subreddit).

    ``query`` (Arctic-Shift's full-text search param) catches both
    title-mention and body-mention posts — broader than title-only,
    closer to what the sentiment analyst wants.

    On any failure: log + add a structured data_warning, return [].
    """
    qs = urlencode({
        "query": ticker,         # full-text search, equivalent to PRAW's q=
        "subreddit": sub,
        "limit": limit,
        "sort": "desc",          # newest first
    })
    url = f"{_SOURCE_URL}?{qs}"
    req = Request(
        url,
        headers={
            "User-Agent": _user_agent(),
            "Accept": "application/json",
        },
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read())
    except HTTPError as exc:
        if exc.code == 429:
            add_warning(
                "arcticshift_rate_limited",
                f"r/{sub} · {ticker}: HTTP 429 (Arctic-Shift rate limit hit)",
            )
        else:
            add_warning(
                "arcticshift_unavailable",
                f"r/{sub} · {ticker}: HTTP {exc.code}",
            )
        logger.warning("Arctic-Shift fetch failed for r/%s · %s: %s", sub, ticker, exc)
        return []
    except (URLError, json.JSONDecodeError, TimeoutError) as exc:
        add_warning(
            "arcticshift_unavailable",
            f"r/{sub} · {ticker}: {type(exc).__name__}",
        )
        logger.warning("Arctic-Shift fetch failed for r/%s · %s: %s", sub, ticker, exc)
        return []

    # Arctic-Shift returns {"data": [...post objects...]} — flat array,
    # no data.children nesting like Reddit's own API. Each entry already
    # has the fields the formatter needs.
    posts = payload.get("data") or []
    return [p for p in posts if isinstance(p, dict)]


def fetch_reddit_posts(
    ticker: str,
    subreddits: Iterable[str] = DEFAULT_SUBREDDITS,
    limit_per_sub: int = 5,
    timeout: float = 10.0,
    inter_request_delay: float = 0.4,
) -> str:
    """Fetch recent Reddit posts mentioning ``ticker`` across finance
    subreddits and return them as a formatted plaintext block.

    ``inter_request_delay`` keeps us under any per-IP rate limit even
    if the caller queries many subreddits in tight succession.
    """
    blocks = []
    total_posts = 0
    for i, sub in enumerate(subreddits):
        if i > 0:
            time.sleep(inter_request_delay)
        posts = _fetch_subreddit(ticker, sub, limit_per_sub, timeout)
        total_posts += len(posts)
        if not posts:
            blocks.append(f"r/{sub}: <no posts found mentioning {ticker.upper()} in the past 7 days>")
            continue

        lines = [f"r/{sub} — {len(posts)} recent posts mentioning {ticker.upper()}:"]
        for p in posts:
            title = (p.get("title") or "").replace("\n", " ").strip()
            score = p.get("score", 0)
            comments = p.get("num_comments", 0)
            created = p.get("created_utc")
            created_str = (
                time.strftime("%Y-%m-%d", time.gmtime(created)) if created else "?"
            )
            selftext = (p.get("selftext") or "").replace("\n", " ").strip()
            if len(selftext) > 240:
                selftext = selftext[:240] + "…"
            lines.append(
                f"  [{created_str} · {score:>4}↑ · {comments:>3}c] {title}"
                + (f"\n    body excerpt: {selftext}" if selftext else "")
            )
        blocks.append("\n".join(lines))

    if total_posts == 0:
        return (
            f"<no Reddit posts found mentioning {ticker.upper()} across "
            f"{', '.join(f'r/{s}' for s in subreddits)} in the past 7 days>"
        )
    return "\n\n".join(blocks)
