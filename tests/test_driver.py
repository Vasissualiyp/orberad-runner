"""The driver over a made-up fleet: starts, caps, recovery, continue and the end of a run."""

from __future__ import annotations

import io
import json
import threading
from dataclasses import replace

import pytest
from orberad.kernel.errors import RateLimited, Refused

from conftest import FakeLimits, booted_like, config_says
from orberad_runner import caps, driver, plan, runs, starts
from orberad_runner.settings import Settings


def statuses(run):
    return [t["status"] for t in run["tasks"]]


def journal(paths, name):
    found = []
    for file in sorted(paths.journal_dir.glob("*.jsonl")):
        lines = [json.loads(line) for line in file.read_text().splitlines()]
        found += [line for line in lines if line["name"] == name]
    return found


def drive(paths, run_id, clock, world, out=None, service=None, **settings):
    # every wait finishes the agents that work, as time passing would
    real_sleep = clock.sleep

    def sleep(seconds):
        for ref in world.refs():
            if world.agents[ref].state == "working":
                world.set(ref, "done", last_output="All good.\nMore.")
        real_sleep(seconds)

    clock.sleep = sleep
    s = Settings(enabled=True, **settings)
    config_says(paths, s)
    try:
        return driver.drive(paths, run_id, service=service, clock=clock, s=s, out=out)
    finally:
        clock.sleep = real_sleep


def test_a_run_from_start_to_finish(paths, clock, world, make_run):
    run = make_run({"id": "a"}, {"id": "b"}, {"id": "c"})
    out = io.StringIO()
    done = drive(paths, run["run_id"], clock, world, out)
    assert statuses(done) == ["done"] * 3 and len(world.specs) == 3
    lines = out.getvalue().splitlines()
    assert lines[-1] == f"run {run['run_id']} finished: 3 done"
    assert sum(" running " in line for line in lines) == 3
    assert done["finished_at"] and runs.load(paths, run["run_id"])["notified"]
    (event,) = journal(paths, "runner.finished")
    assert event["data"] == {"run": run["run_id"], "counts": {"done": 3}}
    (note,) = journal(paths, "notify.request")
    assert note["data"]["kind"] == "runner.finished" and "job" not in note["data"]["text"]
    driver.notify(paths, runs.load(paths, run["run_id"]), clock=clock)
    assert len(journal(paths, "notify.request")) == 1


def test_what_a_start_asks_for(paths, clock, world, make_run, ticker, project):
    run = make_run(
        {"id": "a", "model": "m2", "worktree": True, "refs": {"ticket": "9"}},
        actor="box1/claude-00000000000f",
    )
    ticker(run["run_id"])
    (spec,) = world.specs
    assert (spec.actor.surface, spec.actor.human, spec.actor.agent) == (
        "plugin:runner",
        False,
        "box1/claude-00000000000f",
    )
    assert (spec.origin, spec.model, spec.worktree, spec.host) == ("runner", "m2", "", None)
    assert spec.cwd == str(project)
    assert spec.refs == {"ticket": "9", "runner_run": run["run_id"], "runner_task": "a"}
    token = runs.load(paths, run["run_id"])["tasks"][0]["tokens"][-1]
    assert spec.x == {"runner": {"run": run["run_id"], "task": "a", "token": token}}
    assert len(token) == 32


def test_core_saying_wait_is_not_an_error(paths, clock, world, make_run, ticker):
    run = make_run({"id": "a"}, {"id": "b"})
    world.fail = RateLimited(23)
    after, _ = ticker(run["run_id"])
    a, b = after["tasks"]
    assert (a["status"], a["reason"], a["attempts"]) == ("pending", "start cap: retry in 23 s", 0)
    assert a["retry_at"] == clock.now() + 23 and len(world.specs) == 1 and b["attempts"] == 0
    assert caps._ledger(paths).read()["starts"] == []
    world.fail = None
    clock.advance(22)
    assert statuses(ticker(run["run_id"])[0]) == ["pending", "running"]
    clock.advance(1)
    assert statuses(ticker(run["run_id"])[0]) == ["running", "running"]


