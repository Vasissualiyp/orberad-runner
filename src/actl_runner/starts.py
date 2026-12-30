"""Starting a task's agent, finding it again after a crash, and telling it to continue."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Any

from agentctl_core import groups
from agentctl_core.hosts import route
from agentctl_core.kernel.errors import ActlError, RateLimited, Refused
from agentctl_core.model import ids
from agentctl_core.model.types import Actor, StartSpec

from actl_runner import plan
from actl_runner.settings import Settings

SURFACE = "plugin:runner"
MAX_TOKENS = 8  # tokens of earlier tries that a record may still carry
# a machine that gave one of these may have made the agent all the same
PERHAPS_MADE = ("timeout", "garbled")


def actor(run: Mapping[str, Any]) -> Actor:
    """Who started the run stays responsible for all it does, whoever drives it."""
    return Actor(surface=SURFACE, human=False, agent=run["actor"]["agent"])


def spec(run: Mapping[str, Any], task: Mapping[str, Any]) -> StartSpec:
    s = task["spec"]
    return StartSpec(
        kind=s["kind"],
        cwd=s["cwd"],
        actor=actor(run),
        prompt=s["prompt"],
        host=s["host"] or None,
        model=s["model"] or None,
        name=s["name"] or None,
        worktree=s["worktree"],
        group=s["group"] or None,
        join_project=s["join_project"] or None,
        origin="runner",
        tools=run["actor"].get("tools", "all"),
        refs={**s["refs"], "runner_run": run["run_id"], "runner_task": task["id"]},
        x={"runner": {"run": run["run_id"], "task": task["id"], "token": task["tokens"][-1]}},
    )


def _expand(path: str, env: Mapping[str, str]) -> str:
    if path == "~" or path.startswith("~/"):
        home = env.get("HOME")
        return os.path.realpath(home + path[1:]) if home else path
    return os.path.realpath(path)


def same_place(
    task: Mapping[str, Any], rec: Mapping[str, Any], env: Mapping[str, str] | None = None
) -> bool:
    """Whether the record works where the task asked."""
    s, found = task["spec"], str(rec.get("cwd") or "")
    asked = str(s["cwd"]) if s["host"] else _expand(s["cwd"], os.environ if env is None else env)
    tilde = asked.startswith("~")  # the home of another machine is not known here
    asked = asked.removeprefix("~").rstrip("/")
    if s["worktree"] is None:
        return found.endswith(asked) if tilde else found == asked
    if not rec.get("worktree"):
        return False
    path = PurePosixPath(asked)
    for top in (path, *path.parents):  # the repository, and its worktree beside it
        beside = f"{top}-wt-"
        if top.name and (beside in found if tilde else found.startswith(beside)):
            return True
    tree = PurePosixPath(found)  # or below [agents] worktree_root, as <repository>/<name>
    return "-wt-" not in tree.name and tree.parent.name in path.parts


def proves(
    run: Mapping[str, Any], task: Mapping[str, Any], rec: Mapping[str, Any], *, own_host: str
) -> bool:
    """Whether the record is of an unrecorded start of this task. A record proves nothing by
    naming a run: it needs the token stored before the start."""
    mark = rec.get("runner")
    if not isinstance(mark, Mapping) or rec.get("state") == "dead" or rec.get("parent"):
        return False
    if mark.get("run") != run["run_id"] or mark.get("task") != task["id"]:
        return False
    token, s = mark.get("token"), task["spec"]
    if not isinstance(token, str) or token not in task.get("tokens", ()):
        return False
    return rec.get("host") == (s["host"] or own_host) and rec.get("kind") == s["kind"]


def start(run: Mapping[str, Any], task: Mapping[str, Any], now: float, s: Settings) -> dict:
    """Start the task's agent; returns what changes in the task. "unmade" in the answer says
    that there is certainly no agent, "rate" that no further start should be tried now."""
    try:
        result = groups.start(spec(run, task))
    except RateLimited as error:
        after = error.retry_after
        reason = f"start cap: retry in {after} s"
        waits = {"status": "pending", "reason": reason, "retry_at": now + after}
        return {**waits, "first_fail_at": None, "unmade": True, "rate": True}
    except Refused as error:
        if error.code == "host_down":
            unmade = error.extra.get("status") not in PERHAPS_MADE
            return {**down(task, task["spec"]["host"], now, s), "unmade": unmade}
        return {"status": "error", "error": str(error)[:500]}
    except ActlError as error:
        return {"status": "error", "error": str(error)[:500]}
    except Exception as error:  # a task that breaks a start must not stop the others
        logging.getLogger("actl.runner").exception("start of %s failed", task["id"])
        return {"status": "error", "error": f"the start failed: {type(error).__name__}"}
    agent = result.agent
    reason = ""
    if result.join_error:
        reason = f"{plan.JOIN_PREFIX}{result.join_error['text']}"[:200]
    return {
        "status": "running",
        "ref": ids.ref(agent.host, agent.key),
        "agent_name": agent.name or "",
        "reason": reason,
        "first_fail_at": None,
        "missing": 0,
    }


def down(task: Mapping[str, Any], host: str, now: float, s: Settings) -> dict:
    """A machine that does not answer: try again next tick, a last time at offline_give_up_s, after
    which the driver gives up."""
    first = task.get("first_fail_at") or now
    return {
        "status": "pending",
        "reason": f"{host} is down",
        "first_fail_at": first,
        "retry_at": min(now + s.tick_s, first + s.offline_give_up_s),
    }


def send_continue(run: Mapping[str, Any], ref: str, since: str, reset_known: bool) -> str:
    """Tell a limited agent to continue; returns "" or why it was refused. With a known reset
    core checks the limit itself; otherwise only the state that was seen is written to."""
    try:
        if reset_known:
            route.continue_one(ref, actor=actor(run))
        else:
            route.send(ref, "continue", actor=actor(run), expect_since=since)
    except ActlError as error:
        return f"continue: {error}"[:200]
    return ""
