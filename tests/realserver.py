"""A home with the plugin, a real tmux and core's stand-in harness, for real processes."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from orberad.testing import plugins
from orberad.testing.web import PERSON

TREE = Path(__file__).resolve().parent.parent
SHOTS = TREE / "test-results" / "shots"
CONFIG = """
[agents]
default_kind = "fake"

[harness.fake]
work_s = 0.2
"""
WAIT_S = 120.0


def make_home(home: Path, runner: str = "enabled = true\ntick_s = 5") -> dict[str, str]:
    """The environment of processes whose ORBERAD_HOME has the plugin, without PYTHONPATH."""
    plugins.home_with(TREE, home)
    config = home / "config" / "config.d" / "20-runner.toml"
    config.write_text(f"{CONFIG}\n[plugins.runner]\n{runner}\n")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    return {**env, "ORBERAD_HOME": str(home)}


def orberad(env: dict[str, str], *args: str, code: int = 0) -> str:
    """An `orberad` command as a person types it."""
    done = subprocess.run(
        [sys.executable, "-P", "-c", PERSON, *args],
        env=env,
        input="",
        capture_output=True,
        text=True,
        timeout=WAIT_S,
        check=False,
    )
    assert done.returncode == code, (args, done.returncode, done.stdout, done.stderr)
    return done.stdout if code == 0 else done.stderr


def orberad_json(env: dict[str, str], *args: str) -> dict:
    return json.loads(orberad(env, *args, "--json"))


def task_file(folder: Path, cwd: Path, *prompts: str, top: str = "", name: str = "jobs") -> Path:
    lines = [top]
    for number, prompt in enumerate(prompts, start=1):
        lines += ["[[task]]", f'id = "{name}-{number}"', f'prompt = "{prompt}"', f'cwd = "{cwd}"']
    file = folder / f"{name}.toml"
    file.write_text("\n".join(lines) + "\n")
    return file


def repository(folder: Path) -> Path:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    repo = folder / "harbour"
    repo.mkdir()

    def git(*args: str) -> None:
        who = ["-c", "user.name=test", "-c", "user.email=test@example.com"]
        subprocess.run(["git", *who, *args], cwd=repo, env=env, check=True, capture_output=True)

    git("-c", "init.defaultBranch=main", "init", "--template=")
    (repo / "notes.txt").write_text("notes\n")
    git("add", "-A")
    git("commit", "-m", "Start")
    return repo


def until(check, *, what: str, timeout: float = WAIT_S):
    deadline = time.monotonic() + timeout
    while True:
        found = check()
        if found:
            return found
        assert time.monotonic() < deadline, f"not within {timeout:.0f} s: {what}"
        time.sleep(0.5)


def drivers(run_id: str) -> list[int]:
    """The processes that drive this run from the background: ours, found by the run's id."""
    found = []
    for entry in Path("/proc").iterdir():
        try:
            argv = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if b"resume" in argv and run_id.encode() in argv:
            found.append(int(entry.name))
    return found


def end_driver(run_id: str) -> None:
    for pid in drivers(run_id):
        os.kill(pid, signal.SIGKILL)
    until(lambda: not drivers(run_id), what="the driver to end")


def statuses(env: dict[str, str], run_id: str) -> list[str]:
    return [t["status"] for t in orberad_json(env, "runner", "status", run_id)["run"]["tasks"]]


def journal(env: dict[str, str], name: str) -> list[dict]:
    found = []
    for file in sorted((Path(env["ORBERAD_HOME"]) / "state" / "journal").glob("*.jsonl")):
        found += [json.loads(line) for line in file.read_text().splitlines()]
    return [line for line in found if line["name"] == name]
