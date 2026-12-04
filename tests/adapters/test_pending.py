"""Consumed pending cards (spec §7.2.4; DECISIONS "§7.2.4 pending-store keys"): a card is stored under its
``pending_id`` key and the prefix key of the conversation the client will echo. Once a reply consumed it, by any
route, no key it was stored under resumes it again, and forgetting it never touches another requester's entry or
another card.

Answers are scripted: nothing here is evidence about Jev's accuracy."""

from __future__ import annotations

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

    def reply(self, route: str, text: str, *, context: Any = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        echoed: dict[str, Any] = {"role": "assistant", "content": self.card["content"]}
        extra: dict[str, Any] = {}
        if route == "x_jev":
            echoed["x_jev"] = self.card["x_jev"]
        elif route == "pending_id":
            echoed = {"role": "assistant", "content": "(card shown as a widget)"}
            extra = {"pending_id": self.card["x_jev"]["pending_id"]}
        return [*self.history, echoed, {"role": "user", "content": text}], extra

    def click(self, route: str, text: str, *, context: Any = None) -> dict[str, Any]:
        messages, extra = self.reply(route, text)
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


def test_forget_deletes_only_entries_that_hold_the_consumed_handle() -> None:
    """A request can point at card A by ``pending_id`` while its own prefix is the key of another card B of the
    same requester: resuming A deletes A's keys and leaves B. An entry that another requester's card took over
    under one of A's keys stays too."""
    store = InMemoryPendingStore()
    router, _ = scenario_router(scripts.R2)
    a = remember(store, [{"role": "user", "content": "a"}], _decision(router, "pnd_a"), scope="me")
    b = remember(store, [{"role": "user", "content": "b"}], _decision(router, "pnd_b"), scope="me")
    held = store.get(a[0])
    assert held is not None and len(store) == 4
    forget(store, PendingMatch(pending=held, reply="yes", via="pending_id", prefix=b[1]))
    assert all(key not in store for key in a) and all(key in store for key in b)

    other = _handle("pnd_c").model_copy(update={"state": {"adapter_scope": "them"}})
    store.put(b[1], other)  # not B any more, and not "me"'s
    held_b = store.get(b[0])
    assert held_b is not None
    forget(store, PendingMatch(pending=held_b, reply="yes", via="pending_id", prefix=b[1]))
    assert b[0] not in store and store.get(b[1]) == other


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
