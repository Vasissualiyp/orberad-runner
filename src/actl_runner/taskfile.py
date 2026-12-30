"""The task file: TOML, one `[[task]]` per agent. A bad task becomes an `error` task; only a
file that cannot be read at all is refused."""

from __future__ import annotations

import os
import re
import shutil
import stat
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agentctl_core.kernel.errors import Refused

from actl_runner.settings import Settings

MAX_TASKS = 500
MAX_BYTES = 1_048_576
MAX_PROMPT = 100_000
TOP_KEYS = ("max_parallel", "hold_at", "worktree", "task")
TASK_KEYS = (
    "id", "prompt", "cwd", "kind", "host", "model", "name", "worktree", "group", "join_project",
    "refs",
)  # fmt: skip
TASK_ID = re.compile(r"[A-Za-z0-9_.-]{1,64}")
KIND = re.compile(r"[a-z][a-z0-9_-]{0,39}")
REF_KEY = re.compile(r"[a-z][a-z0-9_-]{0,39}")
REF_VALUE = re.compile(r"[A-Za-z0-9_./:-]{1,200}")
MAX_REFS = 16
SHORT = {"host": 64, "model": 100, "name": 64, "group": 64, "join_project": 100}


@dataclass(frozen=True)
class Loaded:
    max_parallel: int
    hold_at: float
    tasks: list[dict]
    warnings: list[str]


def _bad(text: str) -> Refused:
    return Refused("bad_request", text)


