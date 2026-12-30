from __future__ import annotations

import re

import pytest
from agentctl_core.kernel.errors import NotFound, Refused

from actl_runner import runs

NOW = 2_000_000_100.0


def test_the_id_and_where_a_run_is_kept(paths, clock, make_run):
    run = make_run()
    assert re.fullmatch(r"\d{8}-\d{4}-[0-9a-f]{4}", run["run_id"])
    file = paths.plugin_state_dir / "runner" / f"run-{run['run_id']}.json"
    assert file.is_file() and file.stat().st_mode & 0o777 == 0o600
    assert run["actor"] == {"agent": None, "tools": "all"} and not run["stopped"]
    assert runs.load(paths, run["run_id"])["tasks"] == run["tasks"]


@pytest.mark.parametrize("bad", ["x", "../etc", "20330101-0000-zzzz", "20330101-0000-0a0a"])
def test_an_unknown_run(paths, bad):
    with pytest.raises(NotFound):
        runs.load(paths, bad)
    with pytest.raises(NotFound):
        runs.stop(paths, bad, 1.0)


def test_a_damaged_run_is_not_listed(paths, make_run):
    run = make_run()
    runs.store(paths, run["run_id"]).path.write_text('{"tasks": [3]}')
    assert runs.all_runs(paths) == []


def test_stop_leaves_agents_alone(paths, clock, world, make_run, ticker):
    run = make_run({"id": "a"}, {"id": "b"}, top="max_parallel = 1")
    ticker(run["run_id"])
    stopped, dropped = runs.stop(paths, run["run_id"], NOW)
    assert dropped == 1 and [t["status"] for t in stopped["tasks"]] == ["running", "stopped"]
    assert runs.state(paths, stopped) == "stopped" and world.sent == []


def test_the_state_of_a_run(paths, make_run):
    run = make_run()
    assert runs.state(paths, run) == "waiting"
    with runs.driving(paths, run["run_id"]):
        assert runs.state(paths, run) == "running"
    stopped, _ = runs.stop(paths, run["run_id"], NOW)
    assert runs.state(paths, stopped) == "finished" and stopped["finished_at"]


def test_at_most_ten_unfinished_runs(paths, make_run):
    made = [make_run() for _ in range(10)]
    with pytest.raises(Refused) as refused:
        make_run()
    assert refused.value.code == "busy"
    runs.stop(paths, made[0]["run_id"], NOW)
    make_run()


def test_old_finished_runs_are_removed(paths, clock, make_run):
    old, live = make_run(), make_run()
    runs.stop(paths, old["run_id"], NOW)
    runs.log_path(paths, old["run_id"]).write_text("x")
    ended = runs.load(paths, old["run_id"])["finished_at"]
    assert runs.prune(paths, ended + 2 * 86400, 3) == 0
    assert runs.prune(paths, ended + 4 * 86400, 3) == 1
    assert [r["run_id"] for r in runs.all_runs(paths)] == [live["run_id"]]
    assert not list(runs.folder(paths).glob(f"*{old['run_id']}*"))


def test_a_lock_on_a_removed_file_keeps_nobody_out(paths, make_run, monkeypatch):
    run = make_run()
    lock = runs._lock_path(paths, run["run_id"])
    real = runs._acquire

    def acquire(fd, kind):  # the file is removed between open and lock, as prune does
        monkeypatch.setattr(runs, "_acquire", real)
        lock.unlink()
        return real(fd, kind)

    monkeypatch.setattr(runs, "_acquire", acquire)
    with runs.driving(paths, run["run_id"]) as first:
        assert first and runs.driven(paths, run["run_id"])
        with runs.driving(paths, run["run_id"], "adopt") as second:
            assert not second


def test_a_run_resumed_meanwhile_is_not_removed(paths, make_run, monkeypatch):
    run = make_run()
    runs.stop(paths, run["run_id"], NOW)
    listed = runs.all_runs(paths)
    monkeypatch.setattr(runs, "all_runs", lambda where: listed)

    def again(stored):
        stored["tasks"][0]["status"] = "running"
        return {**stored, "finished_at": None}

    runs.store(paths, run["run_id"]).update(again)
    assert runs.prune(paths, NOW + 99 * 86400, 1) == 0
    assert runs.load(paths, run["run_id"])["tasks"]


def test_the_single_tick_of_the_server_is_no_driver(paths, make_run):
    run = make_run()
    with runs.driving(paths, run["run_id"], "adopt"):
        assert runs.driven(paths, run["run_id"])
        assert not runs.driven(paths, run["run_id"], ticks=False)
    with runs.driving(paths, run["run_id"]):
        assert runs.driven(paths, run["run_id"], ticks=False)
