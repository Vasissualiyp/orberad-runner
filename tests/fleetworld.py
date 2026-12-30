"""A made-up fleet in memory: stands in for groups.start, route and fleet.host_data."""

from __future__ import annotations

import itertools
from dataclasses import replace
from types import SimpleNamespace

from agentctl_core.kernel.clock import iso
from agentctl_core.model.types import Agent, Limit


class FakeWorld:
    def __init__(self, clock):
        self.clock = clock
        self.agents: dict[str, Agent] = {}
        self.specs: list = []
        self.sent: list = []
        self.hosts = {"box1": "local"}  # name -> status of its data
        self.polled: dict[str, float] = {}  # name -> when it was last asked, if not now
        self.on_start = None  # called inside a start, after the agent exists
        self.fail = None  # an exception that the next starts raise
        self._keys = itertools.count(1)

    def start(self, spec):
        self.specs.append(spec)
        if self.fail is not None:
            raise self.fail
        number = next(self._keys)
        host = spec.host or "box1"
        cwd = f"{spec.cwd}-wt-{number}" if spec.worktree is not None else spec.cwd
        refs = dict(spec.refs)
        if spec.worktree is not None:
            refs["worktree"] = f"agent/{number}"
        agent = Agent(
            tools=spec.tools, key=f"{spec.kind}-{number:012x}", host=host, kind=spec.kind, cwd=cwd,
            state="working", state_since=iso(self.clock.now()), name=f"otter-{number}",
            refs=refs, x=dict(spec.x), spawned_by=spec.actor.agent,
        )  # fmt: skip
        self.agents[f"{host}/{agent.key}"] = agent
        if self.on_start:
            self.on_start()
        return SimpleNamespace(agent=agent, join_error=None)

    def set(self, ref, state=None, **fields):
        if state:
            fields |= {"state": state, "state_since": iso(self.clock.now())}
        self.agents[ref] = replace(self.agents[ref], **fields)

    def limit(self, ref, reset_at=None):
        self.set(ref, "limited", limit=Limit(text="limit", reset_at=reset_at))

    def only(self):
        (ref,) = self.agents
        return ref

    def refs(self):
        return list(self.agents)

    def send(self, ref, text, *, actor, expect_since=None, **more):
        assert not more, more
        self.sent.append(("send", ref, text, actor, expect_since))

    def continue_one(self, ref, *, actor):
        self.sent.append(("continue_one", ref, "continue", actor, None))

    def host_data(self):
        now = self.clock.now()
        return tuple(
            SimpleNamespace(
                conf=SimpleNamespace(name=name),
                status=status,
                polled_at=self.polled.get(name, now),
                records=tuple(a for a in self.agents.values() if a.host == name),
            )
            for name, status in self.hosts.items()
        )
