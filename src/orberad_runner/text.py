"""What the command line prints."""

from __future__ import annotations

import time
from typing import Any

from orberad.cli.output import clean, fit, pad, width

from orberad_runner import plan, taskfile

NOTE_MAX = 60
ORDER = (
    "running", "starting", "held", "pending", "limited", "blocked", "done", "error", "stopped",
)  # fmt: skip


def agent(task: dict[str, Any]) -> str:
    if not task.get("ref"):
        return "-"
    name = task.get("agent_name")
    return clean(f"{task['ref']} ({name})" if name else task["ref"])


def note(task: dict[str, Any], *, output: bool = True) -> str:
    """Why a task is where it is; with `output` a done task shows the first line of its answer."""
    status = task["status"]
    if status == "error":
        return clean(task.get("error") or "")
    if status == "blocked":
        return "waiting for you"
    if status == "limited":
        reset = task.get("limit_reset")
        found = "limit"
        if reset:
            found = f"limit, continue after ↻{time.strftime('%H:%M', time.localtime(reset))}"
        return found + (f" · {clean(task['reason'])}" if task.get("reason") else "")
    if status == "done":
        first = (task.get("last_output") or "").strip().split("\n")[0]
        return fit(clean(first), NOTE_MAX) if output else ""
    return clean(task.get("reason") or "")


def change_line(ts: float, task: dict[str, Any], *, width: int = 0) -> str:
    """One line per status change: time, task, status, and what goes with it."""
    status = task["status"]
    said = agent(task) if status == "running" and task.get("ref") else note(task, output=False)
    if status == "running" and task.get("reason"):
        said += f" · {clean(task['reason'])}"
    stamp = time.strftime("%H:%M:%S", time.localtime(ts))
    return f"{stamp} {pad(task['id'], width)}  {pad(status, 8)} {said}".rstrip()


def header(run: dict[str, Any], *, dry: bool, limits: bool, state: str = "") -> str:
    name = "run (dry run)" if dry else f"run {run['run_id']}"
    count = len(run["tasks"])
    parts = [name, state] if state else [name, f"{count} task{'s' if count != 1 else ''}"]
    hold = f"hold at {run['hold_at']:.0f}%"
    if not limits:
        hold += " (needs the limits plugin; only limited agents hold starts)"
    parts += [f"max {run['max_parallel']}", hold]
    if state:
        parts.append(f"file {clean(run['file'])}")
    return " · ".join(parts)


def table(rows: list[tuple[str, ...]]) -> list[str]:
    widths = [max(width(row[i]) for row in rows) for i in range(len(rows[0]))]
    return [
        "  ".join(pad(cell, w) for cell, w in zip(row, widths, strict=True)).rstrip()
        for row in rows
    ]


def dry_table(tasks: list[dict[str, Any]], own_host: str) -> list[str]:
    shared = taskfile.shared(tasks)
    rows = [("ID", "KIND", "HOST", "WHERE", "NOTE")]
    for t in tasks:
        spec = t["spec"]
        where = clean(spec["cwd"])
        if spec["worktree"] is not None:
            where += " (worktree)"
        said = note(t) if t["status"] == "error" else clean(shared.get(t["id"], ""))
        if t.get("would_hold"):
            waits = f"would be held: {clean(t['would_hold'])}"
            said = f"{waits} · {said}" if said else waits
        host = clean(spec["host"] or own_host)
        rows.append((t["id"], clean(spec["kind"]), host, where, said))
    return table(rows)


def task_table(run: dict[str, Any]) -> list[str]:
    rows = [("ID", "STATUS", "AGENT", "NOTE")]
    rows += [(t["id"], t["status"], agent(t), note(t)) for t in run["tasks"]]
    return table(rows)


def counts(found: dict[str, int], separator: str) -> str:
    return separator.join(f"{found[s]} {s}" for s in ORDER if found.get(s))


def runs_table(rows: list[dict[str, Any]]) -> list[str]:
    lines = [("RUN", "STATE", "TASKS")]
    lines += [(r["run_id"], r["state"], counts(r["counts"], " · ")) for r in rows]
    return table(lines)


def summary(run: dict[str, Any]) -> str:
    return f"run {run['run_id']} finished: {counts(plan.summary(run), ', ')}"
