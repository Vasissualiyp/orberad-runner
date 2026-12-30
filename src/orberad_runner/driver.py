"""Drives a run: looks at the fleet, lets `plan` decide, does it, and saves what was decided.

Every save is a `JsonStore.update` that starts from the stored run and changes only what this
tick decided, so that `stop` from another process holds; no start and no network call happens
inside one."""

from __future__ import annotations

import logging
import os
import secrets
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO

from orberad.hosts import fleet, inventory
from orberad.kernel import selfcmd
from orberad.kernel.clock import Clock, iso
from orberad.kernel.errors import Refused
from orberad.kernel.journal import Journal
from orberad.kernel.paths import Paths
from orberad.kernel.types import Event
from orberad.model import ids

from orberad_runner import caps, holds, plan, runs, settings, starts, text
from orberad_runner.settings import Settings

CONTINUES_AN_HOUR = 6
# the server does not yet deliver a note that is journaled right after its start
LISTENING_AFTER_S = 10.0
_first_pass: list[float] = []


def _record(rec: Any) -> dict[str, Any]:
    mark = rec.x.get("runner") if isinstance(rec.x, dict) else None
    return {
        "state": rec.state,
        "state_since": rec.state_since,
        "kind": rec.kind,
        "host": rec.host,
        "parent": rec.parent,
        "cwd": rec.cwd,
        "worktree": rec.refs.get("worktree"),
        "runner": mark,
        "name": rec.name,
        "last_output": rec.last_output[:800],
        "limit_reset": rec.limit.reset_at if rec.limit else None,
        "background": rec.background,
        "startup_idle": rec.startup_idle,
    }


def _fleet(now: float) -> dict[str, Any]:
    """Every record of every machine, dismissed and dead ones too."""
    records, stale, polled = {}, [], {}
    for data in fleet.host_data():
        polled[data.conf.name] = data.polled_at
        if fleet.stale(data, now):
            stale.append(data.conf.name)
        for rec in data.records:
            records[ids.ref(rec.host, rec.key)] = _record(rec)
    return {"records": records, "stale_hosts": stale, "polled": polled}


def _found(paths: Paths, run: dict, records: dict[str, dict]) -> tuple[dict, dict]:
    """task id -> the agent that an unrecorded start of the task made. The second one has those of
    another machine whose directory is not the one asked for, as behind a symbolic link."""
    lost = [t for t in run["tasks"] if not t["ref"] and t["tokens"]]
    lost = [t for t in lost if t["status"] in ("starting", "pending", "held")]
    if not lost:
        return {}, {}
    taken = {t.get("ref") for other in runs.all_runs(paths) for t in other["tasks"]}
    own = inventory.own()
    found: dict[str, str] = {}
    misplaced: dict[str, str] = {}
    for t in lost:
        for ref, rec in records.items():
            if ref in taken or not starts.proves(run, t, rec, own_host=own):
                continue
            if starts.same_place(t, rec):
                found[t["id"]] = ref
                taken.add(ref)
                misplaced.pop(t["id"], None)
                break
            if t["spec"]["host"]:
                misplaced[t["id"]] = ref
    return found, misplaced


def _reasons(
    kinds: set[str], seen: dict, *, service: Any | None, hold_at: float, now: float
) -> dict[str, str | None]:
    """kind -> why its starts wait now; records of a stale host do not count."""
    live = [r for r in seen["records"].values() if r["host"] not in seen["stale_hosts"]]
    return {
        kind: holds.hold_reason(kind, service=service, records=live, hold_at=hold_at, now=now)
        for kind in kinds
    }


def holds_now(
    kinds: set[str], *, service: Any | None, hold_at: float, now: float
) -> dict[str, str | None]:
    return _reasons(kinds, _fleet(now), service=service, hold_at=hold_at, now=now)


def view(paths: Paths, run: dict, *, service: Any | None, now: float, s: Settings) -> dict:
    seen = _fleet(now)
    records = seen["records"]
    waiting = {t["spec"]["kind"] for t in run["tasks"] if t["status"] in ("pending", "held")}
    reasons = _reasons(waiting, seen, service=service, hold_at=run["hold_at"], now=now)
    due = {
        t["ref"]: holds.continue_due(
            records[t["ref"]], service=service, now=now, continue_after_s=s.continue_after_s
        )
        for t in run["tasks"]
        if t["ref"] in records and t["status"] in plan.FOLLOWED
    }
    found, misplaced = _found(paths, run, records)
    return {**seen, "holds": reasons, "due": due, "found": found, "misplaced": misplaced}


def _change(paths: Paths, run_id: str, task_id: str, fn: Callable[[dict, dict], bool]) -> dict:
    """Update one task of the stored run: fn(run, task) returns whether to save."""

    def update(run: dict) -> dict | None:
        task = next(t for t in run["tasks"] if t["id"] == task_id)
        return run if fn(run, task) else None

    return runs.store(paths, run_id).update(update)


