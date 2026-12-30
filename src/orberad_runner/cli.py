"""`orberad runner`: run, resume, status, stop."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any, TextIO

from orberad.agents import rails
from orberad.cli.output import clean, emit_json
from orberad.hosts import inventory
from orberad.kernel.errors import Refused
from orberad.model.types import StartSpec

from orberad_runner import caps, contributor, driver, plan, runs, taskfile, text
from orberad_runner.settings import Settings

OFF = "the runner is off: set enabled = true under [plugins.runner] in config.toml"


def _public(run: dict[str, Any]) -> dict[str, Any]:
    """The run as it is shown: without the tokens that prove a start."""
    return {**run, "tasks": [{k: v for k, v in t.items() if k != "tokens"} for t in run["tasks"]]}


def _bounded(low: int, high: int) -> Any:
    def parse(value: str) -> int:
        number = int(value)
        if not low <= number <= high:
            raise argparse.ArgumentTypeError(f"{low} to {high}")
        return number

    parse.__name__ = f"number from {low} to {high}"
    return parse


class Command:
    @staticmethod
    def configure(parser: argparse.ArgumentParser) -> None:
        sub = parser.add_subparsers(dest="action", required=True, metavar="ACTION")
        run = sub.add_parser("run", help="run a task file")
        run.add_argument("file", type=Path)
        run.add_argument("--max", type=_bounded(1, 20), help="tasks at once")
        run.add_argument("--hold-at", type=_bounded(1, 100), help="percent of the 5-hour window")
        run.add_argument("--dry-run", action="store_true", help="show the tasks, start nothing")
        resume = sub.add_parser("resume", help="go on with a run")
        status = sub.add_parser("status", help="list the runs, or show one")
        stop = sub.add_parser(
            "stop", help="start no more tasks of a run; its agents go on, also after a limit"
        )
        for found in (run, resume):
            found.add_argument("--detach", action="store_true", help="run in the background")
        resume.add_argument("run_id")
        status.add_argument("run_id", nargs="?")
        stop.add_argument("run_id")

    @staticmethod
    def run(args: argparse.Namespace, out: TextIO) -> int:
        s = contributor.settings(args.booted)
        action = {"run": _run, "resume": _resume, "status": _status, "stop": _stop}
        return action[args.action](args, out, s)


def _service(args: argparse.Namespace) -> Any:
    return args.booted.services.get("limits.windows", ">=1,<2")


def _load(args: argparse.Namespace, s: Settings) -> taskfile.Loaded:
    path = Path(os.path.abspath(args.file))
    kind = args.booted.config.get("agents.default_kind", "claude")
    loaded = taskfile.load(path, s, default_kind=kind, own_host=inventory.own())
    cap, hold_at = loaded.max_parallel, loaded.hold_at
    if args.max is not None:
        cap = min(args.max, s.max_running)
        if cap != args.max:
            loaded.warnings.append(f"--max {args.max} cut to max_running {s.max_running}")
    if args.hold_at is not None:
        hold_at = float(args.hold_at)
    return taskfile.Loaded(cap, hold_at, loaded.tasks, loaded.warnings)


def _run(args: argparse.Namespace, out: TextIO, s: Settings) -> int:
    if not args.dry_run and not s.enabled:
        raise Refused("bad_request", OFF)
    loaded = _load(args, s)
    file = os.path.abspath(args.file)
    paths, clock = args.booted.paths, args.booted.clock
    limits = _service(args) is not None
    if args.dry_run:
        held = driver.holds_now(
            {t["spec"]["kind"] for t in loaded.tasks if t["status"] == "pending"},
            service=_service(args),
            hold_at=loaded.hold_at,
            now=clock.now(),
        )
        tasks = [
            {**t, "would_hold": (t["status"] == "pending" and held[t["spec"]["kind"]]) or ""}
            for t in loaded.tasks
        ]
        run = {
            "run_id": None, "file": file, "max_parallel": loaded.max_parallel,
            "hold_at": loaded.hold_at, "tasks": tasks,
        }  # fmt: skip
        if args.json:
            emit_json(out, {"run": _public(run), "warnings": loaded.warnings})
            return 0
        print(text.header(run, dry=True, limits=limits), file=out)
        for warning in loaded.warnings:
            print(f"warning: {clean(warning)}", file=out)
        print("\n".join(text.dry_table(tasks, inventory.own())), file=out)
        return 0
    runs.prune(paths, clock.now(), s.keep_days)
    actor = rails.cli_actor()
    tools = rails.start_tools(StartSpec(kind="", cwd="", actor=actor)).tools
    with caps.lock(paths):
        run = runs.create(
            paths, loaded, file=file, actor_agent=actor.agent, now=clock.now(), tools=tools
        )
    if not args.json:
        print(text.header(run, dry=False, limits=limits), file=out)
        for warning in loaded.warnings:
            print(f"warning: {clean(warning)}", file=out)
    return _drive(args, out, s, run["run_id"], fresh=True)


def _resume(args: argparse.Namespace, out: TextIO, s: Settings) -> int:
    if not s.enabled:
        raise Refused("bad_request", OFF)
    run = runs.load(args.booted.paths, args.run_id)
    if args.detach and runs.driven(args.booted.paths, args.run_id, ticks=False):
        raise Refused("busy", f"run {args.run_id} is already driven by another process")
    if not args.json and not args.detach:
        limits = _service(args) is not None
        print(text.header(run, dry=False, limits=limits), file=out, flush=True)
    return _drive(args, out, s, args.run_id, fresh=False)


def _drive(args: argparse.Namespace, out: TextIO, s: Settings, run_id: str, *, fresh: bool) -> int:
    paths, clock = args.booted.paths, args.booted.clock
    if args.detach:
        log = driver.detach(paths, run_id)
        if args.json:
            emit_json(out, {"run_id": run_id, "log": str(log)})
        else:
            print(f"run {run_id} started in the background (log: {log})", file=out)
        return 0
    if fresh and not args.json:
        run = runs.load(paths, run_id)
        width = max(len(t["id"]) for t in run["tasks"])
        for t in run["tasks"]:
            if t["status"] == "error":
                print(text.change_line(clock.now(), t, width=width), file=out, flush=True)
    try:
        run = driver.drive(
            paths,
            run_id,
            service=_service(args),
            clock=clock,
            s=s,
            out=None if args.json else out,
        )
    except KeyboardInterrupt:
        if not args.json:
            print(f"interrupted; resume with: orberad runner resume {run_id}", file=out, flush=True)
        return 130
    if args.json:
        emit_json(out, _public(run))
    return 0


def _status(args: argparse.Namespace, out: TextIO, s: Settings) -> int:
    paths = args.booted.paths
    if args.run_id:
        run = runs.load(paths, args.run_id)
        state = runs.state(paths, run)
        if args.json:
            emit_json(out, {"run": _public(run), "state": state})
            return 0
        print(text.header(run, dry=False, limits=True, state=state), file=out)
        print("\n".join(text.task_table(run)), file=out)
        return 0
    rows = [
        {"run_id": r["run_id"], "state": runs.state(paths, r), "counts": plan.summary(r)}
        for r in runs.all_runs(paths)
    ]
    if args.json:
        emit_json(out, {"runs": rows})
    elif rows:
        print("\n".join(text.runs_table(rows)), file=out)
    else:
        print("no runs", file=out)
    return 0


def _stop(args: argparse.Namespace, out: TextIO, s: Settings) -> int:
    run, dropped = runs.stop(args.booted.paths, args.run_id, args.booted.clock.now())
    if args.json:
        emit_json(out, {"run": _public(run)})
        return 0
    alive = sum(t["status"] in plan.FOLLOWED | {"starting"} for t in run["tasks"])
    print(
        f"run {args.run_id} stopped: {dropped} task{'' if dropped == 1 else 's'} will not start; "
        f"{alive} running agent{' is' if alive == 1 else 's are'} left alone",
        file=out,
    )
    if alive:
        print("an agent that hits a usage limit is still told to continue after it", file=out)
    return 0
