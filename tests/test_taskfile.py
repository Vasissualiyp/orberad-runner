from __future__ import annotations

import os

import pytest
from agentctl_core.kernel.errors import Refused

from actl_runner import taskfile
from actl_runner.settings import Settings
from conftest import toml


def load(tmp_path, text, settings=None, which=lambda name: "/usr/bin/git"):
    file = tmp_path / "t.toml"
    file.write_text(text)
    return taskfile.load(
        file, settings or Settings(), default_kind="codex", own_host="box1", which=which
    )


def entry(**more):
    values = {"prompt": "tidy the notes", "cwd": "/srv/demo", **more}
    return "[[task]]\n" + "".join(f"{k} = {toml(v)}\n" for k, v in values.items())


def test_defaults(tmp_path):
    loaded = load(tmp_path, entry())
    assert (loaded.max_parallel, loaded.hold_at, loaded.warnings) == (2, 90.0, [])
    (task,) = loaded.tasks
    assert (task["id"], task["status"]) == ("task-1", "pending")
    spec = task["spec"]
    assert (spec["kind"], spec["host"], spec["worktree"], spec["refs"]) == ("codex", "", None, {})


def test_values_of_the_file_and_of_the_task(tmp_path):
    top = "max_parallel = 5\nhold_at = 55\nworktree = true\n"
    text = top + entry(id="a", host="box1", refs={"ticket": "17"})
    text += entry(id="b", host="box2", worktree="spare", kind="claude", model="m1", name="ibex")
    text += entry(id="c", worktree=False, group="g-1", join_project="harbour")
    loaded = load(tmp_path, text, Settings(max_running=20))
    assert (loaded.max_parallel, loaded.hold_at) == (5, 55.0)
    a, b, c = (t["spec"] for t in loaded.tasks)
    assert (a["host"], a["worktree"], a["refs"]) == ("", "", {"ticket": "17"})
    assert (b["host"], b["worktree"], b["model"], b["name"]) == ("box2", "spare", "m1", "ibex")
    assert (c["worktree"], c["group"], c["join_project"]) == (None, "g-1", "harbour")


def test_the_cap_of_the_plugin_cuts_max_parallel(tmp_path):
    loaded = load(tmp_path, "max_parallel = 9\n" + entry(), Settings(max_running=4))
    assert loaded.max_parallel == 4
    assert loaded.warnings == ["max_parallel 9 cut to max_running 4"]


@pytest.mark.parametrize(
    "bad",
    [
        {"prompt": ""},
        {"prompt": "x" * 100_001},
        {"cwd": "notes"},
        {"cwd": "~other/notes"},
        {"kind": "Big Model"},
        {"worktree": 3},
        {"model": 4},
        {"refs": {"ticket": "has space"}},
        {"id": "no/slash"},
    ],
)
def test_a_bad_task_is_alone_in_its_error(tmp_path, bad):
    loaded = load(tmp_path, entry(**bad) + entry(id="good"))
    first, second = loaded.tasks
    assert first["status"] == "error" and first["error"]
    assert second["status"] == "pending"


def test_missing_fields(tmp_path):
    loaded = load(tmp_path, '[[task]]\ncwd = "/srv/demo"\n[[task]]\nprompt = "go"\n')
    assert [t["status"] for t in loaded.tasks] == ["error", "error"]


def test_a_duplicate_id_fails_the_later_one(tmp_path):
    loaded = load(tmp_path, entry(id="same") + entry(id="same"))
    assert [t["status"] for t in loaded.tasks] == ["pending", "error"]
    assert loaded.tasks[1]["error"] == "duplicate id"


@pytest.mark.parametrize(
    "text",
    [
        "not toml [",
        "max_parallel = 0\n",
        "max_parallel = 2.5\n",
        "hold_at = 101\n",
        'worktree = "yes"\n',
        "",
        "task = 3\n",
    ],
)
def test_a_file_that_cannot_be_used_is_refused(tmp_path, text):
    with pytest.raises(Refused) as refused:
        load(tmp_path, text + (entry() if text.startswith(("max", "hold", "work")) else ""))
    assert refused.value.code == "bad_request"


def test_more_than_five_hundred_tasks_are_refused(tmp_path):
    with pytest.raises(Refused, match="at most 500"):
        load(tmp_path, entry() * 501)


def test_a_file_that_is_too_large_or_not_a_file(tmp_path):
    with pytest.raises(Refused, match="larger"):
        load(tmp_path, entry() + "#" * taskfile.MAX_BYTES)
    pipe = tmp_path / "pipe.toml"
    os.mkfifo(pipe)
    with pytest.raises(Refused, match="not a regular file"):
        taskfile.load(pipe, Settings(), default_kind="codex", own_host="box1")
    with pytest.raises(Refused, match="cannot read"):
        taskfile.load(tmp_path / "none", Settings(), default_kind="codex", own_host="box1")


def test_a_task_cannot_raise_its_rights(tmp_path):
    extra = 'args = ["--all"]\nenv = {A = "b"}\ntools = "all"\norigin = "user"\nx = {}\n'
    text = "shell = 1\n" + entry(id="a", refs={"runner_run": "1", "kept": "2"}) + extra
    loaded = load(tmp_path, text)
    spec = loaded.tasks[0]["spec"]
    assert set(spec) == {
        "kind", "cwd", "prompt", "host", "model", "name", "worktree", "group", "join_project",
        "refs",
    }  # fmt: skip
    assert spec["refs"] == {"kept": "2"}
    assert loaded.warnings[0] == "ignored unknown keys: shell"
    for name in ("args", "env", "tools", "origin", "x", "refs.runner_run"):
        assert name in loaded.warnings[1]


def test_a_worktree_needs_git_on_this_machine(tmp_path):
    text = entry(id="here", worktree=True) + entry(id="there", worktree=True, host="box2")
    here, there = load(tmp_path, text + entry(), which=lambda name: None).tasks[:2]
    assert here["error"] == "git is not installed; a worktree needs it"
    assert there["status"] == "pending"


def test_tasks_sharing_a_directory_are_warned_about(tmp_path):
    text = entry(id="a") + entry(id="b") + entry(id="c", worktree=True)
    loaded = load(tmp_path, text)
    assert loaded.warnings == [
        "a: shares /srv/demo with b without a worktree",
        "b: shares /srv/demo with a without a worktree",
    ]
