"""An Agent serving several requesters resumes a run only for the requester that raised it (I11, spec §6.5).

``Agent.resume`` replayed a finished resume, and popped a paused run, before the router's scope check ran: another
requester holding a leaked or guessed id got the owner's whole ``LoopResult`` back, or cost the owner the paused
run's state, and a never-issued id raised a bare ``KeyError`` (DECISIONS "§6.5 an Agent resumes a run only for its
requester"). Scripted answers are illustrative [I]; they test plumbing and policy, not Jev accuracy.
"""

from __future__ import annotations

from typing import Any

import pytest

from jevtools.context import Context
from jevtools.errors import UnknownPendingError
from jevtools.loop import Agent, LoopResult
from jevtools.policy import Outcome
from tests.loop.support import INVOICE_TEXT, r6_agent, r6_messages, r6_script
from tests.scenario.fixtures import scenario_context

OWNER = scenario_context()
STRANGER = OWNER.model_copy(update={"user": {**OWNER.user, "name": "Mallory", "email": "mallory@evil.example"}})


def _refusal(agent: Agent, pending: Any, context: Context | None) -> tuple[type[BaseException], str, Any]:
    with pytest.raises(UnknownPendingError) as raised:
        agent.resume(pending, selection="ok", context=context)
    return type(raised.value), str(raised.value), raised.value.pending_id


def _shape(result: LoopResult) -> tuple[Any, ...]:
    return (result.outcome, len(result.steps), [o.tool for o in result.observations], result.usage.rounds,
            result.usage.executions, result.notes)  # fmt: skip


def test_a_finished_resume_is_replayed_only_for_its_requester() -> None:
    assert OWNER.requester_sha256 != STRANGER.requester_sha256
    agent, _, _, ws = r6_agent(r6_script())
    first = agent.run(r6_messages(), context=OWNER)
    assert first.pending is not None
    pid = first.pending.pending_id
    done = agent.resume(first.pending, selection="ok", context=OWNER)
    assert done.outcome is Outcome.DONE
    assert any(d.call is not None and INVOICE_TEXT in str(d.call.arguments.get("body")) for d in done.decisions)
    never = "x" * len(pid)
    unknown = _refusal(agent, never, STRANGER)
    assert unknown == (UnknownPendingError, f"unknown pending id (a {len(pid)}-character id)", None)
    # the stranger learns nothing the never-issued id does not tell, by str id or by handle
    assert _refusal(agent, pid, STRANGER) == unknown
    assert _refusal(agent, first.pending, STRANGER) == unknown
    # the owner still replays it, with or without a context, and nothing ran twice
    for context in (OWNER, None):
        replay = agent.resume(pid, selection="ok", context=context)
        assert replay.decisions == done.decisions and f"replayed resume of {pid}" in replay.notes
    assert len(ws.sent) == 1


def test_another_requesters_resume_leaves_the_paused_run_alone() -> None:
    agent, _, _, _ = r6_agent(r6_script())
    first = agent.run(r6_messages(), context=OWNER)
    assert first.pending is not None
    clean_agent, _, _, _ = r6_agent(r6_script())
    clean_first = clean_agent.run(r6_messages(), context=OWNER)
    assert clean_first.pending is not None
    clean = clean_agent.resume(clean_first.pending, selection="ok", context=OWNER)

    pid = first.pending.pending_id
    never = _refusal(agent, "y" * len(pid), STRANGER)
    assert _refusal(agent, pid, STRANGER) == never  # a live card of another requester is no oracle either
    assert _refusal(agent, first.pending, STRANGER) == never
    done = agent.resume(first.pending, selection="ok", context=OWNER)
    assert _shape(done) == _shape(clean)
    assert [o.tool for o in done.observations] == ["read_file", "send_email"]
    assert (len(done.steps), done.usage.rounds) == (3, 2)
    assert not any("without its paused run" in note for note in done.notes)


async def test_another_requesters_aresume_leaves_the_paused_run_alone() -> None:
    agent, _, _, ws = r6_agent(r6_script())
    first = await agent.arun(r6_messages(), context=OWNER)
    assert first.pending is not None
    with pytest.raises(UnknownPendingError):
        await agent.aresume(first.pending.pending_id, selection="ok", context=STRANGER)
    assert ws.sent == []
    done = await agent.aresume(first.pending.pending_id, selection="ok", context=OWNER)
    assert done.outcome is Outcome.DONE and done.usage.rounds == 2 and len(ws.sent) == 1
    with pytest.raises(UnknownPendingError):
        await agent.aresume(first.pending.pending_id, selection="ok", context=STRANGER)


def test_a_never_issued_id_is_refused_as_the_router_refuses_it() -> None:
    agent, router, _, _ = r6_agent(r6_script())
    with pytest.raises(UnknownPendingError) as by_agent:
        agent.resume("pnd_never_issued_0000", selection="ok")
    with pytest.raises(UnknownPendingError) as by_router:
        router.resume("pnd_never_issued_0000", selection="ok")
    assert str(by_agent.value) == str(by_router.value) and isinstance(by_agent.value, KeyError)
