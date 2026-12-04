"""Consumed pending cards (spec §7.2.4; DECISIONS "§7.2.4 pending-store keys"): a card is stored under its
``pending_id`` key and the prefix key of the conversation the client will echo. Once a reply consumed it, by any
route, no key it was stored under resumes it again (nor a twin card of the same conversation asked twice), threads
replying at once resume it once, and forgetting it never touches another requester's entry.

Answers are scripted: nothing here is evidence about Jev's accuracy."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from jevtools.adapters import openai as jo
from jevtools.adapters.pending import (
    InMemoryPendingStore,
    PendingMatch,
    adecide_turn,
    decide_turn,
    forget,
    match_pending,
    pending_key,
    pending_scope,
    prefix_key,
    remember,
)
from jevtools.decision import Pending
from jevtools.router import Router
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
    assert len(card.store) == 0  # unreachable by every key it was stored under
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
    assert len(card.store) == 0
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
    assert len(card.store) == 2
    assert _executed(card.click("prefix", "yes")) and len(card.backend.requests) == 2
    assert not _executed(card.click("x_jev", "yes")) and len(card.backend.requests) == 3


def test_consuming_a_card_leaves_another_requesters_entries() -> None:
    """Two requesters (``jevtools serve`` principals: the same context, another scope) with the same conversation
    hold the same card text and ``pending_id`` under their own keys. Consuming one's card by ``pending_id`` deletes
    all of its keys and none of the other's, which the other still resumes with a click."""
    router, backend = scenario_router(scripts.R2)
    store = InMemoryPendingStore()
    history = scenario_messages(scripts.R2_REQUEST, history=True)
    alice = decide_turn(router, history, store=store, scope="alice")
    bob = decide_turn(router, history, store=store, scope="bob")
    assert alice.pending_id == bob.pending_id and len(store) == 4
    widget = [*history, {"role": "assistant", "content": "(card)"}, {"role": "user", "content": "yes"}]
    done = decide_turn(router, widget, store=store, scope="alice", pending_id=alice.pending_id)
    assert done.outcome.value == "execute" and len(backend.requests) == 2
    assert pending_key(str(bob.pending_id), "bob") in store
    assert prefix_key([*history, bob.to_openai_message()], "bob") in store and len(store) == 2
    echoed = [*history, bob.to_openai_message(), {"role": "user", "content": "yes"}]
    assert decide_turn(router, echoed, store=store, scope="bob").outcome.value == "execute"
    assert len(backend.requests) == 2 and len(store) == 0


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
    assert len(store) == 0

    x1 = remember(store, [{"role": "user", "content": "x1"}], _decision(router, "pnd_x"), scope="me")
    x2 = remember(store, [{"role": "user", "content": "x2"}], _decision(router, "pnd_x"), scope="me")
    assert x1[0] == x2[0] and len(store) == 3
    first = store.get(x1[1])
    assert first is not None
    forget(store, PendingMatch(pending=first, reply="yes", via="prefix", prefix=x1[1]))
    assert len(store) == 0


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
    assert len(card.backend.requests) == 2 and len(card.store) == 0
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
    assert store.items == {} and len(backend.requests) == 1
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
        seen.append(len(card.store))
        return await aresume(self, pending, **kw)

    monkeypatch.setattr(Router, "aresume", spy)
    decision = await adecide_turn(card.router, messages, store=card.store, **extra)
    assert decision.outcome.value == "execute" and seen == [0]
    again = await adecide_turn(card.router, card.reply("prefix", "yes")[0], store=card.store)
    assert again.outcome.value != "execute" and len(card.backend.requests) == 2
