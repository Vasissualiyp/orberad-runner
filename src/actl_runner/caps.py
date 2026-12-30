"""The plugin's own caps, whoever created the run: starts in an hour over all runs, counted
before each start, and agents of all runs at once. One lock makes both hold across processes."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractContextManager
from typing import Any

from agentctl_core.kernel.paths import Paths
from agentctl_core.kernel.store import JsonStore

from actl_runner import plan, runs
from actl_runner.settings import Settings

WINDOW_S = 3600.0


def _ledger(paths: Paths) -> JsonStore:
    return JsonStore(runs.folder(paths) / "starts.json")


def lock(paths: Paths) -> AbstractContextManager[None]:
    """Held around "may one more start?" and the marks that follow. Never take it while holding
    the lock of a run."""
    return _ledger(paths).lock()


def _recent(data: Mapping[str, Any], now: float) -> list[float]:
    times = data.get("starts")
    times = times if isinstance(times, list) else []
    return [t for t in times if isinstance(t, (int, float)) and abs(now - t) < WINDOW_S]


def at_work(paths: Paths, seen: Mapping[str, Any]) -> int:
    """Agents of all runs that are being started or still at work. What the fleet says of an
    agent counts over what its run last saw, so that a run nobody drives frees its places. `seen` is
    what the driver knows of the fleet."""
    records, stale = seen["records"], seen["stale_hosts"]
    count = 0
    for run in runs.all_runs(paths):
        for t in run["tasks"]:
            if t["status"] == "starting":
                count += 1
            elif t["status"] in ("running", "limited", "blocked") and t.get("ref"):
                rec = records.get(t["ref"])
                if rec is None or rec.get("host") in stale:
                    count += t["status"] != "blocked" and not _gone(t, seen)
                else:
                    count += plan.state_of(rec)[0] in ("running", "limited")
    return count


def _gone(task: Mapping[str, Any], seen: Mapping[str, Any]) -> bool:
    """Whether the machine was asked well after the start and has no such agent."""
    host = task["ref"].partition("/")[0]
    if task["ref"] in seen["records"] or host in seen["stale_hosts"]:
        return False
    return seen["polled"].get(host, 0.0) - (task.get("started_at") or 0) > plan.LOST_START_S


def refusal(paths: Paths, s: Settings, seen: Mapping[str, Any], now: float) -> str | None:
    """Why one more start has to wait, or None. Call with `lock` held."""
    if len(_recent(_ledger(paths).read(), now)) >= s.starts_per_hour:
        return f"{plan.CAP_PREFIX}{s.starts_per_hour} starts an hour"
    if at_work(paths, seen) >= s.max_running:
        return f"{plan.CAP_PREFIX}{s.max_running} agents running"
    return None


def count(paths: Paths, now: float) -> None:
    _ledger(paths).update(lambda d: {"starts": [*_recent(d, now), now]})


def refund(paths: Paths, at: float) -> None:
    """Take back a start that core refused to make."""

    def change(data: dict) -> dict:
        times = list(data.get("starts") or [])
        if at in times:
            times.remove(at)
        return {"starts": times}

    _ledger(paths).update(change)
