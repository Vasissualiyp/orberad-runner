"""Tasks on another machine, over core's stand-in ssh: down and up again, a worktree there, and
the agents of a crashed driver found again without a second start."""

from __future__ import annotations

import time

import pytest
from orberad.kernel.paths import Paths
from orberad.testing import plugins, twohosts

from orberad_runner import runs
from realserver import TREE, end_driver, orberad, orberad_json, repository, until

pytestmark = pytest.mark.timeout(600)


@pytest.fixture
def pair(tmp_path, real_tmux_bin, isolated):
    made = twohosts.make(tmp_path / "pair")
    home = plugins.home_with(TREE, made.homes["box1"] / "orberad")
    file = home / "config" / "config.d" / "20-runner.toml"
    file.write_text("[plugins.runner]\nenabled = true\ntick_s = 5\nmax_parallel = 4\n")
    yield made
    made.stop()


def write(tmp_path, *entries):
    file = tmp_path / "far.toml"
    lines = []
    for entry in entries:
        fields = {"kind": "fake", "host": "box2", **entry}
        lines += ["[[task]]", *(f'{key} = "{value}"' for key, value in fields.items())]
    file.write_text("\n".join(lines) + "\n")
    return str(file)


def test_tasks_on_another_machine(pair, tmp_path):
    env = pair.env["box1"]
    repo = repository(pair.homes["box2"])
    link = pair.homes["box2"] / "link"
    link.symlink_to(repo)
    file = write(
        tmp_path,
        {"id": "tree", "prompt": "/slow 30", "cwd": f"~/{repo.name}", "worktree": "ibex"},
        {"id": "plain", "prompt": "/slow 30", "cwd": str(repo)},
        {"id": "linked", "prompt": "/slow 30", "cwd": str(link)},
    )
    pair.set_down("box2", True)
    run_id = orberad_json(env, "runner", "run", file, "--detach")["run_id"]

    def tasks():
        return orberad_json(env, "runner", "status", run_id)["run"]["tasks"]

    until(lambda: tasks()[0]["reason"] == "box2 is down", what="the machine to be missed")
    pair.set_down("box2", False)
    until(lambda: all(t["status"] == "running" for t in tasks()), what="all three to run")
    genuine = [t["ref"] for t in tasks()]
    assert all(ref.startswith("box2/") for ref in genuine)
    end_driver(run_id)

    def lose(run):
        for task in run["tasks"]:
            task.update(status="starting", ref=None, started_at=time.time() - 500)
        return run

    runs.store(Paths.from_env(env), run_id).update(lose)
    out = orberad(env, "runner", "resume", run_id)
    assert out.splitlines()[-1].endswith("finished: 2 done, 1 error"), out
    tree, plain, linked = tasks()
    assert [tree["ref"], plain["ref"]] == genuine[:2]
    assert linked["error"].startswith(f"{genuine[2]} was started for this task")
    assert len(orberad_json(pair.env["box2"], "ls", "--all")["cards"]) == 3