def _continue(
    paths: Paths, run_id: str, action: dict, seen: dict, *, now: float, s: Settings
) -> None:
    send, off = False, not settings.in_force(paths, s).enabled

    def note(run: dict, t: dict) -> bool:
        nonlocal send
        if t["status"] != "limited" or t["continued_since"] == action["since"]:
            return False
        if off:
            changed = t["reason"] != plan.OFF_REASON
            t["reason"] = plan.OFF_REASON
            return changed
        recent = [at for at in t["continues"] if now - at < 3600]
        if len(recent) >= CONTINUES_AN_HOUR:
            t["reason"] = f"continue: {CONTINUES_AN_HOUR} tries in an hour, waiting"
        else:
            send = True
            recent.append(now)
            t["continued_since"] = action["since"]  # first: a crash must not send it twice
        t["continues"] = recent
        return True

    run = _change(paths, run_id, action["task"], note)
    if not send:
        return
    known = seen["records"][action["ref"]]["limit_reset"] is not None
    refused = starts.send_continue(run, action["ref"], action["since"], known)
    if refused:

        def undo(_run: dict, t: dict) -> bool:
            t.update(continued_since=None, reason=refused)
            return True

        _change(paths, run_id, action["task"], undo)


def _start(
    paths: Paths, run_id: str, task_id: str, seen: dict, *, clock: Clock, s: Settings
) -> bool:
    """Start one task. False: start nothing more in this tick."""
    now = clock.now()
    run = runs.load(paths, run_id)
    task = next(t for t in run["tasks"] if t["id"] == task_id)
    if run["stopped"] or task["status"] not in ("pending", "held"):
        return not run["stopped"]
    first = task["first_fail_at"]
    if first and now - first >= s.offline_give_up_s:
        _settle(paths, run_id, task_id, {"status": "error", "error": task["reason"]}, now)
        return True
    host = task["spec"]["host"]
    # not asked, so not counted as a start
    if host and (fleet.down(host) is not None or _unsettled(task, host, seen)):
        _settle(paths, run_id, task_id, starts.down(task, host, now, s), now)
        return True
    reserved, capped = False, False
    with caps.lock(paths):
        s = settings.in_force(paths, s)
        reason = caps.refusal(paths, s, seen, now) if s.enabled else plan.OFF_REASON

        def reserve(run: dict, t: dict) -> bool:
            nonlocal reserved, capped
            if run["stopped"] or t["status"] not in ("pending", "held"):
                return False
            if reason:
                capped = True
                same = (t["status"], t["reason"]) == ("held", reason)
                t.update(status="held", reason=reason, first_fail_at=None)
                return not same
            reserved = True
            tokens = [*t["tokens"], secrets.token_hex(16)][-starts.MAX_TOKENS :]
            t.update(status="starting", reason="", started_at=now, tokens=tokens)
            t["attempts"] += 1
            return True

        run = _change(paths, run_id, task_id, reserve)
        if reserved:
            caps.count(paths, now)
    if not reserved:
        return not (capped or run["stopped"])
    task = next(t for t in run["tasks"] if t["id"] == task_id)
    result = starts.start(run, task, now, s)
    rate, unmade = result.pop("rate", False), result.pop("unmade", False)
    if unmade:
        caps.refund(paths, now)
    if rate:
        result["attempts"] = task["attempts"] - 1
    _settle(paths, run_id, task_id, result, now)
    return not rate


def _unsettled(task: dict, host: str, seen: dict) -> bool:
    """Whether an earlier try may have made an agent there that this machine has not yet heard of:
    a start that timed out is not made again before its machine has been asked."""
    if not task["tokens"]:
        return False
    return host in seen["stale_hosts"] or seen["polled"].get(host, 0) < (task["started_at"] or 0)


def _settle(paths: Paths, run_id: str, task_id: str, result: dict, now: float) -> None:
    def write(run: dict, t: dict) -> bool:
        t.update(result)
        if t["status"] == "pending" and run["stopped"]:
            t.update(status="stopped", reason="")
        if t["status"] in plan.FINAL:
            t["finished_at"] = now
        return True

    _change(paths, run_id, task_id, write)


def _finish(run: dict, now: float) -> dict | None:
    ended = plan.finished(run)
    if ended == (run.get("finished_at") is not None):
        return None
    run["finished_at"] = now if ended else None
    return run


