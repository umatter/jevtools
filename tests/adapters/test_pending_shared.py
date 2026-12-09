"""Pending cards shared by several routers (DECISIONS "§7.2.4 pending cards across processes"): workers that share a
pending store resume a card once, link the cards of one call so that answering one consumes the others, refuse a kept
handle another router answered, order consumptions without a clock, and never evict a young mark.

Each router here stands for a worker in another process: it shares nothing with the others but the store (and the
``id_key``, as workers sharing a store must). ``test_pending_sqlite.py`` runs the same races in real processes.
Answers are scripted: nothing here is evidence about Jev's accuracy."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from jevtools.adapters import pending as P
from jevtools.adapters.pending import (
    InMemoryPendingStore,
    SharedPendingStore,
    ask_mark,
    asked_key,
    call_key,
    consumed_key,
    decide_turn,
    remember,
)
from jevtools.decision import Decision, Pending
from jevtools.demo.scenario import demo_router
from jevtools.errors import PendingScopeError, PendingSpentError
from jevtools.router import Router
from tests.adapters.support import cards
from tests.scenario import scripts
from tests.scenario.fixtures import scenario_messages, scenario_router
from tests.unit.test_critical_click import ARGS, MODEL, READ_AS_OK, LiveLike, ctx, reading

ID_KEY = b"k" * 32
"""The key every worker sharing a store is given (``[serve] id_key_env``)."""


def worker(store: Any = None, script: Any = None) -> Router:
    """A worker's router over the §13 R3 world (a critical transfer whose free-text "yes" brings the card back), with
    the shared ``id_key`` and, when given, the shared ``pending_store``."""
    backend = LiveLike(script if script is not None else reading(READ_AS_OK), model=MODEL)
    return demo_router(backend, id_key=ID_KEY, **({"pending_store": store} if store is not None else {}))


REQUEST: list[dict[str, Any]] = [{"role": "user", "content": scripts.R3_REQUEST}]


def _yes(messages: list[dict[str, Any]], card: Decision) -> list[dict[str, Any]]:
    assert card.prompt is not None
    return [*messages, {"role": "assistant", "content": card.prompt.text}, {"role": "user", "content": "yes"}]


def _executed(router: Router, messages: list[dict[str, Any]], store: Any) -> list[str]:
    """The idempotency keys a turn executes (none when it raises ``KeyError``, a refused resume)."""
    try:
        done = decide_turn(router, messages, context=ctx(router), store=store)
    except KeyError:
        return []
    return [call.idempotency_key or "" for call in done.tool_calls]


# --------------------------------------------------------------------------------------------------------------------
# one live card per call, across workers
# --------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("first", ["came_back", "again"])
@pytest.mark.parametrize("routers", ["plain", "pending_store"])
def test_a_reply_turn_sent_again_to_another_worker_executes_once(first: str, routers: str) -> None:
    """The fifth review's race across two workers: the reply turn comes back as a ``click_required`` card on worker A,
    the client sends the same reply turn again to worker B, which finds the answered card consumed and raises a second
    card of the same call. Before, each worker's router knew only its own card, and "yes" on each ran the transfer
    twice under two idempotency keys. The store links the cards by call: the first "yes" consumes both."""
    store = InMemoryPendingStore()
    a, b = (worker(store if routers == "pending_store" else None) for _ in range(2))
    d = decide_turn(a, REQUEST, context=ctx(a), store=store)
    assert d.prompt is not None
    shown = [*REQUEST, {"role": "assistant", "content": d.prompt.text}, {"role": "user", "content": "sure, go ahead"}]
    came_back = decide_turn(a, shown, context=ctx(a), store=store)
    again = decide_turn(b, shown, context=ctx(b), store=store)
    assert came_back.rule == "P9.critical.click_required" and again.pending_id != came_back.pending_id
    assert again.call is not None and again.call.arguments == ARGS
    assert cards(store) == 4
    order = [(a, came_back), (b, again)] if first == "came_back" else [(b, again), (a, came_back)]
    executed = [key for router, card in order for key in _executed(router, _yes(shown, card), store)]
    assert len(executed) == 1, executed


@pytest.mark.parametrize("first", ["came_back", "again"])
@pytest.mark.parametrize("routers", ["plain", "pending_store"])
def test_a_request_sent_again_to_another_worker_executes_once(first: str, routers: str) -> None:
    """The fourth review's race across two workers: the card comes back on worker A, and the first request sent
    again to worker B raises the answered card again (the same id). Whichever card the client says "yes" to first,
    the call runs once: with routers sharing the store, B's raising spends the card A brought back (its "yes" is
    refused and leaves B's card, the call's live one); without, the first "yes" consumes both cards of the call."""
    store = InMemoryPendingStore()
    a, b = (worker(store if routers == "pending_store" else None) for _ in range(2))
    d = decide_turn(a, REQUEST, context=ctx(a), store=store)
    assert d.prompt is not None
    shown = [*REQUEST, {"role": "assistant", "content": d.prompt.text}, {"role": "user", "content": "sure, go ahead"}]
    came_back = decide_turn(a, shown, context=ctx(a), store=store)
    again = decide_turn(b, REQUEST, context=ctx(b), store=store)
    assert came_back.rule == "P9.critical.click_required" and again.pending_id == d.pending_id
    replies = [(a, _yes(shown, came_back)), (b, _yes(REQUEST, again))]
    if first == "again":
        replies.reverse()
    executed = [key for router, messages in replies for key in _executed(router, messages, store)]
    assert len(executed) == 1, executed


def test_answering_one_card_of_a_call_consumes_every_card_of_it_in_the_store() -> None:
    """Two conversations of one requester that raise a card for the same call, on two workers: a click on one
    consumes the other in the store, so its "yes" is a fresh turn (another card), never a second execution."""
    store = InMemoryPendingStore()
    a, b = worker(), worker()
    other = [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "Hello."}, *REQUEST]
    one = decide_turn(a, REQUEST, context=ctx(a), store=store)
    two = decide_turn(b, other, context=ctx(b), store=store)
    assert one.call is not None and two.call is not None and one.call.arguments == two.call.arguments
    assert one.pending_id != two.pending_id and cards(store) == 4
    assert len(_executed(a, _yes(REQUEST, one), store)) == 1
    assert cards(store) == 0
    assert _executed(b, _yes(other, two), store) == []


def test_a_turn_still_deciding_when_a_card_of_its_call_was_consumed_stores_nothing() -> None:
    """A late twin by call: a turn of another conversation (another ``pending_id``) that was deciding when a card of
    the same call was consumed raises a card that is not stored, as a late twin of the conversation or the
    ``pending_id`` is not. A turn started after the consumption stores its card."""
    store = InMemoryPendingStore()
    router, _ = scenario_router(scripts.R2, id_key=ID_KEY)
    card = router.decide(scenario_messages(scripts.R2_REQUEST, history=True))
    one, two = [{"role": "user", "content": "one"}], [{"role": "user", "content": "two"}]

    def with_id(pid: str) -> Decision:
        assert card.pending is not None
        return card.model_copy(update={"pending": card.pending.model_copy(update={"pending_id": pid})})

    remember(store, one, with_id("pnd_a"), scope="me", mark=ask_mark(store, one, "me"), id_key=ID_KEY)
    mark = ask_mark(store, two, "me")  # the other conversation's turn starts deciding
    text = card.to_openai_message()["content"]
    reply = [*one, {"role": "assistant", "content": text}, {"role": "user", "content": "yes"}]
    assert P._match(router, reply, "auto", store, None, "me") is not None
    assert remember(store, two, with_id("pnd_b"), scope="me", mark=mark, id_key=ID_KEY) == []
    assert cards(store) == 0
    later = ask_mark(store, two, "me")
    assert len(remember(store, two, with_id("pnd_b"), scope="me", mark=later, id_key=ID_KEY)) == 2


def test_a_call_key_reveals_nothing_without_the_id_key() -> None:
    """The call key is an HMAC under the router's ``id_key``: another key gives another store key, and the key is no
    unkeyed hash of the call that a guess of its arguments (a secret among them) could be checked against."""
    router, _ = scenario_router(scripts.R2)
    card = router.decide(scenario_messages(scripts.R2_REQUEST, history=True))
    assert card.pending is not None and card.pending.call is not None
    call = card.pending.call
    mine, theirs = call_key(ID_KEY, "me", call), call_key(b"x" * 32, "me", call)
    assert mine != theirs and mine != call_key(ID_KEY, "you", call)
    from jevtools.canonical import jsonable, sha256_of

    digest = sha256_of(jsonable(call.arguments))
    assert digest not in mine and mine not in (digest, sha256_of(["me", call.name, digest]))


# --------------------------------------------------------------------------------------------------------------------
# a router's spent ids and claims, shared through its pending_store
# --------------------------------------------------------------------------------------------------------------------


def test_a_kept_handle_of_a_card_another_worker_answered_is_refused() -> None:
    """Worker A answers card d with a free-text "yes", which brings it back under a new id: d is spent. Before, worker
    B (another process, or a restart) knew nothing of it, so a click on d's kept ``Pending`` recompiled the call there
    and a click on what it raised ran the transfer under another idempotency key. The spent mark lives in the shared
    store, so every router refuses the handle."""
    store = InMemoryPendingStore()
    a, b = worker(store), worker(store)
    d = a.decide(scenario_messages(scripts.R3_REQUEST))
    assert d.pending is not None
    back = a.resume(d.pending_id or "", reply="sure, go ahead")
    assert back.rule == "P9.critical.click_required" and back.pending is not None
    kept = Pending.model_validate_json(d.pending.model_dump_json())  # the handle as the host stored it
    for kwargs in ({"selection": "ok"}, {"reply": "yes go ahead please"}):
        with pytest.raises(KeyError, match="was answered"):
            b.resume(kept, **kwargs)  # type: ignore[arg-type]
    done = a.resume(back.pending_id or "", selection="ok")
    assert done.tool_calls and done.tool_calls[0].arguments == ARGS


def test_a_card_raised_again_on_another_worker_spends_the_card_it_came_back_as() -> None:
    """Raising the answered card again (the same request decided once more, the same id) makes it live and spends the
    card the reply brought it back as, whichever worker raised it: one call keeps one live card."""
    store = InMemoryPendingStore()
    a, b = worker(store), worker(store)
    d = a.decide(scenario_messages(scripts.R3_REQUEST))
    back = a.resume(d.pending_id or "", reply="sure, go ahead")
    assert back.rule == "P9.critical.click_required" and back.pending is not None
    again = b.decide(scenario_messages(scripts.R3_REQUEST))
    assert again.pending_id == d.pending_id and again.pending is not None
    with pytest.raises(KeyError):
        a.resume(back.pending, selection="ok")
    assert b.resume(again.pending, selection="ok").tool_calls


def test_answering_one_card_of_a_call_spends_another_workers_card_of_it() -> None:
    """Two workers raise cards of the same call for the same requester (another ``now``, so another id). A click on
    one spends the other in the shared store: its kept handle is refused on its own worker."""
    store = InMemoryPendingStore()
    a, b = worker(store), worker(store)
    one = a.decide(scenario_messages(scripts.R3_REQUEST))
    now = b.context.now
    assert now is not None
    later = b.context.model_copy(update={"now": now + timedelta(seconds=5)})
    two = b.decide(scenario_messages(scripts.R3_REQUEST), context=later)
    assert one.pending_id != two.pending_id and one.call is not None and two.call is not None
    assert one.call.arguments == two.call.arguments == ARGS
    assert a.resume(one.pending_id or "", selection="ok").tool_calls
    with pytest.raises(KeyError, match="was answered"):
        b.resume(two.pending_id or "", selection="ok")


def test_two_workers_resuming_one_card_at_once_refuse_the_second() -> None:
    """The per-router resume claim across workers: while worker A's resume of a card waits on Jev, worker B's resume
    of the same kept handle is refused (``KeyError``) before it asks anything."""
    started, release = threading.Event(), threading.Event()

    def hold() -> None:
        started.set()
        release.wait(timeout=5)

    store = InMemoryPendingStore()
    from tests.unit.test_critical_click import _drifting

    a, b = worker(store, _drifting(hold)), worker(store)
    d = a.decide(scenario_messages(scripts.R3_REQUEST))
    assert d.pending is not None
    results: list[Any] = []
    first = threading.Thread(target=lambda: results.append(a.resume(d.pending_id or "", reply="sure, go ahead")))
    first.start()
    assert started.wait(timeout=5)
    try:
        with pytest.raises(KeyError, match="being resumed"):
            b.resume(d.pending, reply="yes go ahead please")  # type: ignore[arg-type]
    finally:
        release.set()
        first.join(timeout=5)
    assert len(results) == 1 and results[0].rule == "P9.critical.click_required"


def test_a_spent_id_from_another_worker_names_no_live_card() -> None:
    """Requester X's card is answered on worker A (a free-text "yes" brings it back under a new id). Worker B, handed
    X's spent id as a str, never held the handle; it reads the card X's adapter stored under X's scope (B refuses an id
    it cannot place that way as unknown: "§7.2.4 a str id is checked before it is claimed"), so X learns the card was
    answered, but the refusal must not name the live card (DECISIONS "§7.2.4 SharedCards.claim refusals"). A,
    resuming the handle it holds and whose scope it checked, is told which card replaced it."""
    store = InMemoryPendingStore()
    a, b = worker(store), worker(store)
    d = decide_turn(a, REQUEST, context=ctx(a), store=store)
    assert d.pending is not None
    back = a.resume(d.pending, reply="sure, go ahead")
    assert back.rule == "P9.critical.click_required" and back.pending_id
    with pytest.raises(PendingSpentError, match="was answered") as raised:
        b.resume(d.pending_id or "", selection="ok", context=ctx(b))
    assert back.pending_id not in str(raised.value) and back.pending_id not in repr(vars(raised.value))
    assert raised.value.pending_id == d.pending_id and isinstance(raised.value, KeyError)
    with pytest.raises(PendingSpentError) as own:
        a.resume(d.pending, selection="ok")
    assert back.pending_id in str(own.value)
    assert not hasattr(own.value, "replaced_by")  # the live id is not an attribute a host could resume on


# --------------------------------------------------------------------------------------------------------------------
# a str id is checked before it is claimed (DECISIONS "§7.2.4 a str id is checked before it is claimed")
# --------------------------------------------------------------------------------------------------------------------


class _Writes(InMemoryPendingStore):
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


def _mallory(router: Router) -> Any:
    """Another requester of the same router: another user profile, so another requester and pending scope."""
    return ctx(router).model_copy(update={"user": {"name": "Mallory", "home_city": "Bern"}})


def _refusal(router: Router, pending_id: str, **kwargs: Any) -> tuple[type[BaseException], str, Any, list[str]]:
    """What a resume of ``pending_id`` raises (type, message, ``pending_id`` attribute) and the store keys it wrote."""
    store = router.pending_store
    store.recording, store.writes = True, []
    try:
        with pytest.raises(KeyError) as raised:
            router.resume(pending_id, selection="ok", **kwargs)
    finally:
        store.recording = False
    return type(raised.value), str(raised.value), getattr(raised.value, "pending_id", None), list(store.writes)


def _never_issued(pending_id: str) -> str:
    return "pnd_" + "0" * (len(pending_id) - 4)


@pytest.mark.parametrize("state", ["live", "spent", "stored", "stored_spent"])
def test_another_requesters_str_id_is_refused_as_unknown_and_claims_nothing(state: str) -> None:
    """Requester X's card d, raised on worker A. Mallory, on worker B (which never held d), resumes d by its str id.
    B used to claim d in the shared store before it could check the scope of an id it never held: a ``resuming`` mark
    on X's card while the refusal ran (racing X's own reply), and the error said whether d was spent
    (``PendingSpentError``) or being resumed. Now B checks first: Mallory's refusal is the refusal of an id never
    issued (same type, message and attribute) and writes nothing to the store, whatever state d is in (``stored``:
    X's adapter stored the card under X's scope, which B can read but Mallory's scope does not reach)."""
    from jevtools.errors import UnknownPendingError

    store = _Writes()
    a, b = worker(store), worker(store)
    if state.startswith("stored"):
        d = decide_turn(a, REQUEST, context=ctx(a), store=store)
    else:
        d = a.decide(scenario_messages(scripts.R3_REQUEST))
    assert d.pending is not None and d.pending_id
    if state.endswith("spent"):
        back = a.resume(d.pending, reply="sure, go ahead")
        assert back.rule == "P9.critical.click_required"
    foreign = _refusal(b, d.pending_id, context=_mallory(b))
    unknown = _refusal(b, _never_issued(d.pending_id), context=_mallory(b))
    assert foreign == unknown
    assert foreign[0] is UnknownPendingError and foreign[3] == []
    if not state.endswith("spent"):
        done = a.resume(d.pending_id, selection="ok")  # X's own click is untouched
        assert done.tool_calls and done.tool_calls[0].arguments == ARGS


def test_another_requesters_str_id_is_no_oracle_while_its_owner_resumes() -> None:
    """While X's reply to d runs on worker A (claimed in the store), Mallory's resume of d's str id on worker B used to
    be refused as ``PendingClaimedError`` ("being resumed"): now as an unknown id, and X's resume finishes."""
    from jevtools.errors import UnknownPendingError

    started, release = threading.Event(), threading.Event()

    def hold() -> None:
        started.set()
        release.wait(timeout=5)

    from tests.unit.test_critical_click import _drifting

    store = _Writes()
    a, b = worker(store, _drifting(hold)), worker(store)
    d = a.decide(scenario_messages(scripts.R3_REQUEST))
    assert d.pending_id
    results: list[Any] = []
    first = threading.Thread(target=lambda: results.append(a.resume(d.pending_id or "", reply="sure, go ahead")))
    first.start()
    assert started.wait(timeout=5)
    try:
        foreign = _refusal(b, d.pending_id, context=_mallory(b))
        assert foreign == _refusal(b, _never_issued(d.pending_id), context=_mallory(b))
        assert foreign[0] is UnknownPendingError and foreign[3] == []
    finally:
        release.set()
        first.join(timeout=5)
    assert len(results) == 1 and results[0].rule == "P9.critical.click_required"


class _ScopeRaising(LiveLike):
    """R3's backend that, once armed, raises :class:`PendingScopeError` itself (a custom backend's bug)."""

    armed = False
    raised = 0

    def decide(self, request: Any) -> Any:
        if self.armed:
            self.raised += 1
            raise PendingScopeError("a backend's own refusal", pending_id="pnd_x")
        return super().decide(request)


def test_decide_turn_with_a_backend_raising_pending_scope_error_fails_closed() -> None:
    """``decide_turn`` reads a ``PendingScopeError`` from ``resume`` as the documented miss and decides afresh over
    the whole conversation. Raised by the backend, it used to propagate out of the resume into that fallback; it is a
    backend fault now (DECISIONS "§8.4 a typed error raised inside a backend"): the resume fails closed, P0, and no
    fresh decide runs."""
    from jevtools.policy import RULE_FAIL_CLOSED

    backend = _ScopeRaising(reading(READ_AS_OK), model=MODEL)
    router = demo_router(backend, id_key=ID_KEY)
    store = InMemoryPendingStore()
    first = decide_turn(router, REQUEST, store=store)
    assert first.outcome.value == "confirm" and first.pending is not None
    backend.armed = True
    assert first.prompt is not None  # a free-text reply: a resume round that asks the backend
    reply = [*REQUEST, {"role": "assistant", "content": first.prompt.text},
             {"role": "user", "content": "sure, go ahead"}]  # fmt: skip
    d = decide_turn(router, reply, store=store)
    assert (d.rule, d.tool_calls) == (RULE_FAIL_CLOSED, [])
    assert d.trace is not None and d.trace.resumed_from == first.pending_id  # the resume, not a fresh decide
    assert backend.raised == 1


# --------------------------------------------------------------------------------------------------------------------
# the store: an atomic section, clock-free ordering, eviction
# --------------------------------------------------------------------------------------------------------------------


@dataclass
class _AtomicStore:
    """A custom shared store: ``get``/``put``/``delete``/``take`` must each run inside ``atomic()``, which must never
    be entered twice at once (it stands for a transaction or a lock held across processes)."""

    items: dict[str, Pending] = field(default_factory=dict)
    depth: int = 0
    sections: int = 0

    @contextmanager
    def atomic(self) -> Iterator[None]:
        assert self.depth == 0, "atomic() entered twice"
        self.depth += 1
        self.sections += 1
        try:
            yield
        finally:
            self.depth -= 1

    def _inside(self) -> None:
        assert self.depth == 1, "store accessed outside atomic()"

    def get(self, key: str) -> Pending | None:
        self._inside()
        return self.items.get(key)

    def put(self, key: str, pending: Pending) -> None:
        self._inside()
        self.items[key] = pending

    def delete(self, key: str) -> None:
        self._inside()
        self.items.pop(key, None)

    def take(self, key: str) -> Pending | None:
        self._inside()
        return self.items.pop(key, None)


def test_every_store_access_runs_inside_the_stores_atomic_section() -> None:
    """A store shared by processes defines ``atomic()``; matching, claiming, consuming, remembering and a router's
    spent marks and claims then each run inside it, and it is never nested. Before, the adapters held only a lock of
    their own process, so ``remember`` and the claim were not atomic across workers."""
    store = _AtomicStore()
    assert isinstance(store, SharedPendingStore)
    a, b = worker(store), worker(store)
    d = decide_turn(a, REQUEST, context=ctx(a), store=store)
    shown = _yes(REQUEST, d)[:-1] + [{"role": "user", "content": "sure, go ahead"}]
    came_back = decide_turn(a, shown, context=ctx(a), store=store)
    again = decide_turn(b, shown, context=ctx(b), store=store)
    executed = _executed(a, _yes(shown, came_back), store) + _executed(b, _yes(shown, again), store)
    assert len(executed) == 1 and store.sections > 0 and store.depth == 0
    for pending_id in (d.pending_id or "", "pnd_" + "0" * 16):  # a str id B never held: its card is read inside too
        with pytest.raises(KeyError):
            b.resume(pending_id, selection="ok", context=ctx(b))
    assert store.depth == 0


def test_a_twin_behind_another_conversation_is_late_however_far_the_clocks_disagree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A twin with the consumed card's ``pending_id`` behind another conversation was late only if the consumption's
    clock read at or after the turn's start, so a consuming worker whose clock is an hour behind let the twin be
    stored, and a retried reply naming the ``pending_id`` resumed it. A store with ``atomic()`` numbers consumptions
    and the start of turns from one counter instead."""
    store = InMemoryPendingStore()
    router, _ = scenario_router(scripts.R2)
    card = router.decide(scenario_messages(scripts.R2_REQUEST, history=True))
    assert card.pending is not None
    with_id = card.model_copy(update={"pending": card.pending.model_copy(update={"pending_id": "pnd_x"})})
    one, two = [{"role": "user", "content": "one"}], [{"role": "user", "content": "two"}]
    remember(store, one, with_id, scope="me", mark=ask_mark(store, one, "me"))
    mark = ask_mark(store, two, "me")  # B's turn starts deciding, on a worker whose clock is right
    behind = datetime.now(timezone.utc) - timedelta(hours=1)
    monkeypatch.setattr(P, "_stamp", lambda: behind)  # the consuming worker's clock is an hour behind
    text = card.to_openai_message()["content"]
    reply = [*one, {"role": "assistant", "content": text}, {"role": "user", "content": "yes"}]
    assert P._match(router, reply, "auto", store, "pnd_x", "me") is not None
    monkeypatch.undo()
    assert remember(store, two, with_id, scope="me", mark=mark) == []
    assert cards(store) == 0


def test_eviction_never_drops_a_mark_younger_than_its_ttl() -> None:
    """Past ``max_entries`` the store evicted its oldest entries, consumption marks included, so a flood of cards
    from other conversations dropped a mark early and a late twin was stored. Expired entries go first, then the
    oldest cards; a young mark stays, and ``len`` counts cards."""
    store = InMemoryPendingStore(max_entries=8)
    router, _ = scenario_router(scripts.R2)
    card = router.decide(scenario_messages(scripts.R2_REQUEST, history=True))
    assert card.pending is not None
    with_id = card.model_copy(update={"pending": card.pending.model_copy(update={"pending_id": "pnd_a"})})
    one = [{"role": "user", "content": "one"}]
    remember(store, one, with_id, scope="me", mark=ask_mark(store, one, "me"))
    mark = ask_mark(store, one, "me")  # a twin's turn starts deciding
    text = card.to_openai_message()["content"]
    reply = [*one, {"role": "assistant", "content": text}, {"role": "user", "content": "yes"}]
    assert P._match(router, reply, "auto", store, None, "me") is not None
    for i in range(12):  # other conversations' cards flood the store
        flood = card.model_copy(update={"pending": card.pending.model_copy(update={"pending_id": f"pnd_{i}"})})
        remember(store, [{"role": "user", "content": f"flood {i}"}], flood, scope="me")
        assert len(store) <= 8
    assert asked_key(one, "me") in store and consumed_key("pnd_a", "me") in store
    assert remember(store, one, with_id.model_copy(update={"pending": with_id.pending.model_copy(  # type: ignore[union-attr]
        update={"pending_id": "pnd_b"})}), scope="me", mark=mark) == []  # fmt: skip


def test_the_in_memory_store_implements_the_shared_protocol() -> None:
    """``InMemoryPendingStore`` defines ``take`` and ``atomic`` under its own lock, so a threaded host gets the same
    guarantees a multi-process one gets from a shared store."""
    store = InMemoryPendingStore()
    assert isinstance(store, SharedPendingStore)
    with store.atomic(), store.atomic():  # re-entrant within a thread
        store.put("k", Pending.new(pending_id="p", decision_id="d", ballot_sha256="0" * 64))
    assert store.take("k") is not None and store.take("k") is None


# --------------------------------------------------------------------------------------------------------------------
# sixth review: derived routers, a revived card, eviction under many marks, a counter that never expires
# --------------------------------------------------------------------------------------------------------------------


def test_a_derived_router_keeps_the_pending_store() -> None:
    """``router_for`` derives a router for a request whose tools differ from the catalog (every ``jevtools serve``
    request, whose base router has none). The derived router dropped ``pending_store``, so its spent ids, resume
    claims and call cards stayed in its own memory, and the shared store's protection never reached it."""
    from jevtools.adapters._router import derive_router, router_for
    from tests.scenario.fixtures import scenario_tools

    store = InMemoryPendingStore()
    base = Router([], backend=LiveLike(reading(READ_AS_OK), model=MODEL), id_key=ID_KEY, pending_store=store)
    derived = router_for(base, scenario_tools())
    assert derived is not base and derived.pending_store is store and derived._shared is not None
    assert derived._shared.store is store and derived.id_key == ID_KEY
    plain = Router([], backend=base.backend)
    assert derive_router(plain, derived.catalog).pending_store is None  # none given, none kept


@pytest.mark.parametrize("first", ["P", "P'"])
@pytest.mark.parametrize("route", ["a", "b"])
def test_a_card_raised_again_on_another_worker_is_not_refused_by_a_stale_spent_record(first: str, route: str) -> None:
    """Worker A answers card P with a free-text "yes" (it comes back as P', and A spends P); the first request is sent
    again to worker B, which raises P again (the same id): B revives P in the store and spends P'. A's own memory
    still said P was spent and read it before the store, so a "yes" to P load-balanced to A was refused (``KeyError``)
    and the call could not run through A at all. The store is authoritative for a router that has one: P's "yes" on A
    is a turn (a click A has no live session for recompiles), P' stays refused, and the call runs at most once."""
    store = InMemoryPendingStore()
    a, b = worker(store), worker(store)
    d = decide_turn(a, REQUEST, context=ctx(a), store=store)
    assert d.prompt is not None
    shown = [*REQUEST, {"role": "assistant", "content": d.prompt.text}, {"role": "user", "content": "sure, go ahead"}]
    came_back = decide_turn(a, shown, context=ctx(a), store=store)
    again = decide_turn(b, REQUEST, context=ctx(b), store=store)
    assert came_back.rule == "P9.critical.click_required" and again.pending_id == d.pending_id
    assert a.spent_by(d.pending_id or "") is None  # revived in the store: A's stale record no longer counts
    assert a.spent_by(came_back.pending_id or "") == d.pending_id
    routers = {"a": a, "b": b}
    replies = [("P", a, _yes(REQUEST, again)), ("P'", routers[route], _yes(shown, came_back))]
    if first == "P'":
        replies.reverse()
    executed: list[str] = []
    for name, router, messages in replies:
        try:
            done = decide_turn(router, messages, context=ctx(router), store=store)
        except KeyError:
            assert name == "P'", "a yes to the call's live card was refused"
            continue
        executed += [call.idempotency_key or "" for call in done.tool_calls]
        if name == "P" and not done.tool_calls:
            # recompiled on A (no live session for B's card): the card it raised is the call's live one
            assert done.prompt is not None and done.pending_id is not None
            executed += _executed(a, _yes(messages, done), store)
    assert len(executed) == 1, executed


@pytest.mark.parametrize("make", ["memory", "sqlite"])
def test_marks_past_max_entries_never_evict_a_card(make: str, tmp_path: Any) -> None:
    """Eviction counted marks and cards against ``max_entries`` but evicted only cards, so once marks alone exceeded
    the bound every put evicted every other card, the card ``remember`` had just stored included (its call mark's put
    evicted it): no card in the store could be resumed. ``max_entries`` now bounds the cards; marks are kept for
    their lifetime and never evict one."""
    from jevtools.adapters.pending_sqlite import SqlitePendingStore
    from jevtools.marks import CONSUMED_STATE

    store: Any = InMemoryPendingStore(max_entries=4) if make == "memory" else SqlitePendingStore(
        tmp_path / "cards.db", max_entries=4)  # fmt: skip
    for i in range(5):
        store.put(f"mark{i}", Pending.new(pending_id=f"m{i}", decision_id="d", ballot_sha256="0" * 64,
                                          state={CONSUMED_STATE: "t"}))  # fmt: skip
    for name in ("alice", "bob", "carol"):
        store.put(name, Pending.new(pending_id=name, decision_id="d", ballot_sha256="0" * 64))
    assert all(store.get(name) is not None for name in ("alice", "bob", "carol"))
    router, _ = scenario_router(scripts.R2)
    msgs = scenario_messages(scripts.R2_REQUEST, history=True)
    card = router.decide(msgs)
    keys = remember(store, msgs, card, scope="me", mark=ask_mark(store, msgs, "me"), id_key=ID_KEY)
    assert len(keys) == 2 and all(store.get(k) is not None for k in keys)
    reply = [*msgs, {"role": "assistant", "content": card.to_openai_message()["content"]},
             {"role": "user", "content": "yes"}]  # fmt: skip
    assert P.match_pending(store, reply, scope="me") is not None
    for i in range(6):  # cards past the bound: the oldest go, never the keys of the card just stored
        store.put(f"card{i}", Pending.new(pending_id=f"c{i}", decision_id="d", ballot_sha256="0" * 64))
    assert len(store) <= 4 and store.get("card5") is not None
    assert all(store.get(f"mark{i}") is not None for i in range(5))


def test_eviction_keeps_both_keys_of_the_card_just_stored() -> None:
    """A store at its bound evicted the oldest card key when ``remember`` put a card's second key, which could be the
    card's own first key: ``remember`` returned two keys and one was gone. The keys of the card just put stay."""
    store = InMemoryPendingStore(max_entries=1)
    router, _ = scenario_router(scripts.R2)
    msgs = scenario_messages(scripts.R2_REQUEST, history=True)
    card = router.decide(msgs)
    keys = remember(store, msgs, card, scope="me")
    assert len(keys) == 2 and all(store.get(k) is not None for k in keys)


@pytest.mark.parametrize("skew", [timedelta(minutes=15), timedelta(hours=1), timedelta(minutes=-10)])
def test_a_twin_is_late_when_the_consuming_workers_clock_is_off(skew: timedelta, tmp_path: Any) -> None:
    """Two views of one SQLite file, the consuming worker's clock off by ``skew``. The scope's counter expired by the
    reader's clock: a worker 15 minutes ahead saw it gone, restarted it at zero, numbered its consumption at or below
    the twin turn's start, and the twin was stored. The counter now never expires, so a fast consumer is caught
    whatever its lead; a slow one is caught while its marks outlive the turn by the reader's clock (a lag below
    ``PENDING_TTL`` less the turn's duration)."""
    from jevtools import marks as M
    from jevtools.adapters.pending_sqlite import SqlitePendingStore

    t0 = datetime.now(timezone.utc)
    now = [t0]
    path = tmp_path / "cards.db"
    true_view = SqlitePendingStore(path, clock=lambda: now[0])
    off_view = SqlitePendingStore(path, clock=lambda: now[0] + skew)
    router, _ = scenario_router(scripts.R2)
    card = router.decide(scenario_messages(scripts.R2_REQUEST, history=True))
    assert card.pending is not None
    text = card.to_openai_message()["content"]

    def with_id(pid: str, created: datetime) -> Decision:
        handle = card.pending.model_copy(update={"pending_id": pid, "created_at": created,  # type: ignore[union-attr]
                                                 "expires_at": created + timedelta(minutes=15)})  # fmt: skip
        return card.model_copy(update={"pending": handle})

    patch = pytest.MonkeyPatch()

    def as_worker(offset: timedelta) -> None:
        t = now[0] + offset
        stamps = iter(t + timedelta(microseconds=i) for i in range(1, 10_000))
        patch.setattr(P, "_stamp", lambda: next(stamps))
        patch.setattr(M, "_utcnow", lambda: t)

    try:
        as_worker(timedelta(0))
        seed = [{"role": "user", "content": "seed"}]
        remember(true_view, seed, with_id("pnd_seed", now[0]), scope="me", mark=ask_mark(true_view, seed, "me"))
        seed_reply = [*seed, {"role": "assistant", "content": text}, {"role": "user", "content": "yes"}]
        assert P._match(router, seed_reply, "auto", true_view, None, "me") is not None
        now[0] = t0 + timedelta(seconds=10)
        as_worker(skew)
        one, two = [{"role": "user", "content": "one"}], [{"role": "user", "content": "two"}]
        remember(off_view, one, with_id("pnd_x", now[0] + skew), scope="me", mark=ask_mark(off_view, one, "me"))
        now[0] = t0 + timedelta(seconds=20)
        as_worker(timedelta(0))
        mark = ask_mark(true_view, two, "me")  # the twin's turn starts, on the worker whose clock is right
        now[0] = t0 + timedelta(seconds=25)
        as_worker(skew)
        reply = [*one, {"role": "assistant", "content": text}, {"role": "user", "content": "yes"}]
        assert P._match(router, reply, "auto", off_view, "pnd_x", "me") is not None
        now[0] = t0 + timedelta(seconds=30)
        as_worker(timedelta(0))
        assert remember(true_view, two, with_id("pnd_x", now[0]), scope="me", mark=mark) == []
    finally:
        patch.undo()
