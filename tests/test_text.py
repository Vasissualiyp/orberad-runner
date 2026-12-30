"""The lines the command prints, for runs made by hand."""

from __future__ import annotations

import pytest

from orberad_runner import text

AT = 2_000_000_000.0  # 2033-05-18 03:33:20 UTC


@pytest.fixture(autouse=True)
def _utc(monkeypatch):
    import time

    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def task(name, status, **more):
    spec = {"kind": "claude", "host": "", "cwd": "~/demo", "worktree": None}
    return {"id": name, "status": status, "spec": spec, "ref": None, "agent_name": "", **more}


REF = "box1/claude-000000000001"


def run_of(*tasks):
    return {
        "run_id": "20330518-0333-00ff", "file": "/srv/demo/jobs.toml", "max_parallel": 3,
        "hold_at": 75.0, "tasks": list(tasks),
    }  # fmt: skip


def test_change_lines():
    started = task("sweep", "running", ref=REF, agent_name="quiet-ibex")
    held = task("port", "held", reason="claude wk 99% ↻Thu 21:40")
    blocked = task("lint", "blocked", ref=REF)
    limited = task("long", "limited", ref=REF, limit_reset=AT + 3600)
    done = task("short", "done", ref=REF, last_output="Fine.\nDetails")
    broken = task("bad", "error", error="not a git repository")
    found = [text.change_line(AT, t, width=5) for t in (started, held, blocked, limited, done)]
    assert found == [
        f"03:33:20 sweep  running  {REF} (quiet-ibex)",
        "03:33:20 port   held     claude wk 99% ↻Thu 21:40",
        "03:33:20 lint   blocked  waiting for you",
        "03:33:20 long   limited  limit, continue after ↻04:33",
        "03:33:20 short  done",
    ]
    assert text.change_line(AT, broken) == "03:33:20 bad  error    not a git repository"


def test_headers():
    run = run_of(task("a", "pending"))
    assert text.header(run, dry=True, limits=True) == (
        "run (dry run) · 1 task · max 3 · hold at 75%"
    )
    assert text.header(run, dry=True, limits=False).endswith(
        "hold at 75% (needs the limits plugin; only limited agents hold starts)"
    )
    assert text.header(run, dry=False, limits=True, state="waiting") == (
        "run 20330518-0333-00ff · waiting · max 3 · hold at 75% · file /srv/demo/jobs.toml"
    )


def test_the_dry_run_table():
    tasks = [task("a", "pending"), task("b", "pending"), task("c", "error", error="no cwd")]
    tasks[1]["spec"] = {**tasks[1]["spec"], "host": "box2", "worktree": ""}
    assert text.dry_table(tasks, "box1") == [
        "ID  KIND    HOST  WHERE              NOTE",
        "a   claude  box1  ~/demo",
        "b   claude  box2  ~/demo (worktree)",
        "c   claude  box1  ~/demo             no cwd",
    ]


def test_the_table_of_one_run():
    done = task("a", "done", ref=REF, agent_name="quiet-ibex", last_output="x" * 90)
    lines = text.task_table(run_of(done, task("b", "pending")))
    assert lines[0].split() == ["ID", "STATUS", "AGENT", "NOTE"]
    assert lines[1].endswith("x" * 59 + "…")
    assert lines[2].split() == ["b", "pending", "-"]


def test_text_of_an_agent_cannot_steer_the_terminal():
    done = task("a", "done", ref=REF, last_output="\x1b]0;title\x07\u202eoops")
    assert "\x1b" not in "".join(text.task_table(run_of(done)))
    assert "\u202e" not in "".join(text.task_table(run_of(done)))


def test_the_runs_table_and_the_summary():
    rows = [
        {"run_id": "20330518-0333-00ff", "state": "running", "counts": {"done": 2, "running": 1}},
        {"run_id": "20330517-0100-0a0a", "state": "finished", "counts": {"error": 1}},
    ]
    assert text.runs_table(rows) == [
        "RUN                 STATE     TASKS",
        "20330518-0333-00ff  running   1 running · 2 done",
        "20330517-0100-0a0a  finished  1 error",
    ]
    run = run_of(task("a", "blocked"), task("b", "done"), task("c", "done"))
    assert text.summary(run) == "run 20330518-0333-00ff finished: 1 blocked, 2 done"