def test_a_machine_that_is_down_is_tried_again_and_then_given_up(
    paths, clock, world, make_run, ticker
):
    run = make_run({"id": "a", "host": "box2", "cwd": "/srv/demo"})
    world.hosts["box2"] = "ok"
    world.fail = Refused("host_down", "box2 is down")
    after, _ = ticker(run["run_id"])
    assert (after["tasks"][0]["status"], after["tasks"][0]["reason"]) == ("pending", "box2 is down")
    clock.advance(1799)
    assert statuses(ticker(run["run_id"])[0]) == ["pending"]
    clock.advance(2)
    after, lines = ticker(run["run_id"])
    assert statuses(after) == ["error"] and after["tasks"][0]["error"] == "box2 is down"
    assert lines and "error" in lines[0]


def test_a_machine_known_to_be_down_is_not_asked(
    paths, clock, world, make_run, ticker, monkeypatch
):
    run = make_run({"id": "a", "host": "box2", "cwd": "/srv/demo"})
    monkeypatch.setattr(driver.fleet, "down", lambda host: Refused("host_down", "no"))
    ticker(run["run_id"])
    assert world.specs == [] and not caps._ledger(paths).read().get("starts")


def test_a_refused_start_fails_that_task_only(paths, clock, world, make_run, ticker):
    run = make_run({"id": "a"}, {"id": "b"})

    def once():
        world.fail = None

    world.fail = Refused("bad_request", "not a git repository")
    real = world.start

    def start(spec):
        try:
            return real(spec)
        finally:
            once()

    starts.groups.start = start
    after, _ = ticker(run["run_id"])
    assert statuses(after) == ["error", "running"]
    assert after["tasks"][0]["error"] == "not a git repository"


def test_hourly_cap_over_all_runs(paths, clock, world, make_run, ticker):
    one = make_run({"id": "a"}, {"id": "b"})
    ticker(one["run_id"], starts_per_hour=3, max_running=20)
    two = make_run({"id": "c"}, {"id": "d"})
    after, _ = ticker(two["run_id"], starts_per_hour=3, max_running=20)
    assert statuses(after) == ["running", "held"]
    assert after["tasks"][1]["reason"] == "cap: 3 starts an hour"
    again, lines = ticker(two["run_id"], starts_per_hour=3, max_running=20)
    assert statuses(again) == ["running", "held"] and lines == []
    clock.advance(3601)
    assert statuses(ticker(two["run_id"], starts_per_hour=3, max_running=20)[0]) == [
        "running",
        "running",
    ]


def test_a_start_is_counted_before_it_is_made(paths, clock, world, make_run, ticker):
    seen = []
    world.on_start = lambda: seen.append(len(caps._ledger(paths).read()["starts"]))
    ticker(make_run({"id": "a"}, {"id": "b"})["run_id"])
    assert seen == [1, 2]


def test_running_cap_over_all_runs(paths, clock, world, make_run, ticker):
    one = make_run({"id": "a"}, {"id": "b"})
    ticker(one["run_id"], max_running=2)
    two = make_run({"id": "c"})
    after, _ = ticker(two["run_id"], max_running=2)
    assert after["tasks"][0]["reason"] == "cap: 2 agents running"
    # an agent that has finished frees its place although nobody has looked at its run again
    world.set(world.refs()[0], "done")
    assert statuses(ticker(two["run_id"], max_running=2)[0]) == ["running"]


def test_agents_that_are_gone_free_their_places(paths, clock, world, make_run, ticker):
    ticker(make_run({"id": "a"}, {"id": "b"})["run_id"], max_running=2)
    world.agents.clear()
    two = make_run({"id": "c"})
    assert statuses(ticker(two["run_id"], max_running=2)[0]) == ["held"]
    clock.advance(130)
    assert statuses(ticker(two["run_id"], max_running=2)[0]) == ["running"]


