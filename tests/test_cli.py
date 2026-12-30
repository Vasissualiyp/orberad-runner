"""`orberad runner` on the booted base with the plugin, over the made-up fleet."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from orberad.cli import main
from orberad.kernel.types import Actor
from orberad.testing import plugins

from conftest import TREE, FakeLimits
from orberad_runner import cli, driver, runs


@pytest.fixture
def home(monkeypatch):
    def make(config="enabled = true\ntick_s = 5"):
        import os

        home = Path(os.environ["ORBERAD_HOME"])
        plugins.home_with(TREE, home)
        file = home / "config" / "config.d" / "20-runner.toml"
        file.write_text(f'[agents]\ndefault_kind = "fake"\n[plugins.runner]\n{config}\n')
        return plugins.boot_with(TREE, home=home)

    return make


@pytest.fixture
def person(monkeypatch):
    monkeypatch.setattr(cli.rails, "cli_actor", lambda: Actor("cli", human=True))


@pytest.fixture
def jobs(project, tmp_path):
    file = tmp_path / "jobs.toml"
    file.write_text(f'[[task]]\nid = "one"\nprompt = "count"\ncwd = "{project}"\n')
    return file


def orberad(booted, *args):
    out, err = io.StringIO(), io.StringIO()
    status = main.run(["runner", *args], booted, out, err)
    return status, out.getvalue(), err.getvalue()


def test_the_runner_is_off_until_the_config_says_otherwise(home, jobs, world, person):
    booted = home("max_parallel = 2")
    for command in (["run", str(jobs)], ["resume", "20330101-0000-0a0a"]):
        status, _, err = orberad(booted, *command, "--json")
        assert status == 2 and json.loads(err)["code"] == "bad_request"
        assert "set enabled = true" in err
    status, out, _ = orberad(booted, "run", str(jobs), "--dry-run")
    assert status == 0 and "run (dry run) · 1 task" in out
    assert "needs the limits plugin" in out
    assert orberad(booted, "status")[:2] == (0, "no runs\n")
    assert world.specs == []


def test_the_settings_page_cannot_turn_it_on(home, jobs, world):
    booted = home("max_parallel = 2")
    saved = booted.paths.state_dir / "settings.json"
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_text('{"items": {"runner": {"enabled": true, "starts_per_hour": 200}}}')
    booted = plugins.boot_with(TREE, home=booted.paths.home)
    status, _, err = orberad(booted, "run", str(jobs))
    assert status == 2 and "the runner is off" in err


def test_dry_run_as_json(home, jobs, person):
    status, out, _ = orberad(home(), "run", str(jobs), "--dry-run", "--max", "20", "--json")
    found = json.loads(out)
    assert status == 0 and found["run"]["run_id"] is None and found["run"]["max_parallel"] == 6
    assert found["warnings"] == ["--max 20 cut to max_running 6"]
    assert [t["status"] for t in found["run"]["tasks"]] == ["pending"]
    assert found["run"]["tasks"][0]["spec"]["kind"] == "fake"


def test_run_status_resume_and_stop(home, jobs, world, person, clock, monkeypatch):
    booted = home()
    monkeypatch.setattr(booted, "clock", clock)
    world.on_start = lambda: world.set(world.only(), "done", last_output="Counted.")
    status, out, err = orberad(booted, "run", str(jobs), "--hold-at", "50")
    assert (status, err) == (0, "")
    lines = out.splitlines()
    assert "hold at 50% (needs the limits plugin" in lines[0] and "max 2" in lines[0]
    assert lines[-1].endswith("finished: 1 done")
    run_id = lines[-1].split()[1]
    status, out, _ = orberad(booted, "status", "--json")
    assert json.loads(out) == {
        "runs": [{"run_id": run_id, "state": "finished", "counts": {"done": 1}}]
    }
    status, out, _ = orberad(booted, "status", run_id)
    assert status == 0 and "Counted." in out and "finished" in out
    status, out, _ = orberad(booted, "status", run_id, "--json")
    found = json.loads(out)
    assert found["state"] == "finished" and "tokens" not in found["run"]["tasks"][0]
    status, out, _ = orberad(booted, "resume", run_id, "--json")
    assert status == 0 and json.loads(out)["tasks"][0]["status"] == "done"
    status, out, _ = orberad(booted, "stop", run_id)
    assert status == 0
    assert "0 tasks will not start; 0 running agents are left alone" in out
    assert json.loads(orberad(booted, "stop", run_id, "--json")[1])["run"]["stopped"]
    assert len(world.specs) == 1


def test_exit_codes(home, jobs, world, person, clock, make_run):
    booted = home()
    assert orberad(booted, "run", str(jobs.parent / "none.toml"))[0] == 2
    assert orberad(booted, "run", str(jobs), "--max", "0")[0] == 2
    assert orberad(booted, "status", "20330101-0000-0a0a")[0] == 4
    run = make_run()
    with runs.driving(booted.paths, run["run_id"]):
        status, _, err = orberad(booted, "resume", run["run_id"], "--json")
        assert status == 3 and json.loads(err)["code"] == "busy"
        assert orberad(booted, "resume", run["run_id"], "--detach")[0] == 3


def test_interrupted(home, jobs, world, person, monkeypatch):
    booted = home()

    def interrupt(*args, **more):
        raise KeyboardInterrupt

    monkeypatch.setattr(driver, "drive", interrupt)
    status, out, _ = orberad(booted, "run", str(jobs))
    (run,) = runs.all_runs(booted.paths)
    assert status == 130
    assert out.endswith(f"interrupted; resume with: orberad runner resume {run['run_id']}\n")


def test_a_run_made_inside_an_agent_keeps_its_actor(home, jobs, world, monkeypatch, clock):
    booted = home()
    monkeypatch.setattr(booted, "clock", clock)
    agent = Actor("cli", human=False, agent="box1/claude-00000000000a")
    monkeypatch.setattr(cli.rails, "cli_actor", lambda: agent)
    world.on_start = lambda: world.set(world.refs()[-1], "done")
    assert orberad(booted, "run", str(jobs))[0] == 0
    (run,) = runs.all_runs(booted.paths)
    assert run["actor"] == {"agent": "box1/claude-00000000000a", "tools": "all"}
    assert world.specs[0].actor.agent == "box1/claude-00000000000a"
    monkeypatch.setattr(cli.rails, "cli_actor", lambda: Actor("cli", human=True))
    orberad(booted, "resume", run["run_id"])
    assert runs.load(booted.paths, run["run_id"])["actor"]["agent"] == agent.agent


def test_a_reader_stays_a_reader_when_its_record_is_gone(home, jobs, world, monkeypatch, clock):
    booted = home()
    monkeypatch.setattr(booted, "clock", clock)
    agent = Actor("cli", human=False, agent="box1/claude-00000000000b")
    monkeypatch.setattr(cli.rails, "cli_actor", lambda: agent)
    monkeypatch.setattr(cli.rails, "caller_reads", lambda actor: actor == agent)
    world.on_start = lambda: world.set(world.refs()[-1], "waiting_input")
    assert orberad(booted, "run", str(jobs))[0] == 0
    monkeypatch.setattr(cli.rails, "caller_reads", lambda actor: False)
    assert [s.tools for s in world.specs] == ["read"]
    (run,) = runs.all_runs(booted.paths)
    assert run["actor"]["tools"] == "read"
    assert cli.driver.starts.spec(run, run["tasks"][0]).tools == "read"


def test_text_of_a_task_file_cannot_steer_the_terminal(home, project, tmp_path, world, person):
    file = tmp_path / "hostile.toml"
    file.write_text(
        '"\\u001b]0;owned\\u0007top" = 1\n[[task]]\nprompt = "count"\n'
        f'cwd = "{project}"\n"\\u001b[2Jkey" = 1\nmodel = "\\u202em"\n'
    )
    status, out, err = orberad(home(), "run", str(file), "--dry-run")
    assert status == 0 and "ignored unknown keys" in out and "model must be" in out
    assert not set("\x1b\x07\u202e") & set(out + err)


def test_stop_says_that_a_limited_agent_goes_on(home, world, clock, make_run, ticker):
    run = make_run({"id": "a"})
    ticker(run["run_id"])
    booted = home()
    status, out, _ = orberad(booted, "stop", run["run_id"])
    assert status == 0 and out.splitlines() == [
        f"run {run['run_id']} stopped: 0 tasks will not start; 1 running agent is left alone",
        "an agent that hits a usage limit is still told to continue after it",
    ]


def test_dry_run_says_which_tasks_would_be_held(home, project, tmp_path, world, monkeypatch):
    file = tmp_path / "held.toml"
    file.write_text(
        f'[[task]]\nid = "one"\nprompt = "count"\ncwd = "{project}"\n'
        f'[[task]]\nid = "two"\nprompt = "count"\ncwd = "{project}"\nkind = "codex"\n'
    )
    booted = home()
    limits = FakeLimits({"codex": [("month", 99.0, None)]})
    monkeypatch.setattr(cli, "_service", lambda args: limits)
    status, out, err = orberad(booted, "run", str(file), "--dry-run")
    assert (status, err) == (0, "")
    one, two = out.splitlines()[-2:]
    assert "held" not in one and "  would be held: codex month 99% · " in two
    status, out, _ = orberad(booted, "run", str(file), "--dry-run", "--json")
    held = [(t["id"], t["would_hold"]) for t in json.loads(out)["run"]["tasks"]]
    assert held == [("one", ""), ("two", "codex month 99%")]
    assert world.specs == [] and orberad(booted, "status")[1] == "no runs\n"


@pytest.mark.parametrize(
    "windows",
    [
        [("five_hour", 91.0, None)],
        [("five_hour", 91.0, 1.0)],
        [("seven_day", 98.0, 2_000_000_900.0)],
        [("month", "99", None)],
        [("month", "many", None), ("other", 100, None)],
        [("month", 97.9, None)],
    ],
)
def test_the_dry_run_says_what_the_first_tick_does(
    home, paths, world, make_run, ticker, tmp_path, monkeypatch, windows
):
    limits = FakeLimits({"claude": windows})
    monkeypatch.setattr(cli, "_service", lambda args: limits)
    run = make_run({"id": "one"})
    file = str(tmp_path / "tasks.toml")
    out = orberad(home(), "run", file, "--dry-run", "--json")[1]
    [said] = json.loads(out)["run"]["tasks"]
    [done] = ticker(run["run_id"], service=limits)[0]["tasks"]
    assert (done["status"] == "held") is bool(said["would_hold"])
    assert said["would_hold"] == done["reason"]
