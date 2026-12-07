"""Consumed pending cards (spec §7.2.4; DECISIONS "§7.2.4 pending-store keys"): a card is stored under its
``pending_id`` key and the prefix key of the conversation the client will echo. Once a reply consumed it, by any
route, no key it was stored under resumes it again (nor a twin card of the same conversation asked twice), threads
replying at once resume it once, and forgetting it never touches another requester's entry.

Answers are scripted: nothing here is evidence about Jev's accuracy."""

from __future__ import annotations

import asyncio
import functools
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from jevtools.adapters import openai as jo
from jevtools.adapters import pending as pending_module
from jevtools.adapters.pending import (
    KEYS_STATE,
    MAX_LINKS,
    InMemoryPendingStore,
    PendingMatch,
    adecide_turn,
    ask_mark,
    asked_key,
    consumed_key,
    decide_turn,
    forget,
    match_pending,
    pending_key,
    pending_scope,
    prefix_key,
    remember,
)
from jevtools.decision import PENDING_TTL, Pending
from jevtools.router import Router
from tests.adapters.support import cards
from tests.scenario import scripts
from tests.scenario.fixtures import scenario_messages, scenario_router

ROUTES = ("prefix", "x_jev", "pending_id")


class Card:
    """The §13 R2 ``send_email`` confirm card raised through ``openai.complete`` with a store, and replies to it by a
    route: ``prefix`` echoes the card text, ``x_jev`` the text and its ``x_jev``, ``pending_id`` sends the id after
    a placeholder assistant turn."""

    def __init__(self, store: InMemoryPendingStore | None = None, *, user: str | None = None) -> None:
        self.router, self.backend = scenario_router(scripts.R2)
        self.store = store if store is not None else InMemoryPendingStore()
        self.history = scenario_messages(scripts.R2_REQUEST, history=True)
        self.context = {"user": {"name": user}} if user else None
        self.card = self.ask()

    def ask(self) -> dict[str, Any]:
        doc = jo.complete(self.history, router=self.router, store=self.store, context=self.context)
        card: dict[str, Any] = doc["choices"][0]["message"]
        assert card["x_jev"]["outcome"] == "confirm", card
        return card

    def twin(self) -> dict[str, Any]:
        """The same conversation asked again five seconds later (a retry, a double submit, a regenerate): a card
        with the same text under another ``pending_id``, which replaces the first one at their shared prefix key."""
        now = self.router.context.now
        assert now is not None
        context = {**(self.context or {}), "now": (now + timedelta(seconds=5)).isoformat()}
        doc = jo.complete(self.history, router=self.router, store=self.store, context=context)
        twin: dict[str, Any] = doc["choices"][0]["message"]
        assert twin["content"] == self.card["content"], twin
        assert twin["x_jev"]["pending_id"] != self.card["x_jev"]["pending_id"]
        return twin

    def reply(
        self, route: str, text: str, *, card: dict[str, Any] | None = None
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        card = card if card is not None else self.card
        echoed: dict[str, Any] = {"role": "assistant", "content": card["content"]}
        extra: dict[str, Any] = {}
        if route == "x_jev":
            echoed["x_jev"] = card["x_jev"]
        elif route == "pending_id":
            echoed = {"role": "assistant", "content": "(card shown as a widget)"}
            extra = {"pending_id": card["x_jev"]["pending_id"]}
        return [*self.history, echoed, {"role": "user", "content": text}], extra

    def click(
        self, route: str, text: str, *, context: Any = None, card: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        messages, extra = self.reply(route, text, card=card)
        doc = jo.complete(messages, router=self.router, store=self.store,
                          context=context if context is not None else self.context, **extra)  # fmt: skip
        return doc["choices"][0]["message"]  # type: ignore[no-any-return]


def _executed(message: dict[str, Any]) -> bool:
    return message["x_jev"]["outcome"] == "execute" or bool(message.get("tool_calls"))


@pytest.mark.parametrize("second", ROUTES)
@pytest.mark.parametrize("first", ROUTES)
def test_a_consumed_card_is_never_resumed_again_by_any_route(first: str, second: str) -> None:
    """The property ``test_a_consumed_card_is_never_executed_again``, one example per pair of routes. The failing
    pair before the fix: consumed by ``pending_id`` behind a placeholder turn, the card's stored prefix key (the
    conversation with the card text) stayed, and echoing the card text executed ``send_email`` a second time."""
    card = Card()
    done = card.click(first, "yes")
    assert done["x_jev"]["outcome"] == "execute" and len(card.backend.requests) == 1
    assert cards(card.store) == 0  # unreachable by every key it was stored under
    again = card.click(second, "yes")
    assert not _executed(again), again
    assert len(card.backend.requests) == 2  # a fresh turn


@pytest.mark.parametrize("second", ROUTES)
@pytest.mark.parametrize("first", ROUTES)
def test_a_cancelled_card_is_never_confirmed_afterwards(first: str, second: str) -> None:
    """A cancel consumes the card as a confirm does: a later ``yes`` by any route is a fresh turn, never the card's
    ``send_email``."""
    card = Card()
    cancelled = card.click(first, "cancel")
    assert cancelled["x_jev"]["outcome"] == "abstain" and len(card.backend.requests) == 1
    assert cards(card.store) == 0
    again = card.click(second, "yes")
    assert not _executed(again), again
    assert len(card.backend.requests) == 2


@pytest.mark.parametrize("route", ROUTES)
def test_an_expired_card_is_never_resumed(route: str) -> None:
    now = [datetime.now(timezone.utc)]
    card = Card(InMemoryPendingStore(clock=lambda: now[0]))
    now[0] += timedelta(minutes=16)
    again = card.click(route, "yes")
    assert not _executed(again), again
    assert len(card.backend.requests) == 2


def test_a_card_reraised_after_its_consumption_resumes_once() -> None:
    """Asking the same thing again raises the same card (same content-derived ``pending_id``) under the same keys:
    one click executes it, and the click after that is a fresh turn again."""
    card = Card()
    assert _executed(card.click("pending_id", "yes"))
    assert card.ask()["content"] == card.card["content"] and len(card.backend.requests) == 2
    assert cards(card.store) == 2
    assert _executed(card.click("prefix", "yes")) and len(card.backend.requests) == 2
    assert not _executed(card.click("x_jev", "yes")) and len(card.backend.requests) == 3


def test_consuming_a_card_leaves_another_requesters_entries() -> None:
    """Two requesters (``jevtools serve`` principals: the same context, another scope) with the same conversation
    hold the same card text under their own keys, and their own ``pending_id``s (the router mixes the scope into its
    ids). Consuming one's card by ``pending_id`` deletes all of its keys and none of the other's, which the other
    still resumes with a click."""
    router, backend = scenario_router(scripts.R2)
    store = InMemoryPendingStore()
    history = scenario_messages(scripts.R2_REQUEST, history=True)
    alice = decide_turn(router, history, store=store, scope="alice")
    bob = decide_turn(router, history, store=store, scope="bob")
    assert alice.pending_id != bob.pending_id and len(store) == 4
    widget = [*history, {"role": "assistant", "content": "(card)"}, {"role": "user", "content": "yes"}]
    done = decide_turn(router, widget, store=store, scope="alice", pending_id=alice.pending_id)
    assert done.outcome.value == "execute" and len(backend.requests) == 2
    assert pending_key(str(bob.pending_id), "bob") in store
    assert prefix_key([*history, bob.to_openai_message()], "bob") in store and cards(store) == 2
    echoed = [*history, bob.to_openai_message(), {"role": "user", "content": "yes"}]
    assert decide_turn(router, echoed, store=store, scope="bob").outcome.value == "execute"
    assert len(backend.requests) == 2 and cards(store) == 0


def test_one_pending_id_under_two_scopes_is_two_entries() -> None:
    """The store keys a ``pending_id`` by scope (:func:`pending_key`): a card stored under one id for two scopes (a
    router the scope did not reach, so both got the same id) is two entries, and consuming one leaves the other."""
    router, backend = scenario_router(scripts.R2)
    store = InMemoryPendingStore()
    history = scenario_messages(scripts.R2_REQUEST, history=True)
    card = decide_turn(router, history, store=store, scope="alice")
    remember(store, history, card, scope="bob")
    pid = str(card.pending_id)
    assert pending_key(pid, "alice") in store and pending_key(pid, "bob") in store and cards(store) == 4
    widget = [*history, {"role": "assistant", "content": "(card)"}, {"role": "user", "content": "yes"}]
    done = decide_turn(router, widget, store=store, scope="alice", pending_id=pid)
    assert done.outcome.value == "execute" and len(backend.requests) == 1
    assert pending_key(pid, "alice") not in store and pending_key(pid, "bob") in store and cards(store) == 2


def _handle(pending_id: str) -> Pending:
    return Pending.new(pending_id=pending_id, decision_id="dec_" + pending_id, ballot_sha256="0" * 64)


def test_forget_consumes_the_requesters_entries_the_request_reaches_and_nothing_else() -> None:
    """A request can name card A by ``pending_id`` while its own prefix is the key of another card B of the same
    requester (a replay of the request that consumed A, after the conversation was asked twice): consuming A
    consumes B as well, or the replay would resume B with no Jev call. A card C of the same requester that no key of
    A or of the request reaches stays, and so does an entry of another requester."""
    store = InMemoryPendingStore()
    router, _ = scenario_router(scripts.R2)
    a = remember(store, [{"role": "user", "content": "a"}], _decision(router, "pnd_a"), scope="me")
    b = remember(store, [{"role": "user", "content": "b"}], _decision(router, "pnd_b"), scope="me")
    c = remember(store, [{"role": "user", "content": "c"}], _decision(router, "pnd_c"), scope="me")
    held = store.get(a[0])
    assert held is not None and len(store) == 6
    forget(store, PendingMatch(pending=held, reply="yes", via="pending_id", prefix=b[1]))
    assert all(key not in store for key in [*a, *b]) and all(key in store for key in c)

    other = _handle("pnd_d").model_copy(update={"state": {"adapter_scope": "them"}})
    store.put(c[1], other)  # not C any more, and not "me"'s
    held_c = store.get(c[0])
    assert held_c is not None
    forget(store, PendingMatch(pending=held_c, reply="yes", via="pending_id", prefix=c[1]))
    assert c[0] not in store and store.get(c[1]) == other


def test_a_card_replaced_at_one_of_its_keys_is_consumed_with_its_replacement() -> None:
    """``remember`` links a card to the one it replaces at a shared key, so a reply to either consumes both: the same
    card text under two ``pending_id``s (one prefix key), or one ``pending_id`` behind two conversations (one
    ``pending_id`` key, two prefix keys)."""
    store = InMemoryPendingStore()
    router, _ = scenario_router(scripts.R2)
    same = [{"role": "user", "content": "a"}]
    a = remember(store, same, _decision(router, "pnd_a"), scope="me")
    b = remember(store, same, _decision(router, "pnd_b"), scope="me")
    assert a[1] == b[1] and len(store) == 3  # pnd_a, pnd_b, and the shared prefix (now B's)
    held = store.get(b[1])
    assert held is not None and held.pending_id == "pnd_b" and a[0] in held.state["adapter_keys"]
    forget(store, PendingMatch(pending=held, reply="yes", via="prefix", prefix=b[1]))
    assert cards(store) == 0

    x1 = remember(store, [{"role": "user", "content": "x1"}], _decision(router, "pnd_x"), scope="me")
    x2 = remember(store, [{"role": "user", "content": "x2"}], _decision(router, "pnd_x"), scope="me")
    assert x1[0] == x2[0] and cards(store) == 3
    first = store.get(x1[1])
    assert first is not None
    forget(store, PendingMatch(pending=first, reply="yes", via="prefix", prefix=x1[1]))
    assert cards(store) == 0


TWIN_ROUTES = ("prefix", "x_jev:a", "x_jev:b", "pending_id:a", "pending_id:b")


@pytest.mark.parametrize("text", ["yes", "cancel"])
@pytest.mark.parametrize("second", TWIN_ROUTES)
@pytest.mark.parametrize("first", TWIN_ROUTES)
def test_a_conversation_asked_twice_resumes_once(first: str, second: str, text: str) -> None:
    """The same conversation asked twice (a retry or a double submit; here five seconds apart) gives two cards with
    the same text and two ``pending_id``s, and the second replaces the first at the prefix key. Whichever card the
    first reply names, by whatever route, no later reply resumes either card. Two failing pairs before this fix:
    consuming card A by its ``x_jev`` left B at the prefix, so replaying that very request resumed B (another
    ``send_email`` with another idempotency key, and a cancel undone by a later ``yes``); consuming B by the echoed
    text left A's ``pending_id`` key, so a reply naming A resumed it."""
    card = Card()
    twins = {"a": card.card, "b": card.twin()}
    assert len(card.backend.requests) == 2

    def click(route: str, reply: str) -> dict[str, Any]:
        kind, _, which = route.partition(":")
        return card.click(kind, reply, card=twins[which or "a"])

    done = click(first, text)
    assert done["x_jev"]["outcome"] == ("execute" if text == "yes" else "abstain"), done
    assert len(card.backend.requests) == 2 and cards(card.store) == 0
    again = click(second, "yes")
    assert not _executed(again), again
    assert len(card.backend.requests) == 3


class _SlowStore(InMemoryPendingStore):
    """A store whose ``get`` takes 10 ms, as a network store's would: a window between reading a card and deleting
    it wide enough for every thread to read it first."""

    def get(self, key: str) -> Pending | None:
        found = super().get(key)
        time.sleep(0.01)
        return found


@dataclass
class _DictStore:
    """A minimal custom :class:`PendingStore` (``get``/``put``/``delete`` only, no ``take``). A dataclass compares by
    value, so it cannot be hashed: the adapters fall back to their global claim lock for it."""

    items: dict[str, Pending] = field(default_factory=dict)
    delay: float = 0.0

    def get(self, key: str) -> Pending | None:
        found = self.items.get(key)
        time.sleep(self.delay)
        return found

    def put(self, key: str, pending: Pending) -> None:
        self.items[key] = pending

    def delete(self, key: str) -> None:
        self.items.pop(key, None)


@pytest.mark.parametrize("store_kind", ["slow", "custom-without-take"])
def test_threads_replying_to_one_card_at_once_resume_it_once(store_kind: str) -> None:
    """Four threads send a reply to one card at once through the sync ``decide_turn`` (``openai.complete``, the
    Anthropic and LangChain sync adapters in a threaded host), by the echoed text and by ``x_jev``. One resumes it;
    the others lose the claim and compile a fresh turn. Before, a slow ``get`` let every thread read the card before
    any deleted it, and each executed ``send_email`` with the same idempotency key and no Jev call."""
    router, backend = scenario_router(scripts.R2)
    store: Any = _SlowStore() if store_kind == "slow" else _DictStore(delay=0.01)
    history = scenario_messages(scripts.R2_REQUEST, history=True)
    card = decide_turn(router, history, store=store)
    assert card.outcome.value == "confirm"
    echoed = card.to_openai_message()
    tagged = {**echoed, "x_jev": {"pending_id": card.pending_id}}
    replies = [[*history, m, {"role": "user", "content": "yes"}] for m in (echoed, tagged, echoed, tagged)]
    start = threading.Barrier(len(replies))
    results: list[Any] = []

    def reply(messages: list[dict[str, Any]]) -> None:
        start.wait()
        results.append(decide_turn(router, messages, store=store))

    threads = [threading.Thread(target=reply, args=(m,)) for m in replies]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    executed = [d for d in results if d.outcome.value == "execute"]
    assert len(results) == 4 and len(executed) == 1
    assert len(backend.requests) == 1 + 3  # the card's round, and one fresh round per thread that lost the claim


class _LostClaimStore(InMemoryPendingStore):
    """Another worker sharing the store takes the card between this worker's match and its claim."""

    def take(self, key: str) -> Pending | None:
        super().take(key)
        return None


@pytest.mark.parametrize("route", ROUTES)
def test_a_reply_that_loses_the_claim_compiles_a_fresh_turn(route: str) -> None:
    """A store's atomic ``take`` decides which of two workers resumes a card: the one whose ``take`` comes back
    empty treats its reply as a miss and runs a fresh turn, and never resumes the card."""
    card = Card(_LostClaimStore())
    scope = pending_scope(card.router)
    keys = [pending_key(card.card["x_jev"]["pending_id"], scope), prefix_key([*card.history, card.card], scope)]
    assert all(key in card.store for key in keys)
    again = card.click(route, "yes")
    assert not _executed(again), again
    assert len(card.backend.requests) == 2 and not any(key in card.store for key in keys)


@pytest.mark.parametrize("route", ROUTES)
def test_a_store_without_take_consumes_the_card_once(route: str) -> None:
    router, backend = scenario_router(scripts.R2)
    store = _DictStore()
    history = scenario_messages(scripts.R2_REQUEST, history=True)
    card = decide_turn(router, history, store=store)
    pid = str(card.pending_id)
    echoed: dict[str, Any] = card.to_openai_message()
    extra: dict[str, Any] = {}
    if route == "x_jev":
        echoed = {**echoed, "x_jev": {"pending_id": pid}}
    elif route == "pending_id":
        echoed, extra = {"role": "assistant", "content": "(card)"}, {"pending_id": pid}
    messages = [*history, echoed, {"role": "user", "content": "yes"}]
    assert decide_turn(router, messages, store=store, **extra).outcome.value == "execute"
    assert cards(store) == 0 and len(backend.requests) == 1
    assert decide_turn(router, messages, store=store, **extra).outcome.value != "execute"


def _decision(router: Router, pending_id: str) -> Any:
    """A confirm decision of R2 whose pending handle carries ``pending_id``."""
    decision = router.decide(scenario_messages(scripts.R2_REQUEST, history=True))
    assert decision.pending is not None
    return decision.model_copy(update={"pending": decision.pending.model_copy(update={"pending_id": pending_id})})


@pytest.mark.parametrize("route", ROUTES)
def test_the_card_is_gone_from_the_store_before_the_router_resumes_it(
    route: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The card is consumed before the resume runs, so a concurrent replay (another request arriving while a
    free-text resume waits on Jev) finds no card and cannot execute it a second time."""
    card = Card()
    messages, extra = card.reply(route, "yes")
    scope = pending_scope(card.router)
    seen: list[Any] = []
    resume = Router.resume

    def spy(self: Router, pending: Any, **kw: Any) -> Any:
        seen.append(match_pending(card.store, messages, pending_id=extra.get("pending_id"), scope=scope))
        seen.append(match_pending(card.store, card.reply("prefix", "ok")[0], scope=scope))
        return resume(self, pending, **kw)

    monkeypatch.setattr(Router, "resume", spy)
    decision = decide_turn(card.router, messages, store=card.store, **extra)
    assert decision.outcome.value == "execute" and seen == [None, None]


async def test_the_async_turn_consumes_the_card_before_resuming(monkeypatch: pytest.MonkeyPatch) -> None:
    card = Card()
    messages, extra = card.reply("pending_id", "yes")
    seen: list[int] = []
    aresume = Router.aresume

    async def spy(self: Router, pending: Any, **kw: Any) -> Any:
        seen.append(cards(card.store))
        return await aresume(self, pending, **kw)

    monkeypatch.setattr(Router, "aresume", spy)
    decision = await adecide_turn(card.router, messages, store=card.store, **extra)
    assert decision.outcome.value == "execute" and seen == [0]
    again = await adecide_turn(card.router, card.reply("prefix", "yes")[0], store=card.store)
    assert again.outcome.value != "execute" and len(card.backend.requests) == 2


# --------------------------------------------------------------------------------------------------------------------
# A twin that lands after the reply; the length of a card's record
# --------------------------------------------------------------------------------------------------------------------


class _Gate:
    """Wraps a backend: the ``adecide`` after each event queued in :attr:`holds` waits until that event is set (an
    ask whose Jev call is still in flight). :attr:`entered` counts the calls that reached the backend."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.model = inner.model
        self.name = inner.name
        self.holds: list[asyncio.Event] = []
        self.entered = 0

    def decide(self, request: Any) -> Any:
        return self.inner.decide(request)

    async def adecide(self, request: Any) -> Any:
        self.entered += 1
        if self.holds:
            await self.holds.pop(0).wait()
        return await self.inner.adecide(request)


def _answer(
    history: list[dict[str, Any]], card: dict[str, Any], route: str, text: str
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """A reply to ``card`` (an assistant message with ``x_jev``) by a route, as :meth:`Card.reply`."""
    echoed: dict[str, Any] = {"role": "assistant", "content": card["content"]}
    extra: dict[str, Any] = {}
    if route == "x_jev":
        echoed["x_jev"] = card["x_jev"]
    elif route == "pending_id":
        echoed, extra = {"role": "assistant", "content": "(card)"}, {"pending_id": card["x_jev"]["pending_id"]}
    return [*history, echoed, {"role": "user", "content": text}], extra


@pytest.mark.parametrize("again", ["prefix", "x_jev:a", "x_jev:b", "pending_id:a", "pending_id:b"])
@pytest.mark.parametrize("text", ["yes", "cancel"])
@pytest.mark.parametrize("first", ROUTES)
async def test_a_twin_that_lands_after_the_reply_is_never_resumed(first: str, text: str, again: str) -> None:
    """A double submit whose second ask is still waiting on Jev when the user answers the first card: the reply
    consumes card A, then the second ask returns twin B (the same text, another ``pending_id``). B is not stored, so
    no later reply resumes it, by any route: a retry of the reply, or a reply naming B, is a fresh turn. Before the
    fix B was stored with nothing to link to, and a retried "yes" executed ``send_email`` again under another call id
    and idempotency key with no Jev call (a cancel was undone the same way)."""
    router, backend = scenario_router(scripts.R2)
    gate = _Gate(backend)
    router.backend = gate
    store = InMemoryPendingStore()
    history = scenario_messages(scripts.R2_REQUEST, history=True)
    now = router.context.now
    assert now is not None
    a = (await adecide_turn(router, history, store=store)).to_openai_message()
    released = asyncio.Event()
    gate.holds.append(released)
    later = router.context.model_copy(update={"now": now + timedelta(seconds=5)})
    second = asyncio.create_task(adecide_turn(router, history, store=store, context=later))
    while gate.entered < 2:
        await asyncio.sleep(0)
    messages, extra = _answer(history, a, first, text)
    done = await adecide_turn(router, messages, store=store, **extra)
    assert done.outcome.value == ("execute" if text == "yes" else "abstain") and len(backend.requests) == 1
    released.set()
    b = (await second).to_openai_message()
    assert b["x_jev"]["outcome"] == "confirm" and b["content"] == a["content"]
    assert b["x_jev"]["pending_id"] != a["x_jev"]["pending_id"]
    assert cards(store) == 0 and len(backend.requests) == 2  # the late twin was not stored
    kind, _, which = again.partition(":")
    messages, extra = _answer(history, b if which == "b" else a, kind, "yes")
    retried = await adecide_turn(router, messages, store=store, **extra)
    assert retried.outcome.value != "execute" and not retried.to_openai_message().get("tool_calls")
    assert len(backend.requests) == 3  # a fresh turn


def test_a_conversation_asked_again_after_its_card_was_consumed_resumes_once() -> None:
    """The consumption mark stops only a turn that was already deciding when the card was consumed: the same
    conversation asked afterwards (a later ``now``, another ``pending_id``) raises a card that a click executes once."""
    card = Card()
    assert _executed(card.click("prefix", "yes")) and len(card.backend.requests) == 1
    b = card.twin()
    assert cards(card.store) == 2 and len(card.backend.requests) == 2
    assert _executed(card.click("x_jev", "yes", card=b)) and len(card.backend.requests) == 2
    assert not _executed(card.click("prefix", "yes")) and len(card.backend.requests) == 3


def _with_id(decision: Any, pending_id: str) -> Any:
    assert decision.pending is not None
    return decision.model_copy(update={"pending": decision.pending.model_copy(update={"pending_id": pending_id})})


def test_a_conversation_asked_many_times_gives_each_card_a_few_keys() -> None:
    """The same conversation asked N times (a retry loop, regenerate) gives N cards at one prefix key. Each card
    records its own two keys and links to the card it replaced where that card still lives, so no record grows with
    N, and one reply still consumes all N. Before, each card recorded every key of the chain (card N about N keys,
    O(N^2) across the store)."""
    store = InMemoryPendingStore()
    router, _ = scenario_router(scripts.R2)
    base = _decision(router, "pnd_0")
    same = [{"role": "user", "content": "a"}]
    keys = [remember(store, same, _with_id(base, f"pnd_{i}"), scope="me") for i in range(40)]
    held = [p for p, _ in store._items.values()]
    assert len(held) == 41 and max(len(p.state[KEYS_STATE]) for p in held) <= 4
    last = store.get(keys[-1][1])
    assert last is not None and last.pending_id == "pnd_39"
    forget(store, PendingMatch(pending=last, reply="yes", via="prefix", prefix=keys[-1][1]))
    assert cards(store) == 0


def test_a_card_that_lives_nowhere_else_hands_its_links_to_its_replacement() -> None:
    """G and H are twins at prefix P1 (H links to G's ``pending_id`` key). X has H's ``pending_id`` behind another
    conversation (P2), so it takes H's ``pending_id`` key and links to P1, where H still lives. N, another twin at P1,
    then replaces H at its last key: H lives nowhere, so N takes over H's links (G's and X's keys). Consuming N
    consumes G, H's id holder X and N, and no reply naming G resumes it."""
    store = InMemoryPendingStore()
    router, _ = scenario_router(scripts.R2)
    base = _decision(router, "pnd_g")
    one, two = [{"role": "user", "content": "one"}], [{"role": "user", "content": "two"}]
    g = remember(store, one, _with_id(base, "pnd_g"), scope="me")
    h = remember(store, one, _with_id(base, "pnd_h"), scope="me")
    x = remember(store, two, _with_id(base, "pnd_h"), scope="me")
    n = remember(store, one, _with_id(base, "pnd_n"), scope="me")
    assert g[1] == h[1] == n[1] and x[0] == h[0] and cards(store) == 5  # pnd_g, pnd_h (X), pnd_n, P1 (N), P2 (X)
    held = store.get(n[1])
    assert held is not None and {g[0], h[0]} <= set(held.state[KEYS_STATE])
    forget(store, PendingMatch(pending=held, reply="yes", via="prefix", prefix=n[1]))
    assert cards(store) == 0


# --------------------------------------------------------------------------------------------------------------------
# Consumption marks outlive the store's ttl; a twin behind another conversation; records keep four keys
# --------------------------------------------------------------------------------------------------------------------


@functools.cache
def _r2_card() -> Any:
    """One R2 confirm decision, decided once (each test gives it its own ``pending_id`` with :func:`_with_id`)."""
    router, _ = scenario_router(scripts.R2)
    return _decision(router, "pnd_r2")


def _resumed(
    router: Router, store: InMemoryPendingStore, conversation: list[dict[str, Any]], *, pending_id: str | None = None
) -> Pending | None:
    """The card a reply to ``conversation`` (echoing the R2 card text, and naming ``pending_id`` when given) claims
    and consumes, as :func:`decide_turn` does before it resumes; ``None`` when the reply would compile a fresh turn."""
    text = _r2_card().to_openai_message()["content"]
    messages = [*conversation, {"role": "assistant", "content": text}, {"role": "user", "content": "yes"}]
    match = pending_module._match(router, messages, "auto", store, pending_id, "me")
    return None if match is None else match.pending


def test_a_consumption_mark_outlives_a_store_ttl_shorter_than_the_turn() -> None:
    """``jevtools serve`` builds its store with ``ttl = pending_ttl_s``. With a short one (here 1 s) and a twin whose
    Jev call outlasts it, the twin still lands after the reply consumed card A and is not stored: the mark is kept
    ``PENDING_TTL`` whatever the store's ttl. Before the fix the mark expired with the ttl, ``remember`` found no
    mark, as when the turn started, and stored the twin, so a retried reply executed the call a second time."""
    clock = [datetime.now(timezone.utc)]
    store = InMemoryPendingStore(ttl=timedelta(seconds=1), clock=lambda: clock[0])
    router, _ = scenario_router(scripts.R2)
    conversation = [{"role": "user", "content": "one"}]
    remember(store, conversation, _with_id(_r2_card(), "pnd_a"), scope="me", mark=ask_mark(store, conversation, "me"))
    mark = ask_mark(store, conversation, "me")  # the twin's turn starts deciding
    held = _resumed(router, store, conversation)
    assert held is not None and held.pending_id == "pnd_a"
    clock[0] += timedelta(seconds=2)  # the twin's Jev call outlasts the store's ttl
    assert asked_key(conversation, "me") in store
    assert remember(store, conversation, _with_id(_r2_card(), "pnd_b"), scope="me", mark=mark) == []
    assert cards(store) == 0 and _resumed(router, store, conversation) is None
    clock[0] += PENDING_TTL
    assert asked_key(conversation, "me") not in store and consumed_key("pnd_a", "me") not in store


def test_a_turn_that_ran_longer_than_a_mark_is_kept_stores_no_card() -> None:
    """A turn that decided for ``PENDING_TTL`` or longer may have outlived the mark of a twin consumed meanwhile, so
    a missing mark proves nothing: its card is not stored (fail closed; a reply compiles a fresh turn). A turn
    shorter than that stores its card."""
    store = InMemoryPendingStore()
    router, _ = scenario_router(scripts.R2)
    conversation = [{"role": "user", "content": "one"}]
    mark = ask_mark(store, conversation, "me")
    long_ago = replace(mark, taken_at=mark.taken_at - PENDING_TTL)
    assert remember(store, conversation, _with_id(_r2_card(), "pnd_a"), scope="me", mark=long_ago) == []
    assert len(store) == 0
    a_while_ago = replace(mark, taken_at=mark.taken_at - PENDING_TTL + timedelta(minutes=1))
    assert len(remember(store, conversation, _with_id(_r2_card(), "pnd_a"), scope="me", mark=a_while_ago)) == 2


@pytest.mark.parametrize("first", ["pending_id", "prefix"])
def test_a_twin_behind_another_conversation_that_lands_after_the_reply_is_never_resumed(first: str) -> None:
    """The other kind of twin: card B has card A's ``pending_id`` behind another conversation. When B's turn was
    still deciding as the reply consumed A, B is not stored, so a retried reply naming that ``pending_id`` is a fresh
    turn. Before the fix the mark sat under A's conversation only, B's turn checked its own, B was stored, and the
    retried reply resumed it (the call a second time). B's conversation asked after the reply raises a card that
    resumes once."""
    store = InMemoryPendingStore()
    router, _ = scenario_router(scripts.R2)
    one, two = [{"role": "user", "content": "one"}], [{"role": "user", "content": "two"}]
    remember(store, one, _with_id(_r2_card(), "pnd_x"), scope="me", mark=ask_mark(store, one, "me"))
    mark = ask_mark(store, two, "me")  # B's turn starts deciding
    held = _resumed(router, store, one, pending_id="pnd_x" if first == "pending_id" else None)
    assert held is not None and held.pending_id == "pnd_x"
    assert remember(store, two, _with_id(_r2_card(), "pnd_x"), scope="me", mark=mark) == []
    assert cards(store) == 0 and _resumed(router, store, one, pending_id="pnd_x") is None

    later = ask_mark(store, two, "me")
    assert len(remember(store, two, _with_id(_r2_card(), "pnd_x"), scope="me", mark=later)) == 2
    again = _resumed(router, store, two, pending_id="pnd_x")
    assert again is not None and again.state[pending_module.ASKED_STATE] == asked_key(two, "me")
    assert _resumed(router, store, one, pending_id="pnd_x") is None and cards(store) == 0


def test_cards_sharing_a_pending_id_across_conversations_keep_four_keys() -> None:
    """Each round, a card of another conversation takes the main card's ``pending_id``, then the main conversation is
    asked again (another ``pending_id``, the same text). The replaced main card lives nowhere else, so its
    replacement takes over its links. Before the fix it took all of them plus one, so the record grew by one key a
    round (N rounds: N + 2 keys, O(N^2) time in all). Now no record exceeds four keys and the store holds a few cards
    whatever N: the cards beyond ``MAX_LINKS`` links are dropped, and one reply leaves no card of the chain."""
    store = InMemoryPendingStore()
    router, _ = scenario_router(scripts.R2)
    main = [{"role": "user", "content": "main"}]
    keys = remember(store, main, _with_id(_r2_card(), "pnd_0"), scope="me")
    for i in range(60):
        remember(store, [{"role": "user", "content": f"other {i}"}], _with_id(_r2_card(), f"pnd_{i}"), scope="me")
        keys = remember(store, main, _with_id(_r2_card(), f"pnd_{i + 1}"), scope="me")
        assert max(len(p.state[KEYS_STATE]) for p, _ in store._items.values()) <= 2 + MAX_LINKS
        assert cards(store) <= 7
    held = store.get(keys[1])
    assert held is not None and held.pending_id == "pnd_60"
    forget(store, PendingMatch(pending=held, reply="yes", via="prefix", prefix=keys[1]))
    assert cards(store) == 0
