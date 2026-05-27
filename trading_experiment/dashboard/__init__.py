"""Trading Agent monitoring dashboard.

Lazy re-exports keep schema-only consumers from pulling in FastAPI/Jinja2.
Use ``from trading_experiment.dashboard import router`` once those deps
are installed; or import ``schema`` / ``aggregator`` directly without them.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from .app import router as router

_LAZY = {"router": ("app", "router"), "mount_static": ("app", "mount_static")}


def __getattr__(name: str):
    if name in _LAZY:
        mod_name, attr = _LAZY[name]
        from importlib import import_module
        return getattr(import_module(f"{__name__}.{mod_name}"), attr)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["router", "mount_static"]
