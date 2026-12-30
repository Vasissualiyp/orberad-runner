from __future__ import annotations

import pytest
from agentctl_core.kernel.clock import iso

from actl_runner import holds
from conftest import FakeLimits

NOW = 2_000_000_000.0
SOON = NOW + 4000


def reason(service=None, records=(), kind="claude", hold_at=80.0):
    return holds.hold_reason(kind, service=service, records=records, hold_at=hold_at, now=NOW)


def test_a_window_used_up_wins(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    service = FakeLimits({"claude": [("five_hour", 99.0, SOON)]}, {"claude": "no quota left"})
    assert reason(service) == "no quota left"


@pytest.mark.parametrize("used, held", [(79.9, False), (80.0, True), (97.0, True)])
def test_the_five_hour_window_from_hold_at(used, held):
    found = reason(FakeLimits({"claude": [("five_hour", used, None)]}))
    assert found == (f"claude 5h {used:.0f}%" if held else None)


@pytest.mark.parametrize("used, held", [(97.0, False), (98.0, True)])
def test_the_week_from_ninety_eight(used, held):
    windows = {"codex": [("five_hour", 1.0, SOON), ("seven_day", used, None)]}
    found = reason(FakeLimits(windows), kind="codex")
    assert (found == "codex wk 98%") is held


def test_the_reset_time_is_named():
    five = reason(FakeLimits({"claude": [("five_hour", 90.0, SOON)]}))
    week = reason(FakeLimits({"claude": [("seven_day", 99.0, SOON)]}))
    assert five.startswith("claude 5h 90% ↻") and len(five.split("↻")[1]) == 5
    assert week.startswith("claude wk 99% ↻") and len(week.split("↻")[1]) == 9


@pytest.mark.parametrize(
    "record, held",
    [
        ({"kind": "claude", "state": "limited", "parent": None}, True),
        ({"kind": "claude", "state": "limited", "parent": "claude-1"}, False),
        ({"kind": "codex", "state": "limited", "parent": None}, False),
        ({"kind": "claude", "state": "working", "parent": None}, False),
    ],
)
@pytest.mark.parametrize("service", [None, FakeLimits()])
def test_a_limited_agent_of_the_kind_holds(record, held, service):
    assert (reason(service, [record]) == "claude limited") is held


def test_a_failing_limits_service_is_passed_over():
    class Broken:
        def hold(self, kind):
            raise RuntimeError("broken")

        snapshot = hold

    assert reason(Broken()) is None


def due(reset=None, since_ago=0.0, service=None, state="limited", wait=900.0):
    rec = {
        "state": state,
        "kind": "claude",
        "limit_reset": reset,
        "state_since": iso(NOW - since_ago),
    }
    return holds.continue_due(rec, service=service, now=NOW, continue_after_s=wait)


def test_a_known_reset_decides():
    assert due(reset=NOW)
    assert not due(reset=NOW + 1, since_ago=99999)
    assert not due(reset=NOW - 1, state="working")


def test_an_unknown_reset_without_the_limits_plugin_waits_the_setting():
    assert not due(since_ago=899)
    assert due(since_ago=900)


def test_an_unknown_reset_with_the_limits_plugin():
    free, held = FakeLimits(), FakeLimits(held={"claude": "used up"})
    assert not due(since_ago=599, service=free)
    assert due(since_ago=600, service=free)
    assert not due(since_ago=5000, service=held)
