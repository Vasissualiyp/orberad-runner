"""A real web server with the plugin: its worker finishes a run whose driver was killed, the caps
hold across runs, a forged record is not taken over, and the web cannot turn the runner on."""

from __future__ import annotations

import time

import pytest
from orberad import agents
from orberad.kernel.paths import Paths
from orberad.model.types import Actor, StartSpec
from orberad.testing import web

from orberad_runner import runs, taskfile
from orberad_runner.settings import Settings
from realserver import (
    end_driver,
    journal,
    make_home,
    orberad_json,
    repository,
    statuses,
    task_file,
    until,
)

pytestmark = pytest.mark.timeout(600)
RUNNER = "enabled = true\ntick_s = 5\nmax_running = 2"


@pytest.fixture
def env(tmp_path, real_tmux_bin, isolated):
    return make_home(isolated, RUNNER)


def cards(env):
    return orberad_json(env, "ls", "--all")["cards"]


def state(env, run_id):
    return orberad_json(env, "runner", "status", run_id)["state"]


def test_the_server_finishes_a_run_whose_driver_was_killed(env, tmp_path):
    repo = repository(tmp_path)
    first = task_file(tmp_path, repo, "/slow 25", "/slow 25", name="first")
    run_id = orberad_json(env, "runner", "run", str(first), "--detach")["run_id"]
    until(lambda: statuses(env, run_id) == ["running"] * 2, what="both agents to run")
    end_driver(run_id)
    assert state(env, run_id) == "waiting"

    second = task_file(tmp_path, repo, "count", name="second")
    other = orberad_json(env, "runner", "run", str(second), "--detach")["run_id"]
    until(lambda: statuses(env, other) == ["held"], what="the second run to wait")
    held = orberad_json(env, "runner", "status", other)["run"]["tasks"][0]
    assert held["reason"] == "cap: 2 agents running" and len(cards(env)) == 2

    with web.ServerProcess(env=env) as server:
        until(lambda: state(env, run_id) == "finished", what="the server to finish the run")
        until(lambda: state(env, other) == "finished", what="the second run")
        until(lambda: len(journal(env, "runner.finished")) == 2, what="both notes")
        assert "Traceback" not in server.stderr, server.stderr
    assert statuses(env, run_id) == ["done", "done"] and statuses(env, other) == ["done"]
    found = cards(env)
    tasks = sorted(c["refs"]["runner_task"] for c in found)
    assert tasks == ["first-1", "first-2", "second-1"]
    notes = [e["data"]["kind"] for e in journal(env, "notify.request")]
    assert notes == ["runner.finished"] * 2


def test_a_forged_record_is_not_taken_over(env, tmp_path):
    repo = repository(tmp_path)
    paths = Paths.from_env()
    file = task_file(tmp_path, repo, "count")
    loaded = taskfile.load(file, Settings(), default_kind="fake", own_host="box1")
    run_id = runs.create(paths, loaded, file=str(file), actor_agent=None, now=time.time())["run_id"]

    def crashed(run):
        run["tasks"][0].update(status="starting", started_at=time.time() - 500, tokens=["a" * 32])
        return run

    runs.store(paths, run_id).update(crashed)
    forged = agents.start(
        StartSpec(
            kind="fake",
            cwd=str(repo),
            actor=Actor("cli", human=True),
            prompt="count",
            origin="runner",
            refs={"runner_run": run_id, "runner_task": "jobs-1"},
            x={"runner": {"run": run_id, "task": "jobs-1", "token": "b" * 32}},
        )
    )
    assert [c["ref"] for c in cards(env)] == [f"{forged.host}/{forged.key}"]
    with web.ServerProcess(env=env) as server:
        until(lambda: state(env, run_id) == "finished", what="the run")
        assert "Traceback" not in server.stderr, server.stderr
    (task,) = orberad_json(env, "runner", "status", run_id)["run"]["tasks"]
    assert task["status"] == "done" and task["ref"] != f"{forged.host}/{forged.key}"
    assert len(cards(env)) == 2


def test_the_web_refuses_the_settings_of_the_config_files(env):
    with web.ServerProcess(env=env) as server:
        session = web.pair(server.url, server.pair_link)
        schema = next(
            s
            for s in session.get("/api/settings/schema").json()["schemas"]
            if s["owner"] == "runner"
        )
        properties = schema["schema"]["properties"]
        file_only = sorted(n for n, rule in properties.items() if rule.get("x-file-only"))
        assert file_only == ["enabled", "max_running", "starts_per_hour"]
        for name, value in (("enabled", False), ("max_running", 20), ("starts_per_hour", 200)):
            reply = session.post("/api/settings", {"owner": "runner", "values": {name: value}})
            assert reply.status == 400 and "config file" in reply.json()["error"], reply.body
        reply = session.post("/api/settings", {"owner": "runner", "values": {"max_parallel": 4}})
        assert reply.status == 200, reply.body
        reply = session.post("/api/settings", {"owner": "runner", "values": {"tick_s": 1}})
        assert reply.status == 400
