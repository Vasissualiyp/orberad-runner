from __future__ import annotations

import pytest
from orberad.kernel.clock import iso

from conftest import FakeLimits
from orberad_runner import holds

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


@pytest.mark.parametrize("name", ["month", "a_new_window"])
@pytest.mark.parametrize("used, held", [(97.9, False), (98.0, True)])
def test_every_other_window_from_ninety_eight(name, used, held):
    # hold_at is the 5-hour window's alone
    found = reason(FakeLimits({"codex": [(name, used, None)]}), kind="codex", hold_at=50.0)
    assert (found is not None) is held


def test_a_window_is_called_by_its_own_name_cleaned_and_cut():
    class Named:
        def __init__(self, **window):
            self.window = {"used_percent": 99.0, **window}

        def hold(self, kind):
            return None

        def snapshot(self):
            return {"tools": [{"id": "codex", "windows": [self.window]}]}

    assert reason(Named(id="month", label="mo"), kind="codex") == "codex mo 99%"
    assert reason(Named(id="fortnight"), kind="codex") == "codex fortnight 99%"
    hostile = Named(id="x", label="\x1b[31m\u202eto\nday\x07" + "y" * 50)
    said = reason(hostile, kind="codex")
    assert said.startswith("codex to day") and len(said) < 30
    assert not set("\x1b\n\x07\u202e") & set(said)


def test_a_window_with_a_later_reset_names_the_day(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    found = reason(FakeLimits({"codex": [("month", 99.0, SOON)]}), kind="codex")
    assert len(found.split("↻")[1]) == len("18 May 03:33")


def test_the_five_hour_window_is_named_before_the_others():
    windows = [("month", 100.0, None), ("five_hour", 95.0, None)]
    assert reason(FakeLimits({"codex": windows}), kind="codex") == "codex 5h 95%"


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


class Raw:
    """A service with exactly these tools in its snapshot."""

    def __init__(self, tools):
        self.tools = tools

    def hold(self, kind):
        return None

    def snapshot(self):
        return {"tools": self.tools}


def windows(*found, **tool):
    return Raw([{"id": "claude", "windows": list(found), **tool}])


FULL = {"id": "seven_day", "used_percent": 100.0, "resets_at": SOON}


@pytest.mark.parametrize(
    "used", ["many", "", None, [], {}, True, float("nan"), float("inf"), "nan", -5, "-99", 10**400]
)
def test_a_percentage_that_is_none_holds_nothing_and_hides_nothing(used):
    odd = {"id": "five_hour", "used_percent": used, "resets_at": SOON}
    assert reason(windows(odd)) is None
    assert reason(windows(odd, FULL)).startswith("claude wk 100% ↻")


def test_a_percentage_as_text_or_beyond_the_limit_counts():
    assert reason(windows({"id": "month", "used_percent": "99"})) == "claude month 99%"
    assert reason(windows({"id": "month", "used_percent": 240})) == "claude month 240%"


@pytest.mark.parametrize("at", ["soon", [], 0, None, float("nan"), 1e300])
def test_a_reset_that_is_no_time_is_left_out(at):
    odd = {"id": "seven_day", "used_percent": 99, "resets_at": at}
    assert reason(windows(odd)) == "claude wk 99%"


@pytest.mark.parametrize("ident", [None, 7, [], {}, "", "\x1b[2J", "x" * 10**5])
def test_a_strange_id_still_holds_with_a_short_label(ident):
    said = reason(windows({"id": ident, "used_percent": 99}))
    assert said.startswith("claude ") and said.endswith(" 99%") and len(said) < 30
    assert "\x1b" not in said


@pytest.mark.parametrize(
    "tools",
    [None, "x", 5, [None], ["claude"], [{"id": "claude"}], [{"id": "claude", "windows": 3}]],
)
def test_a_snapshot_of_another_shape_holds_nothing(tools):
    assert reason(Raw(tools)) is None


@pytest.mark.parametrize("name", ["five_hour", "seven_day", "month", "a_new_window"])
def test_a_window_whose_reset_has_passed_holds_nothing(name):
    def full(at):
        return windows({"id": name, "used_percent": 100, "resets_at": at})

    assert reason(full(NOW + 1)) is not None
    assert reason(full(NOW)) is None and reason(full(NOW - 9)) is None


def test_old_numbers_without_a_reset_do_not_hold_for_ever():
    endless = {"id": "month", "used_percent": 100}
    assert reason(windows(endless, stale=False)) == "claude month 100%"
    assert reason(windows(endless, stale=True)) is None
    assert reason(windows(FULL, stale=True)) is not None  # its reset ends it


def test_a_limited_agent_holds_until_its_reset():
    def limited(reset):
        return [{"kind": "claude", "state": "limited", "parent": None, "limit_reset": reset}]

    assert reason(None, limited(None)) == reason(None, limited(SOON)) == "claude limited"
    assert reason(None, limited(NOW)) is None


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
