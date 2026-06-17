"""Arctic-Shift fetch resilience: transient failures must be retried, and the
data-quality warning must fire only after retries are exhausted.

Regression guard for the nightly ``arcticshift_unavailable`` (HTTP 422) blips —
the identical request succeeds on retry, so a single transient failure should
no longer silently drop a subreddit's posts for the ticker.
"""

import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import pytest

from tradingagents.dataflows import reddit
from tradingagents import runtime_warnings


class _FakeResp:
    """Minimal context-manager stand-in for ``urlopen``'s return value."""

    def __init__(self, payload: dict):
        self._body = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


def _http_error(code: int, headers=None) -> HTTPError:
    return HTTPError("http://arctic-shift/api", code, "err", headers, None)


_POSTS = {"data": [{"title": "AMZN to the moon", "score": 12, "num_comments": 3}]}


@pytest.mark.unit
class FetchSubredditRetryTests(unittest.TestCase):
    def setUp(self):
        runtime_warnings.clear()
        # Never actually sleep during retry backoff.
        sleep_patch = patch("tradingagents.dataflows.reddit.time.sleep")
        self.mock_sleep = sleep_patch.start()
        self.addCleanup(sleep_patch.stop)

    def _patch_urlopen(self, side_effect):
        p = patch("tradingagents.dataflows.reddit.urlopen", side_effect=side_effect)
        self.mock_urlopen = p.start()
        self.addCleanup(p.stop)

    def test_transient_422_then_success_returns_posts_without_warning(self):
        self._patch_urlopen([_http_error(422), _FakeResp(_POSTS)])

        posts = reddit._fetch_subreddit("AMZN", "investing", 5, 10.0)

        self.assertEqual(len(posts), 1)
        self.assertEqual(self.mock_urlopen.call_count, 2)
        self.assertEqual(runtime_warnings.take_warnings(), [])

    def test_network_error_then_success_returns_posts_without_warning(self):
        self._patch_urlopen([URLError("connection reset"), _FakeResp(_POSTS)])

        posts = reddit._fetch_subreddit("AMZN", "stocks", 5, 10.0)

        self.assertEqual(len(posts), 1)
        self.assertEqual(self.mock_urlopen.call_count, 2)
        self.assertEqual(runtime_warnings.take_warnings(), [])

    def test_exhausted_retries_records_unavailable_warning(self):
        self._patch_urlopen([_http_error(422), _http_error(422), _http_error(422)])

        posts = reddit._fetch_subreddit("GOOGL", "stocks", 5, 10.0, retries=2)

        self.assertEqual(posts, [])
        self.assertEqual(self.mock_urlopen.call_count, 3)  # 1 + 2 retries
        warnings = runtime_warnings.take_warnings()
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["kind"], "arcticshift_unavailable")
        self.assertIn("HTTP 422", warnings[0]["detail"])

    def test_non_retryable_status_is_not_retried(self):
        self._patch_urlopen([_http_error(404), _FakeResp(_POSTS)])

        posts = reddit._fetch_subreddit("AAPL", "investing", 5, 10.0, retries=2)

        self.assertEqual(posts, [])
        self.assertEqual(self.mock_urlopen.call_count, 1)  # no retry on 404
        warnings = runtime_warnings.take_warnings()
        self.assertEqual(len(warnings), 1)
        self.assertIn("HTTP 404", warnings[0]["detail"])

    def test_rate_limit_uses_distinct_warning_kind(self):
        self._patch_urlopen([_http_error(429), _http_error(429), _http_error(429)])

        posts = reddit._fetch_subreddit("NVDA", "wallstreetbets", 5, 10.0, retries=2)

        self.assertEqual(posts, [])
        warnings = runtime_warnings.take_warnings()
        self.assertEqual(warnings[0]["kind"], "arcticshift_rate_limited")

    def test_retry_after_header_honoured_for_429(self):
        import email.message

        hdrs = email.message.Message()
        hdrs["Retry-After"] = "3"
        self._patch_urlopen([_http_error(429, headers=hdrs), _FakeResp(_POSTS)])

        posts = reddit._fetch_subreddit("NVDA", "stocks", 5, 10.0, retries=2, backoff=0.8)

        self.assertEqual(len(posts), 1)
        # Backoff should reflect the Retry-After value, not the 0.8 base.
        self.mock_sleep.assert_called_once_with(3.0)


if __name__ == "__main__":
    unittest.main()
