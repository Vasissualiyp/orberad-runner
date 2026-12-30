"""Why new starts of a harness wait, and whether a limited agent may be told to continue."""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable, Mapping
from typing import Any

from agentctl_core.kernel.clock import parse

WEEK_HOLD = 98.0
QUIET_S = 600.0  # unknown reset, and the limits plugin holds nothing: continue after this long


def _ask(service: Any, name: str, *args: Any) -> Any:
    try:
        return getattr(service, name)(*args)
    except Exception:  # another plugin's code: its failure must not stop the run
        logging.getLogger("actl.runner").warning("limits.windows %s failed", name, exc_info=True)
        return None


def _window_reason(kind: str, service: Any, hold_at: float) -> str | None:
    snapshot = _ask(service, "snapshot") or {}
    tool = next((t for t in snapshot.get("tools", ()) if t.get("id") == kind), None)
    windows = {w.get("id"): w for w in (tool or {}).get("windows", ())}
    for name, label, threshold, shown in (
        ("five_hour", "5h", hold_at, "%H:%M"),
        ("seven_day", "wk", WEEK_HOLD, "%a %H:%M"),
    ):
        w = windows.get(name)
        if w and float(w.get("used_percent") or 0) >= threshold:
            reason = f"{kind} {label} {float(w['used_percent']):.0f}%"
            if w.get("resets_at"):
                reason += f" ↻{time.strftime(shown, time.localtime(float(w['resets_at'])))}"
            return reason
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
    `records` are those of hosts that are not stale."""
    if service is not None:
        held = _ask(service, "hold", kind)
        if held:
            return str(held.get("reason") or f"{kind} limit")[:200]
        reason = _window_reason(kind, service, hold_at)
        if reason:
            return reason
    for r in records:
        if r.get("kind") == kind and r.get("state") == "limited" and not r.get("parent"):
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
