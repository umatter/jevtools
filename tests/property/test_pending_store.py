"""Property tests of the pending store (docs/SPEC.md §7.2.4; DECISIONS "§7.2.4 consumed pending cards", "§7.2.4 late
twins", "§7.2.4 length of a card's key record").

The §13 R2 router never gives two conversations one ``pending_id`` (the conversation enters the id), so the serve
properties in ``test_proxy.py`` cannot reach the twins that share a ``pending_id`` across conversations. These drive
``adapters.pending`` directly, with ``pending_id``s drawn from a small pool so that they collide: asks that return at
once, asks still deciding (``ask_mark`` taken, ``remember`` later) and replies by prefix or by ``pending_id``, under the
store's lock as ``decide_turn`` runs them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from hypothesis import event, given, note, settings
from hypothesis import strategies as st

from jevtools.adapters import pending as P
from jevtools.decision import Pending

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
