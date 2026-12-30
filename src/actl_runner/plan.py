"""What a run does next. Pure: no I/O, no clock."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

LIVE = frozenset({"pending", "starting", "held", "running", "limited"})
FINAL = frozenset({"done", "error", "stopped"})
FOLLOWED = frozenset({"running", "limited", "blocked"})  # tasks that have an agent to watch
GONE_TICKS = 3  # ticks without a record before the agent counts as gone
LOST_START_S = 120.0  # a start that left no record is tried again after this
OFFLINE_GIVE_UP = 30 * 60
BACKGROUND_REASON = "waiting on background work"
JOIN_PREFIX = "not joined: "
CAP_PREFIX = "cap: "
OFF_REASON = "the runner is off in config.toml"
# a task held by the runner itself is tried again without a release
OWN_HOLDS = (CAP_PREFIX, OFF_REASON)


def find(run: Mapping[str, Any], task: Mapping[str, Any], records: Mapping[str, Any]) -> Any:
    """The record of the task's agent, or None."""
    return records.get(task.get("ref") or "")


def state_of(record: Mapping[str, Any]) -> tuple[str | None, str, str]:
    """(task status, reason, error) that a record means; None when it says nothing new."""
    state = record["state"]
    if state == "limited":
        return "limited", "", ""
    if state == "working":
        return "running", "", ""
    if state == "done":
        if record.get("background"):
            return "running", BACKGROUND_REASON, ""
        return "done", "", ""
    if state == "idle":
        return ("running", "", "") if record.get("startup_idle") else ("done", "", "")
    if state in ("waiting_input", "error", "needs_permission"):
        return "blocked", "", ""
    if state == "dead":
        return "error", "", "agent died before finishing"
    return None, "", ""


def _follow(run: Mapping[str, Any], t: Mapping[str, Any], view: Mapping[str, Any]) -> list[dict]:
    """The actions for one task that has an agent."""
    r = find(run, t, view["records"])
    base = {"task": t["id"], "from": t["status"]}
    if not r:
        host = str(t.get("ref") or "").partition("/")[0]
        polled = view.get("polled", {}).get(host)
        if host in view.get("stale_hosts", ()) or polled is None:
            return []
        if polled < (t.get("started_at") or 0):
            return []  # that machine has not been asked since the start
        count = t.get("missing", 0) + 1
        if count < GONE_TICKS:
            return [{**base, "op": "missing", "count": count}]
        return [{**base, "op": "set", "status": "error", "error": "agent is gone"}]
    actions: list[dict] = []
    if t.get("missing"):
        actions.append({**base, "op": "missing", "count": 0})
    if r.get("host") in view.get("stale_hosts", ()):
        return []
    new, reason, error = state_of(r)
    status = t["status"]
    reset = r.get("limit_reset")
    kept = t.get("reason", "")
    # what a continue ran into stays while the limit lasts; a failed join stays while it works
    keeps = new == "limited" == status or (new == "running" and kept.startswith(JOIN_PREFIX))
    waits = reason or (kept if keeps else "")
    if new and (new != status or waits != kept or reset != t.get("limit_reset")):
        a = {**base, "op": "set", "status": new, "last_output": r.get("last_output")}
        a |= {"reason": waits, "limit_reset": reset}
        if error:
            a["error"] = error
        actions.append(a)
    status = new or status
    since = r.get("state_since")
    if status == "limited" and view["due"].get(t["ref"]) and t.get("continued_since") != since:
        actions.append(
            {"op": "continue", "task": t["id"], "from": status, "ref": t["ref"], "since": since}
        )
    return actions