def test_switching_the_runner_off_holds_at_once(paths, clock, world, make_run):
    """The driver keeps the settings it began with; the switch is read from the file each time."""
    run = make_run({"id": "a"}, {"id": "b"}, {"id": "c"})
    began = Settings(enabled=True, continue_after_s=60.0)
    config_says(paths, began)

    def tick():
        return driver.tick(paths, run["run_id"], service=None, clock=clock, s=began)

    world.on_start = lambda: config_says(paths, Settings(enabled=False))
    after = tick()
    assert statuses(after) == ["running", "held", "pending"] and len(world.specs) == 1
    assert after["tasks"][1]["reason"] == plan.OFF_REASON

    world.limit(world.only())
    clock.advance(500)
    after = tick()
    assert statuses(after)[0] == "limited" and after["tasks"][0]["reason"] == plan.OFF_REASON
    rev = tick()["rev"]
    assert tick()["rev"] == rev  # nothing new, nothing written
    assert world.sent == [] and len(world.specs) == 1

    world.on_start = None
    config_says(paths, began)
    world.agents[world.only()] = replace(world.agents[world.only()], kind="other")
    after = tick()
    assert len(world.sent) == 1 and statuses(after)[1:] == ["running", "running"]


def test_lowered_caps_hold_a_driver_that_already_runs(paths, clock, world, make_run):
    run = make_run({"id": "a"}, {"id": "b"})
    began = Settings(enabled=True, max_running=9, starts_per_hour=9)
    config_says(paths, replace(began, starts_per_hour=1))
    after = driver.tick(paths, run["run_id"], service=None, clock=clock, s=began)
    assert after["tasks"][1]["reason"] == "cap: 1 starts an hour"
    config_says(paths, replace(began, max_running=1))
    after = driver.tick(paths, run["run_id"], service=None, clock=clock, s=began)
    assert after["tasks"][1]["reason"] == "cap: 1 agents running" and len(world.specs) == 1


def test_a_config_that_cannot_be_read_turns_the_runner_off(paths, clock, world, make_run):
    run = make_run({"id": "a"})
    s = Settings(enabled=True)
    config_says(paths, s)
    paths.config_file.write_text("[plugins.runner\nenabled = true")
    after = driver.tick(paths, run["run_id"], service=None, clock=clock, s=s)
    assert world.specs == [] and after["tasks"][0]["reason"] == plan.OFF_REASON


def test_stop_during_the_first_start(paths, clock, world, make_run, ticker):
    run = make_run({"id": "a"}, {"id": "b"}, {"id": "c"})
    world.on_start = lambda: runs.stop(paths, run["run_id"], clock.now())
    after, _ = ticker(run["run_id"], max_running=20)
    assert len(world.specs) == 1 and after["stopped"]
    assert statuses(after) == ["running", "stopped", "stopped"]
    world.set(world.only(), "done")
    after, _ = ticker(run["run_id"])
    assert statuses(after) == ["done", "stopped", "stopped"] and len(world.specs) == 1
    assert after["stopped"]


def test_a_crash_between_start_and_save(paths, clock, world, make_run, ticker):
    run = make_run({"id": "a"})

    def die():
        raise KeyboardInterrupt

    world.on_start = die
    with pytest.raises(KeyboardInterrupt):
        ticker(run["run_id"])
    assert statuses(runs.load(paths, run["run_id"])) == ["starting"]
    world.on_start = None
    after, _ = ticker(run["run_id"])
    assert statuses(after) == ["running"] and len(world.specs) == 1
    assert after["tasks"][0]["ref"] == world.only() and after["tasks"][0]["agent_name"] == "otter-1"


def far(clock, make_run, world, **task):
    """A run with one task on box2, whose first start timed out after it had made the agent."""
    run = make_run({"id": "a", "host": "box2", "cwd": "/srv/demo", **task})
    world.hosts["box2"] = "ok"
    world.fail = None

    def late():
        raise Refused("host_down", "box2 did not answer", host="box2", status="timeout")

    world.on_start = late
    return run


def test_a_start_that_timed_out_is_not_made_twice(paths, clock, world, make_run, ticker):
    run = far(clock, make_run, world)
    after, _ = ticker(run["run_id"])
    assert statuses(after) == ["pending"] and len(world.specs) == 1
    assert len(caps._ledger(paths).read()["starts"]) == 1  # it may have been made: it counts
    world.on_start = None
    asked, made = clock.now() - 5, dict(world.agents)
    world.agents.clear()
    world.polled["box2"] = asked  # what is known is older than the start
    clock.advance(30)
    assert statuses(ticker(run["run_id"])[0]) == ["pending"] and len(world.specs) == 1
    world.polled.clear()
    world.agents.update(made)
    after, _ = ticker(run["run_id"])
    assert statuses(after) == ["running"] and len(world.specs) == 1
    assert [after["tasks"][0]["ref"]] == list(made)


