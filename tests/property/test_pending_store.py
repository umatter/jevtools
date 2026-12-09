"""Property tests of the pending store (docs/SPEC.md §7.2.4; DECISIONS "§7.2.4 consumed pending cards", "§7.2.4 late
twins", "§7.2.4 length of a card's key record", "§7.2.4 pending cards across processes", "§7.2.4 a str id is checked
before it is claimed", "§6.5 an Agent resumes a run only for its requester").

The §13 R2 router never gives two conversations one ``pending_id`` (the conversation enters the id), so the serve
properties in ``test_proxy.py`` cannot reach the twins that share a ``pending_id`` across conversations. These drive
``adapters.pending`` directly, with ``pending_id``s drawn from a small pool so that they collide: asks that return at
once, asks still deciding (``ask_mark`` taken, ``remember`` later) and replies by prefix or by ``pending_id``, under the
store's lock as ``decide_turn`` runs them. The last property drives a :class:`~jevtools.loop.Agent` over the §13 R6
router, whose resumes of its own runs never reach a router's refusal.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import cache
from typing import Any

from hypothesis import event, given, note, settings
from hypothesis import strategies as st

from jevtools.adapters import pending as P
from jevtools.decision import PENDING_TTL, Pending, ToolCall

SCOPE = "me"


@dataclass
class _Decision:
    """What :func:`remember` reads of a decision: its pending handle and the assistant message the client echoes."""

    pending: Pending
    text: str

    def to_openai_message(self) -> dict[str, Any]:
        return {"role": "assistant", "content": self.text}


def _conversation(c: int) -> list[dict[str, Any]]:
    return [{"role": "user", "content": f"conversation {c}"}]


def _live(store: P.InMemoryPendingStore) -> dict[str, Pending]:
    """The cards the store holds (consumption marks left out), by ``decision_id`` (one per ask)."""
    return {p.decision_id: p for p, _ in store._items.values() if P.CONSUMED_STATE not in p.state}


class _Classes:
    """Union-find over the asks: a stored card joins the cards it replaces at its two keys (the same text in the same
    conversation, or the same ``pending_id``), which are its twins."""

    def __init__(self) -> None:
        self.parent: dict[str, str] = {}

    def find(self, x: str) -> str:
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: str, b: str) -> None:
        self.parent[self.find(a)] = self.find(b)


step = st.one_of(
    st.tuples(st.sampled_from(["ask", "slow"]), st.integers(0, 2), st.integers(0, 1), st.integers(0, 3)),
    st.tuples(st.just("land"), st.just(0), st.just(0), st.just(0)),
    st.tuples(st.sampled_from(["prefix", "pending_id"]), st.integers(0, 2), st.integers(0, 1), st.integers(0, 3)),
)


@settings(max_examples=5 * settings.default.max_examples)  # type: ignore[union-attr]  # cheap: no router, no app
@given(st.lists(step, min_size=1, max_size=16))
def test_a_reply_consumes_the_twins_of_its_card_and_no_record_grows(events: list[tuple[str, int, int, int]]) -> None:
    """Three conversations, two card texts and four ``pending_id``s, so that cards of different conversations share
    a ``pending_id`` (the reviewers' growth and late-twin patterns). After every step:

    - no card's record of store keys exceeds four (``MAX_LINKS`` links besides its own two keys), whatever the
      number of asks (before the fix it grew by one key per ask in a chain of ``pending_id`` takeovers);
    - a reply that resumes a card leaves no card of its twin class in the store (twins: a card and the cards it
      replaced at one of its keys, transitively), so the call runs once per class;
    - an ask still deciding when a reply consumed a card of its conversation, or a card with its ``pending_id``,
      stores nothing (a late twin, of either kind), and every other ask stores its card.
    """
    store = P.InMemoryPendingStore()
    classes = _Classes()
    consumed: list[tuple[int, str]] = []  # (conversation, pending_id) of every card a reply consumed, in order
    flying: list[tuple[str, int, int, int, P.AskMark, int]] = []
    asks = drops = late = 0

    def remember(card: str, c: int, t: int, p: int, mark: P.AskMark, since: int | None) -> None:
        nonlocal drops, late
        decision = _Decision(Pending.new(pending_id=f"pnd_{p}", decision_id=card, ballot_sha256="0" * 64), f"text {t}")
        own = [P.pending_key(f"pnd_{p}", SCOPE), P.prefix_key([*_conversation(c), decision.to_openai_message()], SCOPE)]
        replaced = [h.decision_id for k in own if (h := store.get(k)) is not None and P.CONSUMED_STATE not in h.state]
        before = set(_live(store))
        keys = P.remember(store, _conversation(c), decision, scope=SCOPE, mark=mark)
        twin_consumed = since is not None and any(cc == c or pid == f"pnd_{p}" for cc, pid in consumed[since:])
        note(f"{card}: c{c} t{t} pnd_{p} -> {'stored' if keys else 'not stored'} (replaces {replaced})")
        assert bool(keys) is not twin_consumed
        if not keys:
            late += 1
            return
        for other in replaced:
            classes.union(card, other)
        drops += len(before - set(_live(store)) - set(replaced))

    for i, (kind, c, t, p) in enumerate(events):
        if kind == "ask":
            remember(f"dec_{i}", c, t, p, P.ask_mark(store, _conversation(c), SCOPE), None)
            asks += 1
        elif kind == "slow":
            flying.append((f"dec_{i}", c, t, p, P.ask_mark(store, _conversation(c), SCOPE), len(consumed)))
        elif kind == "land":
            if flying:
                card, fc, ft, fp, mark, since = flying.pop(0)
                remember(card, fc, ft, fp, mark, since)
                asks += 1
        else:
            messages = [*_conversation(c), {"role": "assistant", "content": f"text {t}"},
                        {"role": "user", "content": "yes"}]  # fmt: skip
            before = _live(store)
            with P._claim_lock(store):
                match = P.match_pending(store, messages, pending_id=f"pnd_{p}" if kind == "pending_id" else None,
                                        scope=SCOPE)  # fmt: skip
                resumed = match is not None and P._claim(store, match)
            after = _live(store)
            for gone in before.keys() - after.keys():
                consumed.append((_conversation_of(before[gone]), before[gone].pending_id))
            if resumed:
                assert match is not None
                root = classes.find(match.pending.decision_id)
                left = [card for card in after if classes.find(card) == root]
                note(f"reply {kind} c{c} t{t} pnd_{p} resumed {match.pending.decision_id}; twins left: {left}")
                assert not left, left
        for held, _ in store._items.values():
            assert len(held.state.get(P.KEYS_STATE, ())) <= 2 + P.MAX_LINKS, held.state
    event(f"late twins not stored: {min(late, 3)}")
    event(f"cards dropped past MAX_LINKS: {min(drops, 3)}")


def _conversation_of(card: Pending) -> int:
    """The conversation a stored card answered, from its recorded :func:`asked_key`."""
    return next(c for c in range(3) if card.state[P.ASKED_STATE] == P.asked_key(_conversation(c), SCOPE))


# --------------------------------------------------------------------------------------------------------------------
# Cards across processes (DECISIONS "§7.2.4 pending cards across processes")
# --------------------------------------------------------------------------------------------------------------------

KEY = b"k" * 32
"""The ``id_key`` every worker sharing the store holds."""


def _call(n: int) -> ToolCall:
    return ToolCall.build("send_email", {"to": f"person{n}@example.com"}, trace_id=f"trc_{n}")


STORE_SKEW = 400
"""The most (seconds) a step's store reads are off: marks expire by the reading worker's clock, so the guarantee holds
while two workers' clocks agree within ``PENDING_TTL`` less the turn's duration (2 x 400 s < 15 min)."""

worker_step = st.one_of(
    st.tuples(st.sampled_from(["ask", "slow"]), st.integers(0, 2), st.integers(0, 3), st.integers(0, 1),
              st.integers(-3600, 3600), st.integers(-STORE_SKEW, STORE_SKEW)),
    st.tuples(st.just("land"), st.just(0), st.just(0), st.just(0), st.integers(-3600, 3600),
              st.integers(-STORE_SKEW, STORE_SKEW)),
    st.tuples(st.sampled_from(["prefix", "pending_id"]), st.integers(0, 2), st.integers(0, 3), st.integers(0, 1),
              st.integers(-3600, 3600), st.integers(-STORE_SKEW, STORE_SKEW)),
)  # fmt: skip
"""``(kind, conversation, pending_id, call, stamp offset, store clock offset)``: each step runs on a worker whose
turn stamps are off by the first offset (seconds; the order of consumptions and turns must not depend on them at all)
and whose store reads, and the expiry of what it writes, are off by the second."""


@settings(max_examples=5 * settings.default.max_examples)  # type: ignore[union-attr]  # cheap: no router, no app
@given(st.lists(worker_step, min_size=1, max_size=16))
def test_a_reply_consumes_every_card_of_its_call_and_late_twins_are_caught_while_the_clocks_agree(
    events: list[tuple[str, int, int, int, int, int]],
) -> None:
    """Three conversations, four ``pending_id``s and two calls, each step on a worker whose turn stamps are up to an
    hour off and whose store clock is up to ``STORE_SKEW`` off (the sixth review: "whatever the clocks" overclaimed,
    since marks expire by the reader's clock). After every step:

    - a reply that resumes a card leaves no card of its call in the store (cards of one call are linked by the call
      key, whichever conversation or worker raised them), so the call runs once per answer;
    - an ask still deciding when a reply consumed a card of its conversation, with its ``pending_id`` or of its call
      stores nothing, and every other ask stores its card, however far the stamps disagree (the store numbers
      consumptions and the start of turns from a counter that never expires) and while the store clocks agree within
      ``PENDING_TTL``.
    """
    skew = [0]
    store = P.InMemoryPendingStore(clock=lambda: datetime.now(timezone.utc) + timedelta(seconds=skew[0]))
    consumed: list[tuple[int, str, int]] = []  # (conversation, pending_id, call) of every consumed card, in order
    flying: list[tuple[str, int, int, int, P.AskMark, int, int, int]] = []
    clock = P._stamp
    late = 0

    def skewed(offset: int) -> Any:
        return lambda: clock() + timedelta(seconds=offset)

    def remember(card: str, c: int, p: int, k: int, mark: P.AskMark, since: int | None) -> None:
        nonlocal late
        handle = Pending.new(pending_id=f"pnd_{p}", decision_id=card, ballot_sha256="0" * 64, call=_call(k))
        decision = _Decision(handle, f"text {k}")
        keys = P.remember(store, _conversation(c), decision, scope=SCOPE, mark=mark, id_key=KEY)
        twin = since is not None and any(cc == c or pid == f"pnd_{p}" or kk == k for cc, pid, kk in consumed[since:])
        note(f"{card}: c{c} pnd_{p} call {k} -> {'stored' if keys else 'not stored'}")
        assert bool(keys) is not twin
        late += not keys

    try:
        for i, (kind, c, p, k, offset, store_offset) in enumerate(events):
            P._stamp = skewed(offset)  # type: ignore[assignment]  # this step's worker clock
            skew[0] = store_offset
            if kind == "ask":
                remember(f"dec_{i}", c, p, k, P.ask_mark(store, _conversation(c), SCOPE), None)
            elif kind == "slow":
                mark = P.ask_mark(store, _conversation(c), SCOPE)
                flying.append((f"dec_{i}", c, p, k, mark, len(consumed), offset, store_offset))
            elif kind == "land":
                if flying:
                    card, fc, fp, fk, mark, since, at, store_at = flying.pop(0)
                    P._stamp = skewed(at)  # type: ignore[assignment]  # it lands on the worker that asked
                    skew[0] = store_at
                    remember(card, fc, fp, fk, mark, since)
            else:
                messages = [*_conversation(c), {"role": "assistant", "content": f"text {k}"},
                            {"role": "user", "content": "yes"}]  # fmt: skip
                before = _live(store)
                with P._claim_lock(store):
                    match = P.match_pending(store, messages, pending_id=f"pnd_{p}" if kind == "pending_id" else None,
                                            scope=SCOPE)  # fmt: skip
                    resumed = match is not None and P._claim(store, match)
                after = _live(store)
                for gone in before.keys() - after.keys():
                    held = before[gone]
                    assert held.call is not None
                    consumed.append((_conversation_of(held), held.pending_id, int(held.call.arguments["to"][6])))
                if resumed:
                    assert match is not None and match.pending.call is not None
                    left = [card for card in after.values() if card.call == match.pending.call]
                    note(f"reply {kind} c{c} pnd_{p} resumed {match.pending.decision_id}; its call left: {left}")
                    assert not left, left
    finally:
        P._stamp = clock  # type: ignore[assignment]
    event(f"late twins not stored: {min(late, 3)}")


mark_or_card = st.tuples(st.booleans(), st.integers(0, 20), st.integers(0, 600))
"""``(mark, key, seconds the clock moves first)``."""


@given(st.integers(1, 6), st.lists(mark_or_card, min_size=1, max_size=40))
def test_eviction_never_drops_a_young_mark_nor_a_card_within_the_bound(
    max_entries: int, puts: list[tuple[bool, int, int]]
) -> None:
    """Whatever the order of puts and however small ``max_entries``: every mark put less than ``PENDING_TTL`` ago is
    still held, the store holds at most ``max_entries`` cards, and the ``max_entries`` cards put last that have not
    expired are all held. Marks do not count against the bound (the sixth review: once marks alone exceeded it,
    every put evicted every other card, so no card could be resumed)."""
    now = [datetime.now(timezone.utc)]
    ttl = timedelta(minutes=5)
    store = P.InMemoryPendingStore(max_entries=max_entries, ttl=ttl, clock=lambda: now[0])
    marks: dict[str, datetime] = {}
    cards: dict[str, datetime] = {}  # in put order (a card put again moves to the end)
    for is_mark, key, wait in puts:
        now[0] += timedelta(seconds=wait)
        name = f"{'m' if is_mark else 'c'}{key}"
        state = {P.CONSUMED_STATE: "t"} if is_mark else {}
        store.put(name, Pending.new(pending_id=name, decision_id=name, ballot_sha256="0" * 64, created_at=now[0],
                                    state=state))  # fmt: skip
        if is_mark:
            marks[name] = now[0]
        else:
            cards.pop(name, None)
            cards[name] = now[0]
        young = [m for m, at in marks.items() if now[0] - at < PENDING_TTL]
        missing = [m for m in young if m not in store]
        assert not missing, missing
        recent = [c for c, at in list(cards.items())[-max_entries:] if now[0] - at < ttl]
        evicted = [c for c in recent if c not in store]
        assert not evicted, evicted
        assert len(store) <= max_entries


# --------------------------------------------------------------------------------------------------------------------
# A str id is checked before it is claimed (DECISIONS "§7.2.4 a str id is checked before it is claimed")
# --------------------------------------------------------------------------------------------------------------------


class _Writes(P.InMemoryPendingStore):
    """An in-memory store that records every key written or deleted while ``recording``."""

    def __init__(self) -> None:
        super().__init__()
        self.recording = False
        self.writes: list[str] = []

    def put(self, key: str, pending: Pending) -> None:
        if self.recording:
            self.writes.append(key)
        super().put(key, pending)

    def delete(self, key: str) -> None:
        if self.recording:
            self.writes.append(key)
        super().delete(key)


FOREIGN = {
    "profile": ({"name": "Mallory", "home_city": "Bern"}, None),
    "principal": (None, "principal:mallory"),
    "both": ({"name": "Mallory", "home_city": "Bern"}, "principal:mallory"),
}
"""How the requester probing the id differs from the card's: another user profile, another principal (a router scope,
as ``jevtools serve`` passes it), or both."""


@settings(max_examples=max(5, settings.default.max_examples // 3))  # type: ignore[union-attr]  # two routers each
@given(
    st.sampled_from(["live", "spent", "resuming"]),
    st.booleans(),
    st.sampled_from(sorted(FOREIGN)),
    st.sampled_from(["b", "a"]),
    st.sampled_from(["selection", "reply"]),
    st.booleans(),
)
def test_a_str_id_of_another_requesters_card_is_refused_as_unknown_and_writes_nothing(
    state: str, stored: bool, foreign: str, on: str, answer: str, is_async: bool
) -> None:
    """Requester X's card d (raised on worker A; ``stored``: through ``decide_turn``, so X's adapter holds it under X's
    scope too) is live, spent (a free-text "yes" brought it back) or being resumed by X. Another requester resumes d by
    its str id on a router that does not hold it (worker B, or A once A spent d), synchronously or not, by a click or
    a reply. Whatever the combination, the refusal is the one an id never issued gets (``UnknownPendingError``, its
    message, no ``pending_id``), nothing is written to the store or to the resuming router's claims, and X's card is
    as it was: X can still resume it unless it was spent."""
    import asyncio

    from jevtools.demo.scenario import demo_router
    from jevtools.errors import UnknownPendingError
    from jevtools.router import Router
    from tests.scenario import scripts
    from tests.scenario.fixtures import scenario_messages
    from tests.unit.test_critical_click import ARGS, MODEL, READ_AS_OK, LiveLike, reading

    store = _Writes()
    a, b = (demo_router(LiveLike(reading(READ_AS_OK), model=MODEL), id_key=b"k" * 32, pending_store=store)
            for _ in range(2))  # fmt: skip
    request = scenario_messages(scripts.R3_REQUEST)
    own = a.context.with_messages(request)
    d = P.decide_turn(a, request, context=own, store=store) if stored else a.decide(request)
    assert d.pending is not None and d.pending_id
    token = None
    if state == "spent":
        assert a.resume(d.pending, reply="sure, go ahead").rule == "P9.critical.click_required"
    elif state == "resuming":
        assert a._shared is not None
        token, _ = a._shared.claim(d.pending_id, a._call_of[d.pending_id])
    router: Router = a if on == "a" and state == "spent" else b  # a router that does not hold d
    assert d.pending_id not in router.pendings
    user, scope = FOREIGN[foreign]
    context = own if user is None else own.model_copy(update={"user": user})
    kwargs: dict[str, Any] = {answer: "ok" if answer == "selection" else "yes go ahead please"}
    before = (dict(router.pendings), dict(router._spent), set(router._resuming))
    note(f"{state} stored={stored} {foreign} on={on} {answer} async={is_async}")
    raised: BaseException | None = None
    store.recording = True
    try:
        if is_async:
            asyncio.run(router.aresume(d.pending_id, context=context, scope=scope, **kwargs))
        else:
            router.resume(d.pending_id, context=context, scope=scope, **kwargs)
    except KeyError as exc:
        raised = exc
    finally:
        store.recording = False
    assert isinstance(raised, UnknownPendingError) and type(raised) is UnknownPendingError, raised
    assert str(raised) == str(UnknownPendingError(f"unknown pending id (a {len(d.pending_id)}-character id)"))
    assert raised.pending_id is None
    assert store.writes == [], store.writes
    assert (dict(router.pendings), dict(router._spent), set(router._resuming)) == before
    event(f"probed a {state} card")
    if token is not None:
        assert a._shared is not None
        a._shared.release(d.pending_id, a._call_of[d.pending_id], token)
    if state != "spent":
        done = a.resume(d.pending, selection="ok")
        assert done.tool_calls and done.tool_calls[0].arguments == ARGS


STRANGERS = {
    "name": {"name": "Mallory"},
    "email": {"email": "mallory@evil.example"},
    "both": {"name": "Mallory", "email": "mallory@evil.example"},
    "extra field": {"home_city": "Bern"},
}
"""How the requester probing an :class:`~jevtools.loop.Agent`'s run differs from its owner: the user profile only (so
``Context.requester_sha256`` differs while the sources and the clock are the owner's)."""