def tick(
    paths: Paths,
    run_id: str,
    *,
    service: Any | None,
    clock: Clock,
    s: Settings,
    out: TextIO | None = None,
    announce: bool = True,
) -> dict:
    """One look at the run. The caller holds its driver lock."""
    run = runs.load(paths, run_id)
    before = [t["status"] for t in run["tasks"]]
    now = clock.now()
    seen = view(paths, run, service=service, now=now, s=s)
    actions = plan.plan(run, seen, now)

    def decided(stored: dict) -> dict | None:
        if all(a["op"] in ("start", "continue") for a in actions):  # these save for themselves
            return None
        plan.apply(stored, actions, now)
        return stored

    runs.store(paths, run_id).update(decided)
    for action in actions:
        if action["op"] == "continue":
            _continue(paths, run_id, action, seen, now=now, s=s)
    for action in actions:
        go = action["op"] != "start" or _start(
            paths, run_id, action["task"], seen, clock=clock, s=s
        )
        if not go:
            break
    run = runs.store(paths, run_id).update(lambda stored: _finish(stored, clock.now()))
    if out is not None:
        width = max(len(t["id"]) for t in run["tasks"])
        for old, t in zip(before, run["tasks"], strict=True):
            if t["status"] != old:
                print(text.change_line(clock.now(), t, width=width), file=out, flush=True)
    if announce:
        notify(paths, run, clock=clock)
    return run


def notify(paths: Paths, run: dict, *, clock: Clock) -> None:
    """Once per finished run: the journal line and the request for a note. Journaled first and
    marked after, so that a crash repeats a note and never loses one. No prompt text in it."""
    if not plan.finished(run) or run.get("notified"):
        return
    journal = Journal(paths.journal_dir, clock=clock)
    origin, ts = starts.SURFACE, iso(clock.now())
    counts = plan.summary(run)
    data = {"run": run["run_id"], "counts": counts}
    journal.append(Event(name="runner.finished", data=data, origin=origin, ts=ts))
    note = {
        "kind": "runner.finished",
        "title": "A task run finished",
        "text": text.summary(run),
    }
    journal.append(Event(name="notify.request", data=note, origin=origin, ts=ts))
    runs.store(paths, run["run_id"]).update(lambda stored: {**stored, "notified": True})


def drive(
    paths: Paths,
    run_id: str,
    *,
    service: Any | None,
    clock: Clock,
    s: Settings,
    out: TextIO | None,
    stop: threading.Event | None = None,
) -> dict:
    """Tick until the run is finished (or `stop` is set), holding the driver lock."""
    with runs.driving(paths, run_id) as held:
        if not held:
            raise Refused("busy", f"run {run_id} is already driven by another process")
        while True:
            run = tick(paths, run_id, service=service, clock=clock, s=s, out=out)
            if plan.finished(run):
                if out is not None:
                    print(text.summary(run), file=out, flush=True)
                return run
            if stop is None:
                clock.sleep(s.tick_s)
            elif stop.wait(s.tick_s):
                return run


def detach(paths: Paths, run_id: str) -> Path:
    """Drive the run in a process of its own that outlives this one; returns its log."""
    if not (os.environ.get("HOME") or os.environ.get("ORBERAD_HOME")):
        raise Refused("unsupported", "without HOME the runner cannot run in the background")
    log = runs.log_path(paths, run_id)
    argv = selfcmd.orberad_argv("runner", "resume", run_id)
    argv.insert(1, "-s")
    fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        subprocess.Popen(  # noqa: S603 - this same program, and a checked run id
            argv,
            stdin=subprocess.DEVNULL,
            stdout=fd,
            stderr=fd,
            start_new_session=True,
        )
    finally:
        os.close(fd)
    return log


def adopt_once(booted: Any, s: Settings, stop: threading.Event) -> None:
    """One tick for every unfinished run that nobody drives."""
    if not (s.enabled and s.adopt):
        return
    if not _first_pass:
        _first_pass.append(time.monotonic())
    listening = time.monotonic() - _first_pass[0] >= LISTENING_AFTER_S
    paths, clock = booted.paths, booted.clock
    service = booted.services.get("limits.windows", ">=1,<2")
    for run in runs.all_runs(paths):
        if stop.is_set():
            return
        if plan.finished(run) and run.get("notified"):
            continue
        with runs.driving(paths, run["run_id"], "adopt") as free:
            if not free:
                continue
            try:
                seen = runs.load(paths, run["run_id"])  # again: a driver may just have ended it
                if not plan.finished(seen):
                    seen = tick(
                        paths, run["run_id"], service=service, clock=clock, s=s, announce=False
                    )
                if listening:
                    notify(paths, seen, clock=clock)
            except Exception:  # one broken run must not stop the others
                logging.getLogger("orberad.runner").exception("run %s", run["run_id"])
    runs.prune(paths, clock.now(), s.keep_days)


def adopt(stop: threading.Event) -> None:
    """The worker `runner.adopt` of the web server."""
    from orberad_runner import contributor

    if contributor.booted is not None:
        adopt_once(contributor.booted, contributor.settings(contributor.booted), stop)