def test_an_agent_behind_a_link_on_another_machine_is_not_doubled(
    paths, clock, world, make_run, ticker
):
    run = far(clock, make_run, world)
    ticker(run["run_id"])
    ref = world.only()
    world.set(ref, cwd="/mnt/real/demo")
    clock.advance(30)
    after, _ = ticker(run["run_id"])
    assert statuses(after) == ["error"] and len(world.specs) == 1
    assert after["tasks"][0]["error"].startswith(f"{ref} was started for this task")


def test_a_machine_that_refuses_does_not_use_up_the_hour(paths, clock, world, make_run, ticker):
    run = make_run({"id": "a", "host": "box2", "cwd": "/srv/demo"})
    world.hosts["box2"] = "ok"
    world.fail = Refused("host_down", "no route", host="box2", status="unreachable")
    for _ in range(5):
        ticker(run["run_id"], starts_per_hour=2)
        clock.advance(20)
    assert len(world.specs) == 5 and caps._ledger(paths).read()["starts"] == []


def test_time_held_does_not_count_as_time_down(paths, clock, world, make_run, ticker):
    run = make_run({"id": "a", "host": "box2", "cwd": "/srv/demo"})
    world.hosts["box2"] = "ok"
    world.fail = Refused("host_down", "no route", host="box2", status="unreachable")
    ticker(run["run_id"])
    clock.advance(60)
    busy = FakeLimits(held={"claude": "used up"})
    assert statuses(ticker(run["run_id"], service=busy)[0]) == ["held"]
    clock.advance(4000)
    world.fail = None
    assert statuses(ticker(run["run_id"])[0]) == ["running"]


@pytest.mark.parametrize(
    "cwd, place, there",
    [
        ("/srv/demo", "/srv/demo-wt-ibex", True),
        ("/srv/demo/part", "/srv/demo-wt-ibex", True),
        ("/srv/a-wt-b", "/srv/a-wt-b-wt-c-wt-d", True),
        ("/srv/demo", "/trees/demo/ibex", True),  # with [agents] worktree_root
        ("~/demo", "/far/alice/demo-wt-ibex", True),
        ("/srv/demo", "/srv/demonstration-wt-ibex", False),
        ("/srv/demo", "/trees/other/ibex", False),
    ],
)
def test_where_the_worktree_of_a_task_may_lie(cwd, place, there):
    task = {"spec": {"cwd": cwd, "host": "box2", "worktree": ""}}
    assert starts.same_place(task, {"cwd": place, "worktree": "agent/ibex"}) is there
    assert not starts.same_place(task, {"cwd": place, "worktree": None})


def test_the_token_of_a_task_that_has_its_agent_is_worth_nothing(
    paths, clock, world, make_run, ticker
):
    """Every agent can read the token in the record of another one."""
    run, other = make_run({"id": "a"}), make_run({"id": "a"})
    ticker(run["run_id"])
    ref = world.only()
    copy = f"box1/claude-{9:012x}"
    world.agents[copy] = replace(world.agents[ref], key=copy.partition("/")[2])
    after, _ = ticker(run["run_id"])
    assert after["tasks"][0]["ref"] == ref
    world.set(ref, "dead")
    after, _ = ticker(run["run_id"])
    assert (statuses(after), after["tasks"][0]["ref"]) == (["error"], ref)

    def crashed(stored):
        stored["tasks"][0].update(status="starting", started_at=clock.now(), tokens=["c" * 32])
        return stored

    runs.store(paths, other["run_id"]).update(crashed)  # nor in another run with the same task
    mark = {**world.agents[copy].x["runner"], "run": other["run_id"]}
    world.set(copy, x={"runner": mark})
    assert ticker(other["run_id"])[0]["tasks"][0]["ref"] is None


