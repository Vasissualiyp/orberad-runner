"""Shared fixtures. Every value here is made up."""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace

import pytest
from agentctl_core.agents import records

import homeguard  # noqa: F401 - before anything of the plugin: from here on no home is the real one
from actl_runner import driver, runs, starts, taskfile
from actl_runner.settings import FILE_ONLY, Settings
from fleetworld import FakeWorld

pytest_plugins = ["agentctl_core.testing.isolation"]

TREE = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _own_records(monkeypatch):
    """Core builds its records context once a process: each test builds it for its own home."""
    monkeypatch.setattr(records, "_current", None)


@pytest.fixture
def paths():
    from agentctl_core.kernel.paths import Paths

    found = Paths.from_env()
    found.ensure()
    return found


@pytest.fixture
def clock():
    from agentctl_core.kernel.clock import FakeClock

    return FakeClock(2_000_000_000.0)


@pytest.fixture
def world(monkeypatch, clock):
    made = FakeWorld(clock)
    monkeypatch.setattr(starts.groups, "start", made.start)
    monkeypatch.setattr(starts.route, "send", made.send)
    monkeypatch.setattr(starts.route, "continue_one", made.continue_one)
    monkeypatch.setattr(driver.fleet, "host_data", made.host_data)
    monkeypatch.setattr(driver.fleet, "down", lambda host: None)
    return made


@pytest.fixture
def project(tmp_path):
    found = tmp_path / "harbour"
    found.mkdir()
    return found


@pytest.fixture
def make_run(paths, clock, project, tmp_path):
    """A run in the store from a list of task tables (or a whole file as text)."""

    def make(*tasks, top="", settings=None, actor=None):
        lines = [top]
        for number, task in enumerate(tasks or ({},)):
            entry = {"prompt": f"job {number}", "cwd": str(project), "kind": "claude", **task}
            lines.append("[[task]]")
            lines += [f"{key} = {toml(value)}" for key, value in entry.items()]
        file = tmp_path / "tasks.toml"
        file.write_text("\n".join(lines) + "\n")
        loaded = taskfile.load(file, settings or Settings(), default_kind="claude", own_host="box1")
        return runs.create(paths, loaded, file=str(file), actor_agent=actor, now=clock.now())

    return make


def toml(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k} = {toml(v)}" for k, v in value.items()) + "}"
    if isinstance(value, str):
        import json

        return json.dumps(value)
    return str(value)


def config_says(paths, s):
    """Write the keys that only the config files decide, as the person would."""
    paths.config_d.mkdir(parents=True, exist_ok=True)
    lines = [f"{name} = {toml(getattr(s, name))}" for name in FILE_ONLY]
    (paths.config_d / "20-runner.toml").write_text("\n".join(["[plugins.runner]", *lines, ""]))


@pytest.fixture
def ticker(paths, clock, world):
    """One tick of a run with the given settings; returns (run, printed lines)."""

    def tick(run_id, service=None, **settings):
        out = io.StringIO()
        s = Settings(**{"enabled": True, **settings})
        config_says(paths, s)
        run = driver.tick(paths, run_id, service=service, clock=clock, s=s, out=out)
        return run, out.getvalue().splitlines()

    return tick


class FakeLimits:
    """The service limits.windows as this plugin knows it."""

    def __init__(self, windows=None, held=None):
        self.windows, self.held = windows or {}, held or {}

    def snapshot(self):
        tools = [
            {"id": kind, "windows": [{"id": i, "used_percent": p, "resets_at": r} for i, p, r in w]}
            for kind, w in self.windows.items()
        ]
        return {"tools": tools}

    def hold(self, kind):
        reason = self.held.get(kind)
        return {"reason": reason, "until": None} if reason else None


def booted_like(paths, clock, service=None):
    services = SimpleNamespace(get=lambda name, spec="": service)
    return SimpleNamespace(paths=paths, clock=clock, services=services)
