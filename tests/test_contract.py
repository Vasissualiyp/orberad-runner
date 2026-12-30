"""The plugin on a real core: a real tmux, core's stand-in harness, and `orberad` as processes."""

from __future__ import annotations

import json
import re

import pytest
from orberad.testing import plugins

from orberad_runner import runs
from realserver import (
    TREE,
    journal,
    make_home,
    orberad,
    orberad_json,
    repository,
    statuses,
    task_file,
    until,
)

pytestmark = pytest.mark.timeout(600)


@pytest.fixture
def env(tmp_path, real_tmux_bin, isolated):
    return make_home(isolated)


def test_the_plugin_passes_cores_check():
    assert plugins.contract(TREE) == []


def test_a_task_file_from_dry_run_to_the_journal(env, tmp_path):
    boot = orberad_json(env, "doctor")["boot"]
    assert [e["status"] for e in boot if e["owner"] == "runner"] == ["ok"]
    repo = repository(tmp_path)
    file = task_file(tmp_path, repo, "count the lines", "list the files", "read the notes")
    file.write_text(file.read_text() + "worktree = true\n")

    preview = orberad_json(env, "runner", "run", str(file), "--dry-run")
    assert preview["run"]["run_id"] is None
    assert [t["status"] for t in preview["run"]["tasks"]] == ["pending"] * 3
    text = orberad(env, "runner", "run", str(file), "--dry-run")
    assert "needs the limits plugin" in text

    run = orberad_json(env, "runner", "run", str(file))
    assert [t["status"] for t in run["tasks"]] == ["done"] * 3, run
    agents = {a["ref"]: a for a in orberad_json(env, "ls", "--all")["cards"]}
    assert len(agents) == 3
    for task in run["tasks"]:
        card = agents[task["ref"]]
        assert card["origin"] == "runner" and card["refs"]["runner_task"] == task["id"]
    assert re.search(r"-wt-[^/]+$", agents[run["tasks"][2]["ref"]]["cwd"])

    listed = orberad_json(env, "runner", "status")["runs"]
    assert [(r["run_id"], r["state"]) for r in listed] == [(run["run_id"], "finished")]
    assert len(journal(env, "runner.finished")) == 1
    (note,) = journal(env, "notify.request")
    assert note["data"]["kind"] == "runner.finished" and "count" not in json.dumps(note["data"])


def test_no_more_than_max_parallel_at_once(env, tmp_path):
    repo = repository(tmp_path)
    file = task_file(tmp_path, repo, "/slow 2", "/slow 2", "/slow 2")
    out = orberad(env, "runner", "run", str(file))
    at_once, most = set(), 0
    for line in out.splitlines()[1:-1]:
        _, name, status = line.split()[:3]
        at_once.add(name) if status == "running" else at_once.discard(name)
        most = max(most, len(at_once))
    assert most == 2 and out.splitlines()[-1].endswith("finished: 3 done")


def test_detached_and_busy(env, tmp_path, monkeypatch):
    repo = repository(tmp_path)
    file = task_file(tmp_path, repo, "count", "list")
    started = orberad_json(env, "runner", "run", str(file), "--detach")
    run_id = started["run_id"]
    until(
        lambda: orberad_json(env, "runner", "status", run_id)["state"] == "finished",
        what="the background run",
    )
    assert statuses(env, run_id) == ["done", "done"]
    with open(started["log"]) as log:
        assert "finished: 2 done" in log.read()

    from orberad.kernel.paths import Paths

    with runs.driving(Paths.from_env(), run_id):
        error = json.loads(orberad(env, "runner", "resume", run_id, "--json", code=3))
    assert error["code"] == "busy"


def test_without_the_plugin_there_is_no_command(tmp_path, isolated):
    env = make_home(isolated)
    (isolated / "config" / "config.d" / "10-plugins.toml").unlink()
    (isolated / "config" / "config.d" / "20-runner.toml").unlink()
    assert "runner" in orberad(env, "runner", "status", code=2)
    orberad(env, "--version")
