"""The `[plugins.runner]` settings, and which of them only the config files may change."""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass, fields, replace
from typing import Any

from agentctl_core.kernel import config
from agentctl_core.kernel.errors import ConfigError
from agentctl_core.kernel.paths import Paths

# read from the config files alone: they decide whether and how many agents are started
FILE_ONLY = ("enabled", "max_running", "starts_per_hour")
# key -> (lowest, highest)
BOUNDS = {
    "max_running": (1, 20),
    "starts_per_hour": (1, 200),
    "max_parallel": (1, 20),
    "hold_at": (1, 100),
    "tick_s": (5, 300),
    "continue_after_s": (60, 604800),
    "offline_give_up_s": (60, 604800),
    "keep_days": (1, 3650),
}
_warned: set[str] = set()


@dataclass(frozen=True)
class Settings:
    enabled: bool = False
    max_running: int = 6
    starts_per_hour: int = 30
    max_parallel: int = 2
    hold_at: float = 90.0
    tick_s: float = 20.0
    continue_after_s: float = 1800.0
    offline_give_up_s: float = 1800.0
    adopt: bool = True
    keep_days: float = 30.0


def read(view: Mapping[str, Any]) -> Settings:
    """A wrong type gives the default, a number out of range the nearest bound."""
    found: dict[str, Any] = {}
    for field in fields(Settings):
        name, default = field.name, field.default
        value = view.get(name, default)
        if isinstance(default, bool):
            good = isinstance(value, bool)
        else:
            whole = isinstance(default, int)
            good = isinstance(value, int if whole else (int, float)) and not isinstance(value, bool)
            good = good and (whole or math.isfinite(value))
        if not good:
            _warn(name, f"the setting {name} has the wrong type: {default!r} is used")
            value = default
        elif name in BOUNDS:
            low, high = BOUNDS[name]
            value = type(default)(min(max(value, low), high))
        found[name] = value
    return Settings(**found)


def in_force(paths: Paths, s: Settings) -> Settings:
    """`s` with the keys of FILE_ONLY as the config files say now, not as they were when this
    process started. Files that cannot be read turn the runner off."""
    try:
        found = read(config.load(paths).section("plugins.runner"))
    except ConfigError as error:
        _warn("config", f"the runner is off while the config cannot be read: {error}")
        return replace(s, enabled=False)
    return replace(s, **{name: getattr(found, name) for name in FILE_ONLY})


def _warn(name: str, text: str) -> None:
    if name not in _warned:
        _warned.add(name)
        logging.getLogger("actl.runner").warning("%s", text)


def _rule(name: str, title: str) -> dict[str, Any]:
    default = getattr(Settings, name)
    if isinstance(default, bool):
        rule: dict[str, Any] = {"type": "boolean"}
    else:
        rule = {"type": "integer" if isinstance(default, int) else "number"}
        rule["minimum"], rule["maximum"] = BOUNDS[name]
    rule |= {"title": title, "default": default}
    # the keys of the config files are read again before every start
    rule["x-file-only" if name in FILE_ONLY else "x-restart"] = True
    return rule


_TITLES = {
    "enabled": "Start agents from task files",
    "max_running": "Agents of all runs at once, at most",
    "starts_per_hour": "Starts in an hour, all runs together",
    "max_parallel": "Tasks of one run at once, unless the file says otherwise",
    "hold_at": "Hold new starts from this percent of the 5-hour window",
    "tick_s": "Seconds between looks at the agents",
    "continue_after_s": "Seconds before continue when the reset is not known",
    "offline_give_up_s": "Seconds a machine may stay down before its task fails",
    "adopt": "Let the web server drive runs that nobody drives",
    "keep_days": "Days a finished run is kept",
}
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {name: _rule(name, title) for name, title in _TITLES.items()},
}