def _recover(t: Mapping[str, Any], view: Mapping[str, Any], now: float) -> dict | None:
    """A task whose start was never recorded: take its agent over, or try again."""
    base = {"task": t["id"], "from": t["status"]}
    ref = view.get("found", {}).get(t["id"])
    if t["id"] in view.get("misplaced", {}):  # a second agent must not do the same work
        error = f"{view['misplaced'][t['id']]} was started for this task, but in another directory"
        return {**base, "op": "set", "status": "error", "error": error}
    if ref:
        name = view["records"].get(ref, {}).get("name") or ""
        return {**base, "op": "set", "status": "running", "ref": ref, "agent_name": name}
    if t["status"] != "starting":
        return None
    age = now - (t.get("started_at") or 0)
    if (t["spec"].get("host") or "") in view.get("stale_hosts", ()):
        if age < OFFLINE_GIVE_UP:
            return None
        error = f"{t['spec']['host']} stayed down during the start"
        return {**base, "op": "set", "status": "error", "error": error}
    if age < LOST_START_S:
        return None
    return {**base, "op": "set", "status": "pending"}


def plan(run: dict, view: dict, now: float) -> list[dict]:
    """Pure decision function: actions to apply this tick."""
    tasks = run["tasks"]
    actions: list[dict] = []
    running = 0
    for t in tasks:
        status = t["status"]
        if status in ("starting", "pending", "held") and not t.get("ref"):
            found = _recover(t, view, now)
            if found:
                actions.append(found)
                status = found["status"]
        elif status in FOLLOWED:
            for a in _follow(run, t, view):
                actions.append(a)
                if a["op"] == "set":
                    status = a["status"]
        if status in ("running", "starting"):
            running += 1
    if run.get("stopped"):
        return actions
    slots = run["max_parallel"] - running
    taken = {a["task"] for a in actions}
    for t in tasks:
        if t["status"] not in ("pending", "held") or t["id"] in taken:
            continue
        reason = view["holds"].get(t["spec"]["kind"])
        base = {"task": t["id"], "from": t["status"]}
        if reason:
            if t["status"] != "held" or t.get("reason") != reason:
                actions.append({**base, "op": "hold", "reason": reason})
            continue
        if t["status"] == "held" and not str(t.get("reason", "")).startswith(OWN_HOLDS):
            actions.append({**base, "op": "release"})
        if slots > 0 and (t.get("retry_at") or 0) <= now:
            actions.append({**base, "op": "start"})
            slots -= 1
    return actions


def apply(run: dict, actions: list[dict], now: float) -> None:
    """The state changes of "set", "hold", "release" and "missing"; "start" and "continue" are
    done by the driver. An action is dropped when the task no longer has the status it was
    decided on."""
    by_id: dict[str, dict] = {}
    for t in run["tasks"]:
        by_id.setdefault(t["id"], t)
    expected = {task: t["status"] for task, t in by_id.items()}
    for a in actions:
        t = by_id.get(a["task"])
        if t is None or expected[a["task"]] != a["from"]:
            continue
        if a["op"] == "hold":
            t.update(status="held", reason=a["reason"], first_fail_at=None)
        elif a["op"] == "release":
            t.update(status="pending", reason="")
        elif a["op"] == "missing":
            t["missing"] = a["count"]
        elif a["op"] == "set":
            t["status"] = a["status"]
            t["reason"] = a.get("reason", "")
            if "limit_reset" in a:
                t["limit_reset"] = a["limit_reset"]
            if a.get("ref"):
                t.update(ref=a["ref"], agent_name=a["agent_name"], missing=0, first_fail_at=None)
            if a.get("last_output"):
                t["last_output"] = a["last_output"]
            if a.get("error"):
                t["error"] = a["error"]
            if a["status"] == "pending" and run.get("stopped"):
                t["status"] = "stopped"
            if t["status"] in FINAL:
                t["finished_at"] = now


def finished(run: Mapping[str, Any]) -> bool:
    return not any(t["status"] in LIVE for t in run["tasks"])


def summary(run: Mapping[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for t in run["tasks"]:
        counts[t["status"]] = counts.get(t["status"], 0) + 1
    return counts