@pytest.mark.parametrize(
    "forged",
    [
        {"x": {"runner": {"run": "RUN", "task": "a", "token": "0" * 32}}},
        {"x": {"runner": {"run": "RUN", "task": "a"}}},
        {"x": {"runner": "a"}},
        {"state": "dead"},
        {"kind": "codex"},
        {"cwd": "/srv/elsewhere"},
        {"parent": "claude-000000000001"},
    ],
)
def test_a_record_that_does_not_prove_itself_is_not_taken_over(
    paths, clock, world, make_run, ticker, forged
):
    run = make_run({"id": "a"})

    def die():
        raise KeyboardInterrupt

    world.on_start = die
    with pytest.raises(KeyboardInterrupt):
        ticker(run["run_id"])
    world.on_start = None
    ref = world.only()
    if "x" in forged and isinstance(forged["x"]["runner"], dict):
        forged = {"x": {"runner": {**forged["x"]["runner"], "run": run["run_id"]}}}
    world.set(ref, **forged)
    after, _ = ticker(run["run_id"])
    assert statuses(after) == ["starting"] and after["tasks"][0]["ref"] is None
    clock.advance(121)
    assert statuses(ticker(run["run_id"])[0]) == ["pending"]
    after, _ = ticker(run["run_id"])
    assert after["tasks"][0]["ref"] != ref and after["tasks"][0]["attempts"] == 2


def test_an_agent_of_another_task_is_not_taken_over(paths, clock, world, make_run, ticker):
    run = make_run({"id": "a"})
    ticker(run["run_id"])

    def lose(stored):
        task = stored["tasks"][0]
        task.update(ref=None, status="starting")
        stored["tasks"].append({**task, "id": "b", "ref": world.only(), "status": "done"})
        return stored

    runs.store(paths, run["run_id"]).update(lose)
    after, _ = ticker(run["run_id"])
    assert after["tasks"][0]["ref"] is None


def test_continue_uses_the_check_of_core_when_the_reset_is_known(
    paths, clock, world, make_run, ticker
):
    run = make_run({"id": "a"}, actor="unknown")
    ticker(run["run_id"])
    ref = world.only()
    world.limit(ref, reset_at=clock.now() + 50)
    after, lines = ticker(run["run_id"])
    assert statuses(after) == ["limited"] and world.sent == [] and "continue after ↻" in lines[0]
    clock.advance(60)
    ticker(run["run_id"])
    ticker(run["run_id"])
    (sent,) = world.sent
    assert sent[:2] == ("continue_one", ref) and sent[3].agent == "unknown" and not sent[3].human


def test_continue_with_an_unknown_reset_names_the_state_seen(paths, clock, world, make_run, ticker):
    run = make_run({"id": "a"})
    ticker(run["run_id"])
    ref = world.only()
    world.limit(ref)
    ticker(run["run_id"], continue_after_s=100.0)
    assert world.sent == []
    clock.advance(100)
    ticker(run["run_id"], continue_after_s=100.0)
    ((op, to, said, _actor, since),) = world.sent
    assert (op, to, said, since) == ("send", ref, "continue", world.agents[ref].state_since)


def test_a_refused_continue_is_tried_again_six_times_an_hour(
    paths, clock, world, make_run, ticker, monkeypatch
):
    run = make_run({"id": "a"})
    ticker(run["run_id"])
    world.limit(world.only(), reset_at=clock.now() - 1)
    tries = []

    def refuse(ref, *, actor):
        tries.append(ref)
        raise Refused("stale", "the agent has moved on")

    monkeypatch.setattr(starts.route, "continue_one", refuse)
    for _ in range(10):
        after, _lines = ticker(run["run_id"])
        clock.advance(20)
    assert len(tries) == 6
    assert after["tasks"][0]["reason"] == "continue: 6 tries in an hour, waiting"
    assert after["tasks"][0]["continued_since"] is None
    clock.advance(3600)
    ticker(run["run_id"])
    assert len(tries) == 7


def test_a_usage_limit_holds_new_starts(paths, clock, world, make_run, ticker):
    run = make_run({"id": "a"}, {"id": "b", "kind": "codex"})
    service = FakeLimits({"claude": [("five_hour", 95.0, None)]})
    after, lines = ticker(run["run_id"], service=service)
    assert statuses(after) == ["held", "running"] and "claude 5h 95%" in lines[0]
    assert statuses(ticker(run["run_id"])[0]) == ["running", "running"]


