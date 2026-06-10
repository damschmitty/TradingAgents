"""Outbound notification path for the trading agent.

Single entry point ``notify(severity, title, body)`` used by runner/service/
circuit_breaker/order_journal to surface non-OK conditions out of the silent
scheduled-run loop. Two best-effort sinks, neither of which may ever raise into
the caller:

1. Windows Event Log (ALWAYS attempted): pywin32 -> eventcreate.exe -> loguru.
2. Webhook (OPT-IN): POSTs JSON only if ``TRADING_NOTIFY_WEBHOOK`` is set.

Pure stdlib + ``requests`` (already an installed dependency). No network or
Event-Log calls happen at import time. Notification bodies must carry only
status/counts/pnl/reasons -- never API keys or other secrets.
"""

from __future__ import annotations

import os
import subprocess

from loguru import logger

# Valid severities per the shared contract. Anything else is still delivered
# (mapped to the ERROR tier) rather than dropped.
_SEVERITIES = {
    "INFO",
    "WARNING",
    "DEGRADED",
    "FAILED",
    "HALTED",
    "CRITICAL",
    "INFRA_ERROR",
}

# severity -> (eventcreate /T value, loguru level name)
_EVENTCREATE_TYPE = {
    "INFO": "INFORMATION",
    "WARNING": "WARNING",
    "DEGRADED": "ERROR",
    "FAILED": "ERROR",
    "HALTED": "ERROR",
    "CRITICAL": "ERROR",
    "INFRA_ERROR": "ERROR",
}

_LOGURU_LEVEL = {
    "INFO": "INFO",
    "WARNING": "WARNING",
    "DEGRADED": "ERROR",
    "FAILED": "ERROR",
    "HALTED": "ERROR",
    "CRITICAL": "CRITICAL",
    "INFRA_ERROR": "ERROR",
}

_EVENT_SOURCE = "TradingAgent"
_EVENT_ID = 1000

# Truncation guards so a runaway body can't blow up the Event Log / webhook.
_MAX_TITLE = 120
_MAX_BODY = 1500


def _clamp(value, limit: int) -> str:
    """Coerce to ``str`` and clamp to ``limit`` characters."""
    text = "" if value is None else str(value)
    if len(text) > limit:
        return text[:limit]
    return text


def _write_event_log(severity: str, title: str, body: str) -> None:
    """Best-effort Windows Event Log write. Never raises.

    Tries pywin32 ReportEvent first, then eventcreate.exe, then degrades to a
    loguru line at the matching level. Every layer swallows its own exception.
    """
    message = "{}: {}".format(title, body)

    # 1) pywin32 ReportEvent.
    try:
        import win32evtlog  # type: ignore
        import win32evtlogutil  # type: ignore

        if severity in ("DEGRADED", "FAILED", "HALTED", "CRITICAL", "INFRA_ERROR"):
            event_type = win32evtlog.EVENTLOG_ERROR_TYPE
        elif severity == "WARNING":
            event_type = win32evtlog.EVENTLOG_WARNING_TYPE
        else:
            event_type = win32evtlog.EVENTLOG_INFORMATION_TYPE

        win32evtlogutil.ReportEvent(
            _EVENT_SOURCE,
            _EVENT_ID,
            eventType=event_type,
            strings=[message],
        )
        return
    except Exception:
        pass

    # 2) eventcreate.exe fallback.
    try:
        evt_type = _EVENTCREATE_TYPE.get(severity, "ERROR")
        subprocess.run(
            [
                "eventcreate.exe",
                "/T", evt_type,
                "/ID", str(_EVENT_ID),
                "/L", "APPLICATION",
                "/SO", _EVENT_SOURCE,
                "/D", message,
            ],
            capture_output=True,
            check=False,
            timeout=10,
        )
        return
    except Exception:
        pass

    # 3) loguru last resort.
    try:
        level = _LOGURU_LEVEL.get(severity, "ERROR")
        logger.log(level, "notify[{}] {}", severity, message)
    except Exception:
        pass


def _post_webhook(severity: str, title: str, body: str) -> None:
    """Best-effort opt-in webhook POST. Never raises.

    Skips silently when ``TRADING_NOTIFY_WEBHOOK`` is unset or blank.
    """
    url = os.environ.get("TRADING_NOTIFY_WEBHOOK")
    if not url or not url.strip():
        return

    # ET timestamp; degrade to "" if experiment_config is unavailable.
    try:
        from experiment_config import et_now

        ts = et_now().isoformat()
    except Exception:
        ts = ""

    try:
        import requests

        requests.post(
            url,
            json={
                "severity": severity,
                "title": title,
                "body": body,
                "ts": ts,
            },
            timeout=5,
        )
    except Exception:
        pass


def notify(severity: str, title: str, body: str) -> None:
    """Surface a notification to the Event Log and (if configured) a webhook.

    Always attempts the Windows Event Log; POSTs to ``TRADING_NOTIFY_WEBHOOK``
    only when that env var is set. Never raises into the caller and never
    includes secrets -- callers pass counts/pnl/reasons only.
    """
    sev = severity if severity in _SEVERITIES else "CRITICAL"
    clamped_title = _clamp(title, _MAX_TITLE)
    clamped_body = _clamp(body, _MAX_BODY)

    try:
        _write_event_log(sev, clamped_title, clamped_body)
    except Exception:
        pass

    try:
        _post_webhook(sev, clamped_title, clamped_body)
    except Exception:
        pass


if __name__ == "__main__":
    notify("INFO", "notify self-test", "hello")
