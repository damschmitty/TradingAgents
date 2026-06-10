"""
trading_client.py — stdlib-only HTTP client for trading service.

Wrapper invoked by DeerFlow skills via the bash tool.
Reads TRADING_SERVICE_TOKEN from D:/Claude/Projects/tradingagent/.env
so the token never appears in the agent's context.

Usage:
    python trading_client.py healthz       # liveness probe (no auth)
    python trading_client.py status        # GET /status
    python trading_client.py run           # POST /run

Exit codes:
    0  success (HTTP 2xx)
    1  HTTP error (4xx/5xx — body printed)
    2  service unreachable
    3  config error (missing token)

Output: JSON to stdout (suitable for the skill agent to parse).
"""
from __future__ import annotations

import json
import os
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
DEFAULT_BASE = "http://127.0.0.1:8765"
DEFAULT_TIMEOUT_SEC = 1800  # 30 min cap for /run; /status is fast


def _read_env_kv(path: Path, key: str) -> str | None:
    """Tiny .env reader (no dotenv dep so this script is self-contained)."""
    if not path.exists():
        return None
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(key + "="):
            value = line[len(key) + 1:]
            # Strip inline comments and surrounding quotes
            for quote in ('"', "'"):
                if value.startswith(quote) and quote in value[1:]:
                    return value[1:value.index(quote, 1)]
            # Inline comment: split at first whitespace+#
            if "#" in value:
                value = value.split("#", 1)[0].rstrip()
            return value.strip()
    return None


def _request(method: str, path: str, *, headers: dict, timeout: int) -> tuple[int, str]:
    url = f"{DEFAULT_BASE}{path}"
    req = urllib.request.Request(url, method=method, headers=headers, data=b"" if method == "POST" else None)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, socket.timeout, ConnectionRefusedError, OSError) as e:
        return -1, f"unreachable: {e}"


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] not in ("healthz", "status", "run"):
        print(json.dumps({"error": "usage: trading_client.py [healthz|status|run]"}))
        return 3
    cmd = sys.argv[1]

    # /healthz: no auth, fast
    if cmd == "healthz":
        code, body = _request("GET", "/healthz", headers={}, timeout=5)
        print(body if code == 200 else json.dumps({"error": "service unreachable", "detail": body}))
        return 0 if code == 200 else 2

    # /status and /run: need token
    token = _read_env_kv(ENV_FILE, "TRADING_SERVICE_TOKEN") or os.environ.get("TRADING_SERVICE_TOKEN")
    if not token:
        print(json.dumps({"error": "TRADING_SERVICE_TOKEN missing in .env"}))
        return 3
    headers = {"X-Token": token, "Content-Type": "application/json"}

    if cmd == "status":
        code, body = _request("GET", "/status", headers=headers, timeout=30)
    else:  # run
        code, body = _request("POST", "/run", headers=headers, timeout=DEFAULT_TIMEOUT_SEC)

    print(body)
    if code == 200:
        return 0
    if code == -1:
        return 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