def test_one_driver_at_a_time(paths, clock, world, make_run):
    run = make_run({"id": "a"})
    with runs.driving(paths, run["run_id"]) as held:
        assert held and runs.driven(paths, run["run_id"])
        with pytest.raises(Refused) as refused:
            drive(paths, run["run_id"], clock, world)
    assert refused.value.code == "busy" and world.specs == []
    assert not runs.driven(paths, run["run_id"])


def test_a_driver_waits_for_the_single_tick_of_the_server(paths, clock, world, make_run):
    run = make_run({"id": "a"})
    taken, release = threading.Event(), threading.Event()

    def server():
        with runs.driving(paths, run["run_id"], "adopt"):
            taken.set()
            release.wait(30)

    thread = threading.Thread(target=server)
    thread.start()
    assert taken.wait(30)
    threading.Timer(2.0, release.set).start()
    assert statuses(drive(paths, run["run_id"], clock, world)) == ["done"]
    thread.join()


def test_a_new_driver_goes_on_where_the_last_one_was(paths, clock, world, make_run, ticker):
    run = make_run({"id": "a"}, {"id": "b"}, top="max_parallel = 1")
    ticker(run["run_id"])
    done = drive(paths, run["run_id"], clock, world)
    assert statuses(done) == ["done", "done"] and len(world.specs) == 2


def test_the_worker_drives_only_what_nobody_drives(paths, clock, world, make_run, monkeypatch):
    one, two = make_run({"id": "a"}), make_run({"id": "b"})
    booted, stop = booted_like(paths, clock), threading.Event()
    s = Settings(enabled=True)
    config_says(paths, s)
    with runs.driving(paths, one["run_id"]):
        driver.adopt_once(booted, s, stop)
    assert statuses(runs.load(paths, one["run_id"])) == ["pending"]
    assert statuses(runs.load(paths, two["run_id"])) == ["running"]


@pytest.mark.parametrize("settings", [{}, {"enabled": True, "adopt": False}])
def test_the_worker_does_nothing_when_off(paths, clock, world, make_run, settings):
    run = make_run({"id": "a"})
    driver.adopt_once(booted_like(paths, clock), Settings(**settings), threading.Event())
    assert world.specs == [] and statuses(runs.load(paths, run["run_id"])) == ["pending"]


def test_the_worker_tells_once_the_server_listens(paths, clock, world, make_run, monkeypatch):
    run = make_run({"id": "a"})
    ticks = [0.0]
    monkeypatch.setattr(driver.time, "monotonic", lambda: ticks[0])
    monkeypatch.setattr(driver, "_first_pass", [])
    booted, s = booted_like(paths, clock), Settings(enabled=True)
    config_says(paths, s)
    driver.adopt_once(booted, s, threading.Event())
    world.set(world.only(), "done")
    driver.adopt_once(booted, s, threading.Event())
    assert statuses(runs.load(paths, run["run_id"])) == ["done"]
    assert journal(paths, "notify.request") == []
    ticks[0] = 11.0
    driver.adopt_once(booted, s, threading.Event())
    driver.adopt_once(booted, s, threading.Event())
    assert len(journal(paths, "notify.request")) == 1


def test_a_driver_that_just_ended_the_run_is_not_repeated(
    paths, clock, world, make_run, monkeypatch
):
    run = make_run({"id": "a"})
    s = Settings(enabled=True)
    config_says(paths, s)
    monkeypatch.setattr(driver, "LISTENING_AFTER_S", 0.0)
    before = runs.all_runs

    def listed(where):  # the run ends between the list and the lock
        found = before(where)
        monkeypatch.setattr(runs, "all_runs", before)
        drive(paths, run["run_id"], clock, world)
        return found

    monkeypatch.setattr(runs, "all_runs", listed)
    driver.adopt_once(booted_like(paths, clock), s, threading.Event())
    assert len(world.specs) == 1 and len(journal(paths, "notify.request")) == 1
