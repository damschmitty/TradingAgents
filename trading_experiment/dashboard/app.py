"""FastAPI router that serves /dashboard from the latest.json artifact.

Mount in the host app:

    from trading_experiment.dashboard import router as dashboard_router
    from trading_experiment.dashboard.app import mount_static

    app.include_router(dashboard_router, prefix="/dashboard")
    mount_static(app, prefix="/dashboard/static")

Or run this module directly for visual verification against a fixture:

    python -m trading_experiment.dashboard.app
"""

from __future__ import annotations

import html
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .schema import DashboardArtifact

PKG_DIR = Path(__file__).resolve().parent
TEMPLATE_DIR = PKG_DIR / "templates"
STATIC_DIR = PKG_DIR / "static"
FIXTURE_DIR = PKG_DIR / "fixtures"


def _artifact_path() -> Path:
    override = os.environ.get("TRADINGAGENTS_DASHBOARD_ARTIFACT")
    if override:
        return Path(override).expanduser()
    state_dir = os.environ.get("TRADING_STATE_DIR") or os.environ.get("TRADINGAGENTS_STATE_DIR", "state")
    return Path(state_dir) / "dashboard" / "latest.json"


def _load_artifact() -> Optional[DashboardArtifact]:
    path = _artifact_path()
    if not path.exists():
        return None
    with open(path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    return DashboardArtifact.model_validate(raw)


# ── Jinja filters ──────────────────────────────────────────────────────

MINUS = "−"


def _signed_usd(value: Optional[float]) -> str:
    if value is None:
        return MINUS
    sign = "+" if value >= 0 else MINUS
    return f"{sign}${abs(value):,.0f}" if abs(value) >= 1000 else f"{sign}${abs(value):,.2f}"


def _signed_usd_or_dash(value: Optional[float]) -> str:
    if value is None:
        return MINUS
    sign = "+" if value >= 0 else MINUS
    return f"{sign}{abs(value):,.2f}"


def _signed_pct(value: Optional[float], digits: int = 2) -> str:
    if value is None:
        return MINUS
    sign = "+" if value >= 0 else MINUS
    return f"{sign}{abs(value):.{digits}f}%"


def _short_date(s: Optional[str]) -> str:
    if not s:
        return ""
    try:
        d = datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        return s
    return d.strftime("%d %b")


def _fmt_run_ts(dt: Any) -> str:
    if dt is None:
        return ""
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        except ValueError:
            return dt
    return dt.strftime("%H:%M:%S ET")


def _fmt_next_run(dt: Any) -> str:
    if dt is None:
        return ""
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        except ValueError:
            return dt
    return dt.strftime("%H:%M ET · %d %b")


def _heatmap_col(date_iso: str) -> str:
    try:
        d = datetime.strptime(date_iso, "%Y-%m-%d")
    except ValueError:
        return date_iso
    dow = "MTWRFSU"[d.weekday()]
    return f"{dow} {d.strftime('%d')}"


_ACCENT_RE = re.compile(
    r"\{accent(?P<cls>\.[a-z]+)?\}(?P<inner>[^{}]+?)\{/accent(?:\.[a-z]+)?\}"
)


def _render_accents(text: str) -> str:
    """Convert ``{accent.warn}+12%{/accent}`` markers into the SOP's accent spans.

    Aggregator emits these markers; renderer expands them so the narrative
    obeys the SOP's typographic rule (numeric accents = Plex Mono + semantic
    color, surrounding prose = Plex Serif italic). Any free-text outside a
    marker is HTML-escaped — the LLM does not get to inject markup.
    """
    out, last = [], 0
    for m in _ACCENT_RE.finditer(text):
        out.append(html.escape(text[last:m.start()]))
        cls = (m.group("cls") or "").lstrip(".")
        cls_attr = f"accent {cls}" if cls else "accent"
        out.append(f'<span class="{cls_attr}">{html.escape(m.group("inner"))}</span>')
        last = m.end()
    out.append(html.escape(text[last:]))
    return "".join(out)


def _make_templates() -> Jinja2Templates:
    tmpl = Jinja2Templates(directory=str(TEMPLATE_DIR))
    tmpl.env.filters["signed_usd"] = _signed_usd
    tmpl.env.filters["signed_usd_or_dash"] = _signed_usd_or_dash
    tmpl.env.filters["signed_pct"] = _signed_pct
    tmpl.env.filters["short_date"] = _short_date
    tmpl.env.filters["fmt_run_ts"] = _fmt_run_ts
    tmpl.env.filters["fmt_next_run"] = _fmt_next_run
    tmpl.env.filters["heatmap_col"] = _heatmap_col
    tmpl.env.filters["render_accents"] = _render_accents
    return tmpl


_templates = _make_templates()


def _highlights_meta(artifact: DashboardArtifact) -> str:
    n_rules = 6
    fired = len(artifact.highlights)
    return f"{n_rules} rules · {fired} fired"


def _cost_class(artifact: DashboardArtifact) -> str:
    today = artifact.scorecard.llm_cost_today_usd
    avg = artifact.scorecard.llm_cost_7d_avg_usd
    if avg > 0 and today / avg > 1.5:
        return "warn"
    return ""


def _equity_json(artifact: DashboardArtifact) -> str:
    eq = artifact.equity_curve
    payload = {
        "points": [p.model_dump() for p in eq.points],
        "benchmark_available": eq.benchmark_available,
    }
    return json.dumps(payload, separators=(",", ":"))


_MOUNT_PREFIX = os.environ.get("TRADINGAGENTS_DASHBOARD_PREFIX", "/dashboard").rstrip("/")


def _asset_version() -> str:
    """Cache-bust static assets by the newest mtime under static/.

    Cheap (one stat per file at request time), and avoids both a stale-JS
    footgun and the cost of a manual version bump on every CSS/JS edit.
    """
    try:
        latest = max((p.stat().st_mtime for p in STATIC_DIR.glob("*") if p.is_file()), default=0)
        return str(int(latest))
    except OSError:
        return "0"


def _context(request: Request, artifact: Optional[DashboardArtifact]) -> dict:
    v = _asset_version()
    ctx: dict[str, Any] = {
        "artifact": artifact,
        "static_url": f"{_MOUNT_PREFIX}/static",
        "asset_version": v,
        "fragment_url": f"{_MOUNT_PREFIX}/fragment",
        "next_run_hint": None,
    }
    if artifact:
        ctx.update({
            "holdings": artifact.holdings,
            "highlights_meta": _highlights_meta(artifact),
            "cost_class": _cost_class(artifact),
            "equity_json": _equity_json(artifact),
        })
    return ctx


# ── Router ─────────────────────────────────────────────────────────────

router = APIRouter()


@router.get("/", response_class=HTMLResponse, name="dashboard_index")
async def dashboard_index(request: Request) -> HTMLResponse:
    artifact = _load_artifact()
    return _templates.TemplateResponse(request, "dashboard.html", _context(request, artifact))


@router.get("/fragment", response_class=HTMLResponse, name="dashboard_fragment")
async def dashboard_fragment(request: Request) -> HTMLResponse:
    artifact = _load_artifact()
    return _templates.TemplateResponse(request, "_fragment.html", _context(request, artifact))


@router.get("/artifact.json", response_class=JSONResponse, name="dashboard_artifact_json")
async def dashboard_artifact_json() -> JSONResponse:
    artifact = _load_artifact()
    if artifact is None:
        return JSONResponse({"error": "no artifact"}, status_code=404)
    return JSONResponse(json.loads(artifact.model_dump_json()))


def mount_static(app: FastAPI, prefix: str = "/dashboard/static") -> None:
    app.mount(prefix, StaticFiles(directory=str(STATIC_DIR)), name="dashboard-static")


# ── Standalone entry point for local visual verification ────────────────

def make_standalone_app() -> FastAPI:
    """Run dashboard alone against a fixture or local state/ dir."""
    app = FastAPI(title="Trading Agent Dashboard (standalone)")
    app.include_router(router, prefix="/dashboard")
    mount_static(app, prefix="/dashboard/static")

    @app.get("/", include_in_schema=False)
    async def _root():
        return HTMLResponse('<meta http-equiv="refresh" content="0; url=/dashboard/">')

    @app.get("/favicon.ico", include_in_schema=False)
    async def _favicon():
        return HTMLResponse(status_code=204)

    return app


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    if not os.environ.get("TRADINGAGENTS_DASHBOARD_ARTIFACT"):
        fixture = FIXTURE_DIR / "sample_latest.json"
        if fixture.exists():
            os.environ["TRADINGAGENTS_DASHBOARD_ARTIFACT"] = str(fixture)
            print(f"[dashboard] using fixture {fixture}", flush=True)

    port = int(os.environ.get("TRADINGAGENTS_DASHBOARD_PORT", "8765"))
    uvicorn.run(make_standalone_app(), host="127.0.0.1", port=port, log_level="info")
