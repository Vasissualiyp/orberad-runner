"""What the source never does: force a send, answer a prompt, end an agent, or take the home of
the account."""

from __future__ import annotations

import ast

from conftest import TREE

SOURCES = sorted((TREE / "src" / "orberad_runner").glob("*.py"))
NEVER_CALLED = {"answer", "kill", "delete", "revive", "expanduser", "home", "peek"}


def nodes():
    for path in SOURCES:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            yield path.name, node


def test_nothing_is_forced_answered_or_ended():
    assert len(SOURCES) > 8
    for name, node in nodes():
        if isinstance(node, ast.Call):
            called = getattr(node.func, "attr", getattr(node.func, "id", ""))
            assert called not in NEVER_CALLED, f"{name}: {called}"
            assert not [k for k in node.keywords if k.arg in ("force", "human")] or all(
                isinstance(k.value, ast.Constant) and k.value.value is False
                for k in node.keywords
                if k.arg in ("force", "human")
            ), name


def test_only_the_route_to_an_agent_sends_continue():
    sends = [
        (name, node.func.attr, [a.value for a in node.args if isinstance(a, ast.Constant)])
        for name, node in nodes()
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and getattr(node.func.value, "id", "") == "route"
    ]
    assert sends == [("starts.py", "continue_one", []), ("starts.py", "send", ["continue"])]


def test_no_route_is_added():
    assert all("core.routes" not in path.read_text() for path in SOURCES)
