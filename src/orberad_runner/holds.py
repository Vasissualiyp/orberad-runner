"""Why new starts of a harness wait, and whether a limited agent may be told to continue."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Iterable, Mapping
from typing import Any

from orberad.cli.output import clean
from orberad.kernel.clock import parse
from orberad.kernel.text import one_line

WEEK_HOLD = 98.0  # every window but the 5-hour one, which has `hold_at`
LABEL_MAX = 12
QUIET_S = 600.0  # unknown reset, and the limits plugin holds nothing: continue after this long


def _ask(service: Any, name: str, *args: Any) -> Any:
    try:
        return getattr(service, name)(*args)
    except Exception:  # another plugin's code: its failure must not stop the run
        logging.getLogger("orberad.runner").warning("limits.windows %s failed", name, exc_info=True)
        return None


def _number(value: Any) -> float | None:
    """A finite number, also when it came as text; None for anything else."""
    if isinstance(value, bool):
        return None
    try:
        found = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return found if math.isfinite(found) else None


def _reset_text(at: float, shown: str) -> str:
    try:
        return f" ↻{time.strftime(shown, time.localtime(at))}"
    except (ValueError, OverflowError, OSError):  # not a time that can be shown
        return ""


def _dicts(value: Any) -> list[dict]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, (list, tuple)) else []


def _window_reason(kind: str, service: Any, hold_at: float, now: float) -> str | None:
    """The first window that is full enough to wait for: 5 hours, the week, then any other that
    the service names for this tool. A window whose reset has passed is unused; old numbers
    without a reset do not count, for nothing would ever end that wait."""
    snapshot = _ask(service, "snapshot")
    tools = _dicts(snapshot.get("tools")) if isinstance(snapshot, dict) else []
    tool = next((t for t in tools if t.get("id") == kind), {})
    windows = [(str(w.get("id") or ""), w) for w in _dicts(tool.get("windows"))]
    rank = {"five_hour": 0, "seven_day": 1}
    for name, w in sorted(windows, key=lambda found: rank.get(found[0], len(rank))):
        threshold, label, shown = {
            "five_hour": (hold_at, "5h", "%H:%M"),
            "seven_day": (WEEK_HOLD, "wk", "%a %H:%M"),
        }.get(name, (WEEK_HOLD, "", "%d %b %H:%M"))
        used, resets_at = _number(w.get("used_percent")), _number(w.get("resets_at"))
        over = resets_at <= now if resets_at else bool(tool.get("stale"))
        if used is not None and used >= threshold and not over:
            label = label or one_line(clean(str(w.get("label") or name)), LABEL_MAX) or "window"
            reason = f"{kind} {label} {used:.0f}%"
            return reason + (_reset_text(resets_at, shown) if resets_at else "")
    return None


def hold_reason(
    kind: str,
    *,
    service: Any | None,
    records: Iterable[Mapping[str, Any]],
    hold_at: float,
    now: float,
) -> str | None:
    """The first of: a window used up, a window nearly used up, a limited agent of the kind.
    `records` are those of hosts that are not stale. An agent whose known reset has passed holds
    nothing: it may be one that nobody will ever tell to continue."""
    if service is not None:
        held = _ask(service, "hold", kind)
        if held:
            return str(held.get("reason") or f"{kind} limit")[:200]
        reason = _window_reason(kind, service, hold_at, now)
        if reason:
            return reason
    for r in records:
        if r.get("kind") == kind and r.get("state") == "limited" and not r.get("parent"):
            reset = r.get("limit_reset")
            if reset is None or reset > now:
                return f"{kind} limited"
    return None


def continue_due(
    rec: Mapping[str, Any], *, service: Any | None, now: float, continue_after_s: float
) -> bool:
    """Whether the limit of a limited agent is over."""
    if rec.get("state") != "limited":
        return False
    reset = rec.get("limit_reset")
    if reset is not None:
        return reset <= now
    since = parse(rec.get("state_since"))
    if not since:
        return False
    if service is None:
        return now - since >= continue_after_s
    return now - since >= QUIET_S and _ask(service, "hold", rec.get("kind")) is None