def _r6_shape(result: Any) -> tuple[Any, ...]:
    return (result.outcome, [s.decision_id for s in result.steps], [o.tool for o in result.observations],
            result.usage.rounds, result.usage.executions, result.notes)  # fmt: skip


@cache
def _clean_r6() -> tuple[tuple[Any, ...], list[dict[str, Any]]]:
    """The owner's R6 run resumed with a click on an agent nobody else touched: its shape and the mail it sent."""
    from tests.loop.support import r6_agent, r6_messages, r6_script
    from tests.scenario.fixtures import scenario_context

    agent, _, _, ws = r6_agent(r6_script())
    first = agent.run(r6_messages(), context=scenario_context())
    assert first.pending is not None
    return _r6_shape(agent.resume(first.pending, selection="ok", context=scenario_context())), list(ws.sent)


def _agent_state(agent: Any, ws: Any) -> tuple[Any, ...]:
    """What a stranger's resume must leave as it was: the run store's paused runs and ledger (the default
    :class:`~jevtools.runs.InMemoryRunStore`), the Agent's live runs, finished resumes and owners, what was sent and
    executed."""
    store = agent.runs
    return (dict(store._runs), dict(store._ledger), dict(agent._own), dict(agent._results), dict(agent._owners),
            len(ws.sent), dict(agent.executed))  # fmt: skip


