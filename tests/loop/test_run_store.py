"""Paused runs and the run store (DECISIONS "§3.8.5 resume scope in the loop", "§6.5 paused runs across processes",
"§6.5 idempotency across processes", "§6.4 entity store across processes").

Scripted answers are illustrative [I]; they drive the policy branches, not Jev accuracy.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from jevtools.decision import Decision
from jevtools.errors import PendingScopeError
from jevtools.loop import Agent
from jevtools.policy import Outcome
from jevtools.router import Router
from jevtools.wire import DecisionRequest
from tests.loop.support import Workspace, observations_of
from tests.scenario import scripts
from tests.scenario.fixtures import scenario_router


def reply_script(request: DecisionRequest) -> Mapping[str, Any]:
    """R2 without history: a clarify; a free-text reply picks the gmail address (option 2), and once something ran the
    task is done."""
    answers: dict[str, Any] = {**scripts.R2_NO_HISTORY, "*.done_after": 0.9}
    if "reply" in request.questions:
        answers["reply"] = {"option_2": 0.9, "OTHER": 0.05, "CANCEL": 0.05}
    if observations_of(request):
        answers["tool"] = {"DONE": 0.95, "NO_TOOL": 0.05}
    return answers


# -- §3.8.5 resume scope in the loop ---------------------------------------------------------------------------------


class _NoScope:
    """A host router whose ``decide`` and ``resume`` take no ``scope`` keyword (a duck type, the golden ContextLog)."""

    def __init__(self, router: Router) -> None:
        self._router = router
        self.policy, self.catalog, self.context = router.policy, router.catalog, router.context

    def decide(self, messages: Any, *, context: Any = None, mode: str = "turn") -> Decision:
        return self._router.decide(messages, context=context, mode=mode)

    def resume(self, pending: Any, *, selection: str | None = None, reply: str | None = None,
               context: Any = None) -> Decision:  # fmt: skip
        return self._router.resume(pending, selection=selection, reply=reply, context=context)


def test_scope_is_forwarded_only_when_set() -> None:
    ws = Workspace()
    router, _ = scenario_router(reply_script)
    agent = Agent(_NoScope(router), ws.executors())
    first = agent.run(scripts.R2_REQUEST)
    assert first.outcome is Outcome.CLARIFY and first.pending is not None
    pick = next(i for i in first.pending.options if i.startswith("pick:"))
    done = agent.resume(first.pending, selection=pick)
    assert done.outcome is Outcome.DONE and len(ws.sent) == 1


class _Spy(Router):
    def __init__(self, *args: Any, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self.scopes: list[tuple[str, str | None]] = []

    def decide(self, messages: Any, **kw: Any) -> Decision:
        self.scopes.append(("decide", kw.get("scope", "<absent>")))
        return super().decide(messages, **kw)

    def resume(self, pending: Any, **kw: Any) -> Decision:
        self.scopes.append(("resume", kw.get("scope", "<absent>")))
        return super().resume(pending, **kw)


def _spy_router(script: Any) -> _Spy:
    base, backend = scenario_router(script)
    return _Spy(base.catalog, backend=backend, context=base.context)


def test_scope_is_passed_to_every_decide_and_resume_of_the_run() -> None:
    ws = Workspace()
    router = _spy_router(reply_script)
    agent = Agent(router, ws.executors())
    first = agent.run(scripts.R2_REQUEST, scope="alice")
    assert first.outcome is Outcome.CLARIFY and first.pending is not None
    assert first.pending.state.get("scope") == router._scope_tag("alice")
    second = agent.resume(first.pending, reply="the gmail one please", scope="alice")
    assert second.outcome is Outcome.CONFIRM and second.pending is not None
    done = agent.resume(second.pending, selection="ok", scope="alice")
    assert done.outcome is Outcome.DONE and [m["to"] for m in ws.sent] == ["anna.rossi@gmail.com"]
    assert router.scopes and all(scope == "alice" for _, scope in router.scopes)
    assert {kind for kind, _ in router.scopes} == {"decide", "resume"}


def test_without_scope_no_scope_keyword_reaches_the_router() -> None:
    ws = Workspace()
    router = _spy_router(reply_script)
    agent = Agent(router, ws.executors())
    first = agent.run(scripts.R2_REQUEST)
    assert first.pending is not None
    agent.resume(first.pending, reply="the gmail one please")
    assert router.scopes and all(scope == "<absent>" for _, scope in router.scopes)


def test_a_run_paused_under_one_scope_resumes_only_under_it() -> None:
    ws = Workspace()
    router, _ = scenario_router(reply_script)
    agent = Agent(router, ws.executors())
    first = agent.run(scripts.R2_REQUEST, scope="alice")
    assert first.pending is not None
    with pytest.raises(PendingScopeError):
        agent.resume(first.pending, reply="the gmail one please", scope="bob")
    with pytest.raises(PendingScopeError):
        agent.resume(first.pending, reply="the gmail one please")
    second = agent.resume(first.pending, reply="the gmail one please", scope="alice")
    assert second.outcome is Outcome.CONFIRM and ws.sent == []
