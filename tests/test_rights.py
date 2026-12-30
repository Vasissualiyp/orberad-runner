"""Attacks on a real web server with real `orberad` processes: the switch and the caps under a
driver that already runs, whose rights a start carries, forged agents, and hostile text."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest
from orberad import agents
from orberad.harness.fake import mcpclient
from orberad.kernel import selfcmd
from orberad.kernel.errors import Refused
from orberad.kernel.paths import Paths
from orberad.model.records import RecordStore
from orberad.model.types import Actor, StartSpec
from orberad.testing import web

from orberad_runner import runs
from realserver import (
    CONFIG,
    end_driver,
    make_home,
    orberad,
    orberad_json,
    repository,
    statuses,
    task_file,
    until,
)

pytestmark = pytest.mark.timeout(900)
PERSON = Actor("cli", human=True)


@pytest.fixture
def env(tmp_path, real_tmux_bin, isolated):
    return make_home(isolated)


@pytest.fixture
def repo(tmp_path):
    return repository(tmp_path)


def config(env, runner, more=""):
    file = Path(env["ORBERAD_HOME"]) / "config" / "config.d" / "20-runner.toml"
    file.write_text(f"{CONFIG}{more}\n[plugins.runner]\ntick_s = 5\n{runner}\n")


def cards(env):
    return {c["ref"]: c for c in orberad_json(env, "ls", "--all")["cards"]}


def record(ref):
    return agents.get(ref)


def tasks(env, run_id):
    return orberad_json(env, "runner", "status", run_id)["run"]["tasks"]


def detach(env, file):
    return orberad_json(env, "runner", "run", str(file), "--detach")["run_id"]


def test_the_switch_reaches_a_driver_and_a_server_that_run(env, tmp_path, repo):
    config(env, "enabled = true")
    file = task_file(tmp_path, repo, "/slow 6", "count", "count", top="max_parallel = 1")
    with web.ServerProcess(env=env) as server:
        run_id = detach(env, file)
        until(lambda: statuses(env, run_id)[0] == "running", what="the first agent")
        config(env, "enabled = false")
        until(lambda: tasks(env, run_id)[1]["status"] == "held", what="the second to be held")
        assert tasks(env, run_id)[1]["reason"] == "the runner is off in config.toml"
        end_driver(run_id)  # and now the server's worker, which began with the switch on
        time.sleep(12)
        assert len(cards(env)) == 1
        assert "the runner is off" in orberad(env, "runner", "resume", run_id, code=2)
        config(env, "enabled = true")
        until(lambda: statuses(env, run_id) == ["done"] * 3, what="the server to go on")
        assert "Traceback" not in server.stderr, server.stderr
    assert len(cards(env)) == 3


def test_a_reader_gives_no_more_than_it_has(env, tmp_path, repo):
    """The creator may only read. Neither the background driver, nor a person who resumes the
    run, nor the server's worker gives its agents more, not even when its record is gone."""
    stand_in = tmp_path / "stand-in"
    stand_in.write_text("#!/bin/sh\nexec sleep 900\n")
    stand_in.chmod(0o755)
    harness = f'\n[harness.claude]\ncommand = ["{stand_in}"]\n'
    config(env, "enabled = true", harness)
    reader = agents.start(
        StartSpec(kind="claude", cwd=str(repo), actor=PERSON, prompt="look", tools="read")
    )
    creator = f"{reader.host}/{reader.key}"
    file = task_file(tmp_path, repo, "one", "two", "three", "four", top="max_parallel = 1")
    text = file.read_text()
    for number in (1, 2, 3):  # the fourth asks for a harness that cannot promise reading only
        text = text.replace(f'id = "jobs-{number}"', f'id = "jobs-{number}"\nkind = "claude"')
    file.write_text(text)

    def started(number):
        def look():
            task = tasks(env, run_id)[number]
            return task["ref"] if task["status"] == "running" else None

        ref = until(look, what=f"task {number}")
        found = record(ref)
        assert (found.tools, found.origin) == ("read", "runner")
        return found

    run_id = detach({**env, "ORBERAD_AGENT": reader.key}, file)
    first = started(0)
    assert first.spawned_by == creator
    end_driver(run_id)
    orberad(env, "kill", f"{first.host}/{first.key}", "--yes")

    orberad_json(env, "runner", "resume", run_id, "--detach")  # a person, who may do anything
    second = started(1)
    assert second.spawned_by == creator
    end_driver(run_id)
    for ref in (f"{second.host}/{second.key}", creator):
        orberad(env, "kill", ref, "--yes")
    orberad(env, "delete", creator, "--yes")

    with web.ServerProcess(env=env):
        third = started(2)
        orberad(env, "kill", f"{third.host}/{third.key}", "--yes")
        until(lambda: tasks(env, run_id)[3]["status"] == "error", what="the fourth", timeout=180)
    assert "reading tools only" in tasks(env, run_id)[3]["error"]


def test_an_unknown_agent_stays_one_and_is_capped_by_core(env, tmp_path, repo):
    config(env, "enabled = true\nmax_parallel = 6")
    file = task_file(tmp_path, repo, *["count"] * 4)
    run_id = detach({**env, "ORBERAD_AGENT": "nobody at all"}, file)
    until(lambda: tasks(env, run_id)[3]["reason"], what="core to say wait")
    assert tasks(env, run_id)[3]["reason"].startswith("start cap: retry in ")
    end_driver(run_id)
    orberad_json(env, "runner", "resume", run_id, "--detach")
    run = orberad_json(env, "runner", "status", run_id)["run"]
    assert run["actor"] == {"agent": "unknown", "tools": "all"}
    capped = json.loads((Path(env["ORBERAD_HOME"]) / "state" / "startcap.json").read_text())
    assert list(capped["starts"]) == ["unknown"]
    orberad(env, "runner", "stop", run_id)


