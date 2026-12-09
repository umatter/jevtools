"""An Agent serving several requesters resumes a run only for the requester that raised it (I11, spec §6.5).

``Agent.resume`` replayed a finished resume, and popped a paused run, before the router's scope check ran: another
requester holding a leaked or guessed id got the owner's whole ``LoopResult`` back, or cost the owner the paused
run's state, and a never-issued id raised a bare ``KeyError`` (DECISIONS "§6.5 an Agent resumes a run only for its
requester"). Scripted answers are illustrative [I]; they test plumbing and policy, not Jev accuracy.
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest

from jevtools.context import Context
from jevtools.errors import UnknownPendingError
from jevtools.loop import Agent, LoopResult
from jevtools.policy import Outcome
from tests.loop.support import INVOICE_TEXT, Workspace, r6_agent, r6_messages, r6_script
from tests.scenario.fixtures import scenario_context, scenario_router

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


def _signal_waits(agent: Agent) -> threading.Event:
    """An event set when a flow of ``agent`` finds a claim taken and is about to wait on it."""
    waiting = threading.Event()
    claim = agent._claim

    def spy(name: str) -> Any:
        held, mine = claim(name)
        if not mine:
            waiting.set()
        return held, mine

    agent._claim = spy  # type: ignore[method-assign]
    return waiting


def test_a_strangers_resume_waiting_on_the_owners_claim_is_refused_not_replayed() -> None:
    """Review of op2/integrate: the requester check ran once, before the ``resume:<id>`` claim, and an Agent that did
    not pause the run (a second Agent over the router, which rebuilds it from its handle) records the owner only when
    the owner's resume finishes. A stranger's resume arriving while the owner's runs passed the check, waited on the
    claim, then got the owner's result as a replay (the e-mail body with the invoice text). The check runs again once
    the claim is held."""
    ws = Workspace()
    router, _ = scenario_router(r6_script(), context=OWNER)
    first = Agent(router, ws.executors()).run(r6_messages(), context=OWNER)
    assert first.pending is not None
    pid = first.pending.pending_id
    entered, release = threading.Event(), threading.Event()
    executors = ws.executors()
    send = executors["send_email"]

    def slow_send(**kw: Any) -> Any:
        entered.set()
        release.wait(10)
        return send(**kw)

    executors["send_email"] = slow_send
    agent = Agent(router, executors)  # holds no paused run of pid
    waiting = _signal_waits(agent)
    out: dict[str, Any] = {}

    def resume(who: str, context: Context) -> None:
        try:
            out[who] = agent.resume(pid, selection="ok", context=context)
        except Exception as exc:  # noqa: BLE001 - the test inspects it
            out[who] = exc

    owner = threading.Thread(target=resume, args=("owner", OWNER))
    owner.start()
    assert entered.wait(10)
    stranger = threading.Thread(target=resume, args=("stranger", STRANGER))
    stranger.start()
    assert waiting.wait(10)  # the stranger passed the first check and waits on the owner's claim
    release.set()
    owner.join(10)
    stranger.join(10)
    assert isinstance(out["owner"], LoopResult) and out["owner"].outcome is Outcome.DONE
    refused = out["stranger"]
    assert type(refused) is UnknownPendingError, refused
    assert (str(refused), refused.pending_id) == (str(UnknownPendingError.for_id(pid)), None)
    assert len(ws.sent) == 1


async def test_a_strangers_aresume_gathered_with_the_owners_on_another_agent_is_refused() -> None:
    """The same window through a shared run store: Agent ``a`` paused the run, Agent ``b`` resumes it for the owner
    (``b`` never paused it, so it recorded no owner) while a stranger's ``aresume`` under the same scope waits on the
    claim."""
    from jevtools.runs import InMemoryRunStore

    store = InMemoryRunStore()
    _, router, _, ws = r6_agent(r6_script())
    a = Agent(router, ws.executors(), runs=store)
    first = a.run(r6_messages(), context=OWNER, scope="alice")
    assert first.pending is not None
    pid = first.pending.pending_id
    entered, release = asyncio.Event(), asyncio.Event()
    executors = dict(ws.executors())
    send = executors["send_email"]

    async def slow_send(**kw: Any) -> Any:
        entered.set()
        await release.wait()
        return send(**kw)

    executors["send_email"] = slow_send
    b = Agent(router, executors, runs=store)
    waiting = _signal_waits(b)
    owner = asyncio.ensure_future(b.aresume(first.pending, selection="ok", context=OWNER, scope="alice"))
    await asyncio.wait_for(entered.wait(), 10)
    stranger = asyncio.ensure_future(b.aresume(pid, selection="ok", context=STRANGER, scope="alice"))
    for _ in range(1000):
        if waiting.is_set():
            break
        await asyncio.sleep(0.001)
    assert waiting.is_set()
    release.set()
    done = await owner
    with pytest.raises(UnknownPendingError) as refused:
        await stranger
    assert done.outcome is Outcome.DONE and len(ws.sent) == 1
    assert (str(refused.value), refused.value.pending_id) == (str(UnknownPendingError.for_id(pid)), None)


def test_a_durable_agent_refuses_another_requester_as_it_refuses_an_id_never_issued() -> None:
    """Review of op2/integrate: with a durable store the requester refusal said ``unknown pending id (…)`` while an id
    never issued got the durable store's ``no paused run (…) for this requester and scope``, so a stranger could tell
    which ids the Agent issued. Both now give the durable message."""
    from tests.loop.run_store_support import SealedRunStore
    from tests.loop.test_run_store import ID

    ws = Workspace()
    router, _ = scenario_router(r6_script(), context=OWNER, id_key=ID)
    agent = Agent(router, ws.executors(), runs=SealedRunStore())
    first = agent.run(r6_messages(), context=OWNER, scope="alice")
    assert first.pending is not None
    pid = first.pending.pending_id

    def refusal(pending: Any, scope: str) -> tuple[str, Any]:
        with pytest.raises(UnknownPendingError) as raised:
            agent.resume(pending, selection="ok", context=STRANGER, scope=scope)
        assert type(raised.value) is UnknownPendingError
        return str(raised.value), raised.value.pending_id

    never = "x" * len(pid)
    for scope in ("mallory", "alice"):
        assert refusal(pid, scope) == refusal(never, scope)
        assert refusal(pid, scope)[0].startswith(f"no paused run ({len(pid)}-character id)")
    assert agent.resume(first.pending, selection="ok", context=OWNER, scope="alice").outcome is Outcome.DONE
    assert refusal(pid, "mallory") == refusal(never, "mallory") == refusal(pid, "alice")
    assert len(ws.sent) == 1