def read_text(path: Path) -> str:
    """A regular file of bounded size: a pipe or a device is refused, not read."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as error:
        raise _bad(f"cannot read {path}: {error.strerror}") from None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise _bad(f"not a regular file: {path}")
        data = handle.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise _bad(f"the task file is larger than {MAX_BYTES} bytes")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise _bad(f"not UTF-8 text: {path}") from None


def number(value: Any, low: int, high: int, name: str, whole: bool = True) -> float:
    kinds = int if whole else (int, float)
    if isinstance(value, bool) or not isinstance(value, kinds) or not low <= value <= high:
        raise _bad(f"{name} must be {'a whole number' if whole else 'a number'} {low} to {high}")
    return value


def _worktree(value: Any) -> str | None:
    """None = no worktree, "" = one named after the agent, else its name."""
    if value is False:
        return None
    if value is True:
        return ""
    if isinstance(value, str) and 0 < len(value) <= 40 and value.isprintable():
        return value
    raise ValueError("worktree must be true, false or a name of at most 40 characters")


def _text(entry: dict, key: str, limit: int) -> str:
    value = entry.get(key, "")
    if not isinstance(value, str) or len(value) > limit or not value.isprintable():
        raise ValueError(f"{key} must be a text of at most {limit} characters")
    return value


def _refs(entry: dict, ignored: list[str]) -> dict[str, str]:
    refs = entry.get("refs", {})
    if not isinstance(refs, dict) or len(refs) > MAX_REFS:
        raise ValueError(f"refs must be a table of at most {MAX_REFS} texts")
    found = {}
    for key, value in refs.items():
        if key.startswith("runner"):  # the runner's own: a task cannot set them
            ignored.append(f"refs.{key}")
        elif not (REF_KEY.fullmatch(key) and isinstance(value, str) and REF_VALUE.fullmatch(value)):
            raise ValueError(f"refs.{key[:40]}: a name and a value of letters, digits and _./:-")
        else:
            found[key] = value
    return found


def _spec(entry: dict, defaults: dict, ignored: list[str]) -> dict[str, Any]:
    """The checked fields of one entry; ValueError with what is wrong."""
    prompt = entry.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > MAX_PROMPT:
        raise ValueError(f"a task needs a prompt of 1 to {MAX_PROMPT} characters")
    if "\0" in prompt:
        raise ValueError("the prompt holds a NUL character")
    cwd = entry.get("cwd")
    if not isinstance(cwd, str) or not cwd.isprintable() or len(cwd) > 1000:
        raise ValueError("a task needs a cwd")
    if not (cwd.startswith("/") or cwd == "~" or cwd.startswith("~/")):
        raise ValueError("cwd must be absolute or start with ~/")
    spec: dict[str, Any] = {key: _text(entry, key, limit) for key, limit in SHORT.items()}
    kind = entry.get("kind", defaults["kind"])
    if not isinstance(kind, str) or not KIND.fullmatch(kind):
        raise ValueError("kind must be the name of a harness")
    spec |= {"kind": kind, "cwd": cwd, "prompt": prompt}
    spec["worktree"] = _worktree(entry.get("worktree", defaults["worktree"]))
    spec["refs"] = _refs(entry, ignored)
    if spec["host"] == defaults["own_host"]:
        spec["host"] = ""
    return spec


def make_task(index: int, entry: Any, defaults: dict, warnings: list[str]) -> dict:
    """A task of the run object from one entry of the file."""
    tid, problem = f"task-{index}", ""
    spec: dict[str, Any] = {"kind": defaults["kind"], "cwd": "", "host": "", "worktree": None}
    if isinstance(entry, dict) and "id" in entry:
        given = entry["id"]
        if isinstance(given, str) and TASK_ID.fullmatch(given):
            tid = given
        else:
            problem = "id must be 1 to 64 of letters, digits, _ . -"
    try:
        if not isinstance(entry, dict):
            raise ValueError("a task must be a table")
        ignored = [key[:40] for key in entry if key not in TASK_KEYS]
        spec = _spec(entry, defaults, ignored)
        if ignored:
            warnings.append(f"{tid}: ignored unknown keys: {', '.join(ignored)}")
    except ValueError as error:
        problem = problem or str(error)
    task = {
        "id": tid, "spec": spec, "status": "pending", "ref": None, "agent_name": "",
        "started_at": None, "finished_at": None, "attempts": 0, "reason": "", "error": "",
        "last_output": "", "limit_reset": None, "continued_since": None, "continues": [],
        "tokens": [], "first_fail_at": None, "retry_at": 0.0, "missing": 0,
    }  # fmt: skip
    if problem:
        task.update(status="error", error=problem)
    return task


def shared(tasks: list[dict]) -> dict[str, str]:
    """task id -> note, for tasks that work in one directory without a worktree."""
    places: dict[tuple[str, str], list[str]] = {}
    for t in tasks:
        spec = t["spec"]
        if t["status"] != "error" and spec["worktree"] is None:
            places.setdefault((spec["host"], spec["cwd"]), []).append(t["id"])
    found = {}
    for (_host, cwd), ids in places.items():
        for tid in ids if len(ids) > 1 else ():
            others = ", ".join(other for other in ids if other != tid)
            found[tid] = f"shares {cwd} with {others} without a worktree"
    return found


def warnings(tasks: list[dict]) -> list[str]:
    return [f"{tid}: {note}" for tid, note in shared(tasks).items()]


def load(
    path: Path,
    s: Settings,
    *,
    default_kind: str,
    own_host: str,
    which: Callable[[str], str | None] = shutil.which,
) -> Loaded:
    try:
        data = tomllib.loads(read_text(path))
    except (tomllib.TOMLDecodeError, RecursionError) as error:
        raise _bad(f"not a task file: {error}") from None
    found: list[str] = []
    unknown = [key[:40] for key in data if key not in TOP_KEYS]
    if unknown:
        found.append(f"ignored unknown keys: {', '.join(unknown)}")
    cap = number(data.get("max_parallel", s.max_parallel), 1, 20, "max_parallel")
    hold_at = number(data.get("hold_at", s.hold_at), 1, 100, "hold_at", whole=False)
    if cap > s.max_running:
        found.append(f"max_parallel {int(cap)} cut to max_running {s.max_running}")
        cap = s.max_running
    worktree = data.get("worktree", False)
    if not isinstance(worktree, bool):
        raise _bad("worktree at the top of the file must be true or false")
    entries = data.get("task", [])
    if not isinstance(entries, list) or not entries:
        raise _bad("the file has no [[task]]")
    if len(entries) > MAX_TASKS:
        raise _bad(f"at most {MAX_TASKS} tasks in a file")
    defaults = {"kind": default_kind, "own_host": own_host, "worktree": worktree}
    tasks = [make_task(i + 1, entry, defaults, found) for i, entry in enumerate(entries)]
    seen: set[str] = set()
    for t in tasks:
        if t["id"] in seen:
            t.update(status="error", error="duplicate id")
        seen.add(t["id"])
        local = not t["spec"]["host"]
        worktree = local and t["spec"]["worktree"] is not None
        if t["status"] == "pending" and worktree and which("git") is None:
            t.update(status="error", error="git is not installed; a worktree needs it")
    return Loaded(int(cap), float(hold_at), tasks, found + warnings(tasks))
