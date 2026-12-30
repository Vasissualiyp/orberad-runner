"""The planner alone. Each test tells a run what the fleet looks like, tick after tick, and says
what it must decide."""

from __future__ import annotations

import pytest

from orberad_runner import plan

T0 = 5_400_000.0


class Story:
    """A run whose tasks work on box1 (or where `on` says); `tick` plans, applies and returns
    the decisions as "verb task"."""

    def __init__(self, *names, places=2, kinds=None, on=""):
        self.now = T0
        spec = {"cwd": "/srv/demo", "worktree": None, "host": on}
        self.run = {"max_parallel": places, "stopped": False, "tasks": []}
        for name in names:
            kind = (kinds or {}).get(name, "claude")
            self.run["tasks"].append(
                {
                    "id": name, "status": "pending", "spec": {**spec, "kind": kind}, "ref": None,
                    "reason": "", "started_at": None, "retry_at": 0.0, "missing": 0,
                    "continued_since": None, "limit_reset": None, "tokens": [],
                }
            )  # fmt: skip
        self.fleet = {}

    def __getitem__(self, name):
        return next(t for t in self.run["tasks"] if t["id"] == name)

    def agent(self, name, state="working", **more):
        """The task's agent is in this state now; a new state is a new episode."""
        old = self.fleet.get(f"box1/{name}", {})
        fresh = {"state_since": f"at {self.now}"} if old.get("state") != state else {}
        self.fleet[f"box1/{name}"] = {
            "host": "box1", "kind": "claude", "parent": None, "last_output": "",
            "limit_reset": None, "background": "", "startup_idle": False,
            **old, "state": state, **fresh, **more,
        }  # fmt: skip
        if self[name]["ref"] is None:
            self[name].update(ref=f"box1/{name}", status="running", started_at=self.now)

    def tick(self, seconds=30, *, act=True, **seen):
        self.now += seconds
        view = {
            "records": self.fleet, "stale_hosts": [], "polled": {"box1": self.now},
            "holds": {}, "due": {}, "found": {}, "misplaced": {}, **seen,
        }  # fmt: skip
        actions = plan.plan(self.run, view, self.now)
        if act:
            plan.apply(self.run, actions, self.now)
        return [f"{a['op']} {a['task']}" for a in actions]

    @property
    def shown(self):
        return " ".join(t["status"] for t in self.run["tasks"])


def test_places_are_given_in_the_order_of_the_file():
    story = Story("sweep", "paint", "dust", "mop", places=3)
    assert story.tick() == ["start sweep", "start paint", "start dust"]


def test_who_keeps_a_place_and_who_gives_it_up():
    story = Story("sweep", "paint", "dust")
    story.agent("sweep")
    story.agent("paint")
    assert story.tick() == []
    story.agent("paint", "waiting_input")  # the person's turn: another task may go on
    assert story.tick() == ["set paint", "start dust"]
    assert story.shown == "running blocked pending"


@pytest.mark.parametrize(
    "state, more, status",
    [
        ("done", {}, "done"),
        ("done", {"background": "a build"}, "running"),
        ("idle", {}, "done"),
        ("idle", {"startup_idle": True}, "running"),
        ("limited", {}, "limited"),
        ("needs_permission", {}, "blocked"),
        ("waiting_input", {}, "blocked"),
        ("error", {}, "blocked"),
        ("dead", {}, "error"),
        ("something new", {}, "running"),
    ],
)
def test_what_the_state_of_an_agent_means_for_its_task(state, more, status):
    story = Story("sweep")
    story.agent("sweep", state, **more)
    story.tick()
    assert story.shown == status
    if status == "error":
        assert story["sweep"]["error"] == "agent died before finishing"


def test_background_work_keeps_the_place():
    story = Story("sweep", "paint", places=1)
    story.agent("sweep", "done", background="a build")
    assert story.tick() == ["set sweep"]
    assert story["sweep"]["reason"] == plan.BACKGROUND_REASON
    story.agent("sweep", "done", background="")
    assert story.tick() == ["set sweep", "start paint"]


def test_an_agent_that_vanished_is_given_three_looks():
    story = Story("sweep")
    story.agent("sweep")
    kept = story.fleet.pop("box1/sweep")
    story.tick()
    story.tick()
    story.fleet["box1/sweep"] = kept  # back again: the count begins anew
    story.tick()
    assert (story.shown, story["sweep"]["missing"]) == ("running", 0)
    story.fleet.clear()
    looks = [(story.tick(), story.shown)[1] for _ in range(3)]
    assert looks == ["running", "running", "error"]
    assert story["sweep"]["error"] == "agent is gone"


