"""The runs: one store file each under <state>/plugins/runner/, and the lock of its driver."""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import secrets
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from agentctl_core.kernel.errors import NotFound, Refused
from agentctl_core.kernel.paths import Paths
from agentctl_core.kernel.store import JsonStore, ensure_dir

from actl_runner import plan
from actl_runner.taskfile import Loaded

RUN_ID = re.compile(r"\d{8}-\d{4}-[0-9a-f]{4}")
MAX_UNFINISHED = 10
PROBE_S = 0.5  # how long a lock must stay taken before it counts as a driver
ADOPT_WAIT_S = 60.0  # how long a command waits for the server's single tick to end


def folder(paths: Paths) -> Path:
    return paths.plugin_state_dir / "runner"


def new_id(now: float) -> str:
    return f"{time.strftime('%Y%m%d-%H%M', time.localtime(now))}-{secrets.token_hex(2)}"


def _check(data: dict) -> None:
    actor = data["actor"]["agent"]
    if actor is not None and not isinstance(actor, str):
        raise ValueError("actor")
    for task in data["tasks"]:
        if not isinstance(task["id"], str) or not isinstance(task["spec"], dict):
            raise ValueError("task")
        task["status"]  # KeyError when there is none


def _known(run_id: str) -> str:
    if not RUN_ID.fullmatch(run_id):
        raise NotFound(f"unknown run: {run_id[:40]}")
    return run_id


def store(paths: Paths, run_id: str) -> JsonStore:
    return JsonStore(folder(paths) / f"run-{_known(run_id)}.json", check=_check)


def log_path(paths: Paths, run_id: str) -> Path:
    return folder(paths) / f"run-{_known(run_id)}.log"


def _lock_path(paths: Paths, run_id: str) -> Path:
    return folder(paths) / f"run-{_known(run_id)}.driver"


def load(paths: Paths, run_id: str) -> dict:
    data = store(paths, run_id).read()
    if "tasks" not in data:
        raise NotFound(f"unknown run: {run_id}")
    return data


def all_runs(paths: Paths) -> list[dict]:
    """Newest first."""
    found = []
    for path in folder(paths).glob("run-*.json"):
        with contextlib.suppress(NotFound):
            found.append(load(paths, path.stem.removeprefix("run-")))
    return sorted(found, key=lambda r: (r.get("created_at", 0), r["run_id"]), reverse=True)


def create(
    paths: Paths,
    loaded: Loaded,
    *,
    file: str,
    actor_agent: str | None,
    now: float,
    tools: str = "all",
) -> dict:
    """A new run in the store. The caller holds `caps.lock`, so that the count of unfinished runs
    holds. `tools` is what the creator's agents may have, kept for when its record is gone."""
    if sum(not plan.finished(r) for r in all_runs(paths)) >= MAX_UNFINISHED:
        raise Refused("busy", f"{MAX_UNFINISHED} runs are unfinished: stop one or let it end")
    run_id = new_id(now)
    while (folder(paths) / f"run-{run_id}.json").exists():
        run_id = new_id(now)
    run = {
        "run_id": run_id, "file": file, "created_at": now, "max_parallel": loaded.max_parallel,
        "hold_at": loaded.hold_at, "actor": {"agent": actor_agent, "tools": tools},
        "stopped": False, "finished_at": None, "notified": False, "tasks": loaded.tasks,
    }  # fmt: skip
    if plan.finished(run):
        run["finished_at"] = now
    return store(paths, run_id).write(run)


def stop(paths: Paths, run_id: str, now: float) -> tuple[dict, int]:
    """Stop starting new tasks; running agents are left alone: they are still followed, and still
    told to continue after a limit. Returns the run and how many tasks will not start."""
    load(paths, run_id)
    dropped = 0

    def change(run: dict) -> dict:
        nonlocal dropped
        run["stopped"] = True
        for t in run["tasks"]:
            if t["status"] in ("pending", "held"):
                t.update(status="stopped", reason="", finished_at=now)
                dropped += 1
        if plan.finished(run) and run.get("finished_at") is None:
            run["finished_at"] = now
        return run

    return store(paths, run_id).update(change), dropped


@contextmanager
def driving(paths: Paths, run_id: str, kind: str = "drive") -> Iterator[bool]:
    """The exclusive lock of the run's driver; yields False when somebody else holds it. The
    server's single tick ("adopt") is waited for, a driver is not."""
    path = _lock_path(paths, run_id)
    ensure_dir(path.parent)
    while True:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            held = _acquire(fd, kind)
            if not held or _is_still(fd, path):
                break
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)  # `prune` removed the file meanwhile: a lock on it keeps nobody out
    try:
        if held:
            os.ftruncate(fd, 0)
            os.pwrite(fd, kind.encode(), 0)
        yield held
    finally:
        os.close(fd)


def _is_still(fd: int, path: Path) -> bool:
    try:
        return os.path.samestat(os.fstat(fd), os.stat(path))
    except FileNotFoundError:
        return False


def _acquire(fd: int, kind: str) -> bool:
    started = time.monotonic()
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            pass
        waited = time.monotonic() - started
        short_tick = kind != "adopt" and _short_tick(fd)
        if waited > (ADOPT_WAIT_S if short_tick else PROBE_S if kind != "adopt" else 0):
            return False
        time.sleep(0.05)


def _short_tick(fd: int) -> bool:
    return os.pread(fd, 16, 0) == b"adopt"


def driven(paths: Paths, run_id: str, *, ticks: bool = True) -> bool:
    """Whether someone holds the driver lock; without `ticks` the server's single tick, which a
    driver waits for, does not count."""
    try:
        fd = os.open(_lock_path(paths, run_id), os.O_RDONLY | os.O_CLOEXEC)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return ticks or not _short_tick(fd)
    finally:
        os.close(fd)
    return False


def state(paths: Paths, run: dict) -> str:
    if plan.finished(run):
        return "finished"
    if run.get("stopped"):
        return "stopped"
    return "running" if driven(paths, run["run_id"]) else "waiting"


def prune(paths: Paths, now: float, keep_days: float) -> int:
    """Remove finished runs older than `keep_days`, with their lock and log."""
    removed = 0

    def old(run: dict) -> bool:
        ended = run.get("finished_at")
        return plan.finished(run) and ended is not None and now - ended >= keep_days * 86400

    for run in filter(old, all_runs(paths)):
        with driving(paths, run["run_id"], "adopt") as free, contextlib.suppress(NotFound):
            if free and old(load(paths, run["run_id"])):  # it may have been resumed meanwhile
                store(paths, run["run_id"]).remove()
                log_path(paths, run["run_id"]).unlink(missing_ok=True)
                _lock_path(paths, run["run_id"]).unlink(missing_ok=True)
                removed += 1
    return removed
