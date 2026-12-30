"""The Runner plugin of agentctl-core: runs the tasks of a file as agents, a few at a time."""

from __future__ import annotations

from typing import Any

from agentctl_core.kernel.contrib import CliCommand, NotifyKind, SettingsSchema, Worker
from agentctl_core.kernel.lazy import lazy

from actl_runner import settings as runner_settings

__version__ = "0.1.0"


class _Contributor:
    id = "runner"
    owner = "runner"
    requires: tuple[str, ...] = ()
    optional = ("limits",)

    def __init__(self) -> None:
        self.booted: Any = None
        self._view: Any = {}

    def settings(self, booted: Any) -> runner_settings.Settings:
        """What is in force: the file-only keys from the config files alone, as they are now."""
        return runner_settings.in_force(booted.paths, runner_settings.read(self._view))

    def register(self, api: Any) -> None:
        self._view = api.settings
        tick_s = runner_settings.read(api.settings).tick_s
        command = CliCommand(
            "runner", "run a file of tasks as agents, a few at a time", "actl_runner.cli:Command"
        )
        api.points.contribute("core.cli", command)
        worker = Worker("runner.adopt", lazy("actl_runner.driver:adopt"), every=tick_s)
        api.points.contribute("core.workers", worker)
        schema = SettingsSchema("runner", "server", runner_settings.SCHEMA)
        api.points.contribute("core.settings", schema)
        kind = NotifyKind("runner.finished", "A task run finished", default=True)
        api.points.contribute("core.notify_kinds", kind)
        api.on_ready(self._ready)

    def _ready(self, booted: Any) -> None:
        self.booted = booted


contributor = _Contributor()