def test_a_machine_that_did_not_answer_says_nothing():
    story = Story("sweep")
    story.agent("sweep", "dead")
    assert story.tick(stale_hosts=["box1"]) == []
    story.fleet.clear()
    for seen in ({"stale_hosts": ["box1"]}, {"polled": {"box1": T0 - 1}}, {"polled": {}}):
        assert [story.tick(**seen) for _ in range(4)] == [[]] * 4
    assert story.shown == "running"


@pytest.mark.parametrize("pause", ["waiting_input", "limited"])
def test_an_agent_that_goes_on_is_followed_again(pause):
    story = Story("sweep")
    story.agent("sweep", pause)
    story.tick()
    assert story.shown != "running"
    story.agent("sweep", "working")
    story.tick()
    assert story.shown == "running"


def test_a_hold_stops_one_harness_only_and_ends_by_itself():
    story = Story("sweep", "paint", kinds={"paint": "codex"})
    assert story.tick(holds={"claude": "claude is full"}) == ["hold sweep", "start paint"]
    assert (story.shown, story["sweep"]["reason"]) == ("held pending", "claude is full")
    story["paint"]["status"] = "done"
    assert story.tick(holds={"claude": "claude is full"}) == []
    assert story.tick(holds={"claude": "still full"}) == ["hold sweep"]
    assert story.tick() == ["release sweep", "start sweep"]


@pytest.mark.parametrize("reason", ["cap: 4 starts an hour", plan.OFF_REASON])
def test_what_the_runner_holds_itself_is_simply_tried_again(reason):
    story = Story("sweep")
    story["sweep"].update(status="held", reason=reason)
    assert story.tick() == ["start sweep"]


def test_a_task_waits_for_the_time_of_its_next_try():
    story = Story("sweep", "paint", places=1)
    story["sweep"]["retry_at"] = T0 + 45
    assert story.tick(act=False) == ["start paint"]
    assert story.tick(act=False) == ["start sweep"]


def test_one_continue_for_one_limit():
    story = Story("sweep")
    story.agent("sweep", "limited")
    over = {"due": {"box1/sweep": True}}
    assert story.tick() == ["set sweep"]  # the limit still lasts
    assert story.tick(**over) == ["continue sweep"]
    story["sweep"]["continued_since"] = story.fleet["box1/sweep"]["state_since"]  # it was sent
    assert story.tick(**over) == []
    story.agent("sweep", "working")
    story.tick()
    story.agent("sweep", "limited")  # the next limit
    assert story.tick(**over) == ["set sweep", "continue sweep"]


def test_a_stopped_run_only_follows():
    story = Story("sweep", "paint")
    story.agent("sweep")
    story.run["stopped"] = True
    assert story.tick() == []
    story.agent("sweep", "done")
    assert story.tick() == ["set sweep"]


def test_a_start_nobody_recorded():
    story = Story("sweep", "paint", "dust", places=3)
    for name in ("sweep", "paint", "dust"):
        story[name].update(status="starting", started_at=T0)
    story.fleet["box1/x"] = {"name": "ibex"}
    seen = {"found": {"sweep": "box1/x"}, "misplaced": {"dust": "box2/y"}}
    assert story.tick(**seen) == ["set sweep", "set dust"]
    assert (story["sweep"]["ref"], story["sweep"]["agent_name"]) == ("box1/x", "ibex")
    assert story.shown == "running starting error"
    assert "box2/y was started for this task" in story["dust"]["error"]
    story.agent("sweep")
    story.fleet["box1/x"] = story.fleet["box1/sweep"]
    story.tick(80)
    assert story.shown.split()[1] == "starting"
    story.tick(20)
    assert story.shown.split()[1] == "pending"


def test_a_start_on_a_machine_that_went_down():
    story = Story("sweep", on="box2")
    story["sweep"].update(status="starting", started_at=T0)
    assert story.tick(1700, stale_hosts=["box2"]) == []
    story.tick(200, stale_hosts=["box2"])
    assert story["sweep"]["error"] == "box2 stayed down during the start"


def test_a_decision_on_an_older_state_is_dropped():
    story = Story("sweep")
    view = {"records": {}, "holds": {"claude": "full"}}
    actions = plan.plan(story.run, view, T0)
    story["sweep"]["status"] = "stopped"  # by another process
    plan.apply(story.run, actions, T0)
    assert story.shown == "stopped"


@pytest.mark.parametrize("status", ["pending", "starting", "held", "running", "limited"])
def test_a_run_ends_with_its_last_live_task(status):
    story = Story("sweep", "paint", "dust")
    for name, ended in (("sweep", "blocked"), ("paint", "error"), ("dust", "error")):
        story[name]["status"] = ended
    assert plan.finished(story.run) and plan.summary(story.run) == {"blocked": 1, "error": 2}
    story["dust"]["status"] = status
    assert not plan.finished(story.run)