def test_another_name_for_each_run_does_not_pass_the_caps(env, tmp_path, repo):
    config(env, "enabled = true\nstarts_per_hour = 2")
    file = task_file(tmp_path, repo, "count")
    callers = [{"ORBERAD_AGENT": f"fake-{n:012x}"} for n in (7, 8)] + [{}]
    made = [detach({**env, **caller}, file) for caller in callers]
    until(lambda: [*map(lambda r: statuses(env, r)[0], made)].count("done") == 2, what="two")
    until(lambda: any(statuses(env, r) == ["held"] for r in made), what="the third to wait")
    (held,) = [t for r in made for t in tasks(env, r) if t["status"] == "held"]
    assert held["reason"] == "cap: 2 starts an hour" and len(cards(env)) == 2
    for run_id in made:
        orberad(env, "runner", "stop", run_id)


def test_forged_agents_change_nothing(env, tmp_path, repo):
    config(env, "enabled = true")
    file = task_file(tmp_path, repo, "/slow 4", "/ask Which?|this|that")
    run_id = detach(env, file)
    until(lambda: statuses(env, run_id) == ["done", "blocked"], what="the run to end")
    before = tasks(env, run_id)
    genuine = record(before[1]["ref"])
    # an agent made by hand with the refs, and one that copies the token out of a record
    refs = ["--ref", f"runner_run={run_id}", "--ref", "runner_task=jobs-2"]
    orberad(env, "new", "-C", str(repo), "--origin", "runner", *refs, "count")
    spec = StartSpec(
        kind="fake",
        cwd=str(repo),
        actor=Actor("cli", human=False, agent=f"{genuine.host}/{genuine.key}"),
        prompt="count",
        x=genuine.x,
    )
    labels = {"origin": "runner", "refs": genuine.refs}
    with pytest.raises(Refused, match="origin 'runner'"):
        agents.start(replace(spec, **labels))
    copy = agents.start(spec)  # and the labels as any process of the account can write them
    store = RecordStore(Paths.from_env(env), host="box1")
    store.set_fields(copy.key, labels, source="test")
    assert record(f"{copy.host}/{copy.key}").x == genuine.x
    orberad(env, "runner", "resume", run_id)
    after = tasks(env, run_id)
    assert [t["ref"] for t in after] == [t["ref"] for t in before]
    assert [t["status"] for t in after] == ["done", "blocked"]  # and the question is not answered
    assert record(before[1]["ref"]).state == "waiting_input" and len(cards(env)) == 4


def test_a_viewer_and_hostile_text(env, tmp_path, repo):
    config(env, "enabled = true")
    hostile = "<img src=x onerror=alert(1)> \\u202egnp.exe"
    run_id = detach(env, task_file(tmp_path, repo, hostile))
    until(lambda: statuses(env, run_id) == ["done"], what="the run")
    said = orberad(env, "runner", "status", run_id)
    assert "onerror" in said and "\u202e" not in said  # shown as text, and in its own order
    with web.ServerProcess(env=env) as server:
        link = orberad_json(env, "web", "pair", "--viewer")["link"]
        viewer = web.pair(server.url, link)
        assert viewer.get("/api/fleet?all=1").status == 200
        body = {"owner": "runner", "values": {"max_parallel": 9}}
        assert viewer.post("/api/settings", body).status == 403
        for path in ("/api/x/runner/", "/api/x/runner/runs", "/x/runner/"):
            assert viewer.get(path).status == 404 and viewer.post(path).status in (404, 405)
    command = {"command": selfcmd.orberad_argv("mcp"), "env": dict(env)}
    found = mcpclient.call(command, "fleet_list", {"all": True})
    assert "isError" not in found or not found["isError"], found
    token = agents.list_agents()[0].x["runner"]["token"]
    assert token not in json.dumps(found) and "\x1b" not in json.dumps(found)
    assert token not in orberad(env, "runner", "status", run_id, "--json")


def test_many_drivers_and_a_crash_start_no_task_twice(env, tmp_path, repo):
    config(env, "enabled = true\nmax_parallel = 3")
    file = task_file(tmp_path, repo, "/slow 20", "/slow 20", "/slow 20", "count", "count")
    run_id = detach(env, file)
    argv = [sys.executable, "-P", "-c", web.PERSON, "runner", "resume", run_id]
    quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    others = [subprocess.Popen(argv, env=env, **quiet) for _ in range(4)]
    with web.ServerProcess(env=env) as server:
        assert [p.wait(120) for p in others].count(3) >= 3  # busy
        until(lambda: statuses(env, run_id)[:3] == ["running"] * 3, what="three agents")
        assert len(cards(env)) == 3
        end_driver(run_id)

        def lose(run):  # as a crash between a start and its save leaves it
            run["tasks"][1].update(status="starting", ref=None, started_at=time.time())
            return run

        genuine = tasks(env, run_id)[1]["ref"]
        runs.store(Paths.from_env(), run_id).update(lose)
        until(lambda: tasks(env, run_id)[1]["ref"], what="the agent to be found again")
        assert tasks(env, run_id)[1]["ref"] == genuine
        until(lambda: statuses(env, run_id) == ["done"] * 5, what="the run")
        assert "Traceback" not in server.stderr, server.stderr
    assert sorted(c["refs"]["runner_task"] for c in cards(env).values()) == [
        f"jobs-{n}" for n in (1, 2, 3, 4, 5)
    ]