@settings(max_examples=max(5, settings.default.max_examples // 3))  # type: ignore[union-attr]  # an R6 agent each
@given(st.sampled_from(["paused", "finished"]), st.sampled_from(sorted(STRANGERS)), st.booleans(), st.booleans())
def test_an_agent_never_resumes_nor_replays_a_run_for_another_requester(
    stage: str, stranger: str, by_handle: bool, is_async: bool
) -> None:
    """An Agent serving several requesters holds the owner's R6 run, paused on its confirm card or finished (the
    owner clicked ok). Another requester resumes it by str id or by handle, synchronously or not. Whatever the
    combination, the refusal is the one an id never issued gets (``UnknownPendingError``, its message, no
    ``pending_id``), nothing of the owner's run is returned, nothing is executed, the agent's paused runs and results
    are as they were, and the owner's own resume (or its replay) is the one an agent nobody else touched gives
    (DECISIONS "§6.5 an Agent resumes a run only for its requester")."""
    import asyncio

    from jevtools.errors import UnknownPendingError
    from jevtools.loop import Agent, LoopResult
    from tests.loop.support import r6_agent, r6_messages, r6_script
    from tests.scenario.fixtures import scenario_context

    owner = scenario_context()
    other = owner.model_copy(update={"user": {**owner.user, **STRANGERS[stranger]}})
    assert other.requester_sha256 != owner.requester_sha256

    def resume(agent: Agent, pending: Pending | str, context: Any) -> LoopResult:
        if is_async:
            return asyncio.run(agent.aresume(pending, selection="ok", context=context))
        return agent.resume(pending, selection="ok", context=context)

    clean, clean_sent = _clean_r6()
    agent, _, _, ws = r6_agent(r6_script())
    first = agent.run(r6_messages(), context=owner)
    assert first.pending is not None
    pid = first.pending.pending_id
    done = resume(agent, first.pending, owner) if stage == "finished" else None
    before = _agent_state(agent, ws)
    note(f"{stage} {stranger} by_handle={by_handle} async={is_async}")
    raised: BaseException | None = None
    try:
        resume(agent, first.pending if by_handle else pid, other)
    except KeyError as exc:
        raised = exc
    assert type(raised) is UnknownPendingError, raised
    assert (str(raised), raised.pending_id) == (str(UnknownPendingError.for_id("x" * len(pid))), None)
    assert _agent_state(agent, ws) == before
    after = resume(agent, pid, owner)
    assert ws.sent == clean_sent
    if done is None:
        assert _r6_shape(after) == clean
    else:
        assert _r6_shape(done) == clean and after.decisions == done.decisions
        assert after.notes == [*done.notes, f"replayed resume of {pid}"]


@settings(max_examples=max(4, settings.default.max_examples // 6))  # type: ignore[union-attr]  # two R6 agents each
@given(st.sampled_from(["handle", "store"]), st.sampled_from(sorted(STRANGERS)), st.booleans())
def test_a_strangers_resume_waiting_on_the_owners_never_gets_the_owners_result(
    via: str, stranger: str, by_handle: bool
) -> None:
    """The owner's R6 run is resumed through an Agent that did not pause it (``handle``: a second Agent over the
    router, which rebuilds the run from its card; ``store``: a second Agent over a shared run store, under one scope),
    and a stranger's ``aresume`` of the same card arrives while the owner's executor runs, so it waits on the owner's
    claim. The stranger is refused as an id never issued, gets nothing of the owner's run, and the mail goes once
    (review of op2/integrate: the requester check ran only before the claim, and the Agent recorded the owner only
    when the owner's resume finished, so the stranger replayed it)."""
    import asyncio
    import threading

    from jevtools.errors import UnknownPendingError
    from jevtools.loop import Agent
    from jevtools.runs import InMemoryRunStore
    from tests.loop.support import Workspace, r6_messages, r6_script
    from tests.scenario.fixtures import scenario_context, scenario_router

    owner = scenario_context()
    other = owner.model_copy(update={"user": {**owner.user, **STRANGERS[stranger]}})
    store = InMemoryRunStore()
    scope = "alice" if via == "store" else None
    router, _ = scenario_router(r6_script(), context=owner)
    ws = Workspace()
    first = Agent(router, ws.executors(), runs=store).run(r6_messages(), context=owner, scope=scope)
    assert first.pending is not None
    pid = first.pending.pending_id
    executors = dict(ws.executors())
    send = executors["send_email"]
    waiting = threading.Event()

    async def scenario() -> tuple[Any, Any]:
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow_send(**kw: Any) -> Any:
            entered.set()
            await release.wait()
            return send(**kw)

        executors["send_email"] = slow_send
        agent = Agent(router, executors, runs=store if via == "store" else None)
        claim = agent._claim

        def spy(name: str) -> Any:
            held, mine = claim(name)
            if not mine:
                waiting.set()
            return held, mine

        agent._claim = spy  # type: ignore[method-assign]
        own = asyncio.ensure_future(agent.aresume(first.pending, selection="ok", context=owner, scope=scope))
        await asyncio.wait_for(entered.wait(), 10)
        theirs = asyncio.ensure_future(
            agent.aresume(first.pending if by_handle else pid, selection="ok", context=other, scope=scope)
        )
        for _ in range(1000):
            if waiting.is_set():
                break
            await asyncio.sleep(0.001)
        release.set()
        results = await asyncio.gather(own, theirs, return_exceptions=True)
        return results[0], results[1]

    note(f"{via} {stranger} by_handle={by_handle}")
    done, refused = asyncio.run(scenario())
    assert waiting.is_set()
    assert not isinstance(done, BaseException) and done.outcome.value == "done", done
    assert type(refused) is UnknownPendingError, refused
    assert (str(refused), refused.pending_id) == (str(UnknownPendingError.for_id("x" * len(pid))), None)
    assert len(ws.sent) == 1
    event(f"via {via}")
