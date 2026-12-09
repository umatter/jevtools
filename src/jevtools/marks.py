"""What a pending store keeps beside its cards, and the lock that makes a store's reads and writes one step (spec
§7.2.4; DECISIONS "§7.2.4 pending cards across processes").

A :class:`~jevtools.adapters.pending.PendingStore` holds two kinds of entries: **cards** (the pending handles
:func:`~jevtools.adapters.pending.remember` stores) and **marks**, which are never resumed, linked or consumed as cards.
Every mark holds :data:`CONSUMED_STATE` in its ``state`` (that is how a store, and every reader, tells it from a card)
and :data:`MARK_STATE`, its kind:

- ``consumed``: a consumed card's conversation and ``pending_id`` (:mod:`jevtools.adapters.pending`);
- ``call``: the live cards of one call (scope, tool and a digest of the real arguments, keyed with the router's
  ``id_key``) and when a card of it was last consumed;
- ``sequence``: one counter per store that orders consumptions and the start of turns without a clock (it never
  expires: :data:`NEVER`);
- ``spent``, ``resuming``, ``router_call``: a router's spent ids, the resume it is running and the live cards of a
  call, shared by every router given the same ``pending_store`` (:class:`SharedCards`).

A store keeps a mark until its ``expires_at``, and at least :data:`~jevtools.decision.PENDING_TTL` after it was put,
whatever shorter lifetime it gives cards, and never evicts one before then. A store shared by several processes also
defines ``atomic()``: :func:`store_lock` enters it around every sequence of reads and writes, so that matching,
claiming, consuming and remembering a card, and a router's claim, are each one step for every process sharing it.
"""

from __future__ import annotations

import secrets
import threading
import weakref
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from jevtools.canonical import canonical_str, sha256_of
from jevtools.decision import PENDING_TTL, Pending
from jevtools.errors import PendingClaimedError, PendingSpentError
from jevtools.redact import secret_tag

SCOPE_STATE = "adapter_scope"
"""``Pending.state`` key of the scope a stored entry belongs to."""

CONSUMED_STATE = "adapter_consumed"
"""``Pending.state`` key every mark holds (a card never does): for a consumption mark, a fresh token per consumption,
whose ``created_at`` is when the card was consumed. A turn that was already running when a mark of its conversation
changed, or when a card with its card's ``pending_id`` or of its call was consumed, raises a late twin of the consumed
card, which :func:`~jevtools.adapters.pending.remember` does not store."""

MARK_STATE = "adapter_mark"
"""``Pending.state`` key of a mark's kind (``consumed``, ``call``, ``sequence``, ``spent``, ``resuming``,
``router_call``). Marks written before it existed (consumption marks) carry none."""

SEQ_STATE = "adapter_seq"
"""``Pending.state`` key of the store's sequence number at a consumption (in a consumption mark and a call mark), in a
store with ``atomic()``. A turn records the number when it starts (:class:`~jevtools.adapters.pending.AskMark`), and a
consumption numbered higher came after it without asking any clock. The marks that carry the number still expire by
the clock of the worker that reads them, so a late twin is caught while the workers' clocks agree within
:data:`~jevtools.decision.PENDING_TTL` less the twin turn's duration (DECISIONS "§7.2.4 pending cards across
processes")."""

MAX_CALL_CARDS = 8
"""The most live cards one call mark lists. A ninth card of one call drops the oldest listed (fail closed: deleted,
or spent in a router; a reply to it compiles a fresh turn)."""


class _Store(Protocol):
    def get(self, key: str) -> Pending | None: ...

    def put(self, key: str, pending: Pending) -> None: ...

    def delete(self, key: str) -> None: ...


# --------------------------------------------------------------------------------------------------------------------
# The lock
# --------------------------------------------------------------------------------------------------------------------

_LOCKS: weakref.WeakKeyDictionary[Any, threading.RLock] = weakref.WeakKeyDictionary()
_LOCKS_LOCK = threading.Lock()
_FALLBACK = threading.RLock()
"""The lock of a store that cannot key :data:`_LOCKS` (no weak reference, or no hash)."""
_HELD = threading.local()
"""Per thread: the ids of the stores whose ``atomic()`` this thread is inside (it is entered once, never nested)."""


def _lock_of(store: Any) -> threading.RLock:
    with _LOCKS_LOCK:
        try:
            lock = _LOCKS.get(store)
            if lock is None:
                lock = _LOCKS[store] = threading.RLock()
            return lock
        except TypeError:
            return _FALLBACK


def shared(store: Any) -> bool:
    """Whether ``store`` defines ``atomic()``: a critical section across every process sharing it."""
    return callable(getattr(store, "atomic", None))


@contextmanager
def store_lock(store: Any) -> Iterator[None]:
    """Hold ``store`` for a sequence of reads and writes: a lock per store within this process, and the store's own
    ``atomic()`` (when it defines one) across processes. Re-entrant within a thread: ``atomic()`` is entered by the
    outermost holder only, so a store need not make it re-entrant."""
    with _lock_of(store):
        held: set[int] = getattr(_HELD, "ids", None) or set()
        _HELD.ids = held
        if id(store) in held or not shared(store):
            yield
            return
        held.add(id(store))
        try:
            with store.atomic():
                yield
        finally:
            held.discard(id(store))


# --------------------------------------------------------------------------------------------------------------------
# Marks
# --------------------------------------------------------------------------------------------------------------------


def is_mark(held: Pending | None, kind: str | None = None) -> bool:
    """Whether ``held`` is a mark (of ``kind``, when given)."""
    if held is None or CONSUMED_STATE not in held.state:
        return False
    return kind is None or held.state.get(MARK_STATE) == kind


def new_mark(
    kind: str,
    *,
    now: datetime,
    scope: str | None = None,
    token: str | None = None,
    pending_id: str = "",
    decision_id: str = "",
    ballot_sha256: str = "",
    expires_at: datetime | None = None,
    fields: Mapping[str, Any] | None = None,
) -> Pending:
    """A mark of ``kind`` put at ``now`` holding ``fields`` in its state: a fresh token unless ``token`` is given
    (``""`` for a mark that records no consumption), kept until ``expires_at`` (default ``now + PENDING_TTL``)."""
    state: dict[str, Any] = {CONSUMED_STATE: secrets.token_hex(8) if token is None else token, MARK_STATE: kind}
    if scope is not None:
        state[SCOPE_STATE] = scope
    state.update(fields or {})
    return Pending(pending_id=pending_id or kind, decision_id=decision_id, ballot_sha256=ballot_sha256, created_at=now,
                   expires_at=expires_at if expires_at is not None else now + PENDING_TTL, state=state)  # fmt: skip


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


SEQUENCE_KEY = sha256_of({"sequence": "store"})
"""The store key of the store's sequence counter, which no card, consumption or call key equals. One counter for the
whole store (consumptions of every scope are serialized by ``atomic()`` anyway), kept until :data:`NEVER`."""

NEVER = datetime(9999, 1, 1, tzinfo=timezone.utc)
"""The ``expires_at`` of the sequence counter. A counter that expired by one reader's clock (a worker whose clock runs
ahead by :data:`PENDING_TTL` or more) restarted at zero there and numbered a later consumption at or below a turn's
start, so the late twin of the consumed card was stored; the counter never expires instead (one entry per store)."""


def current_seq(store: _Store) -> int:
    """The store's sequence number now (``0`` before any consumption). Call under :func:`store_lock`."""
    held = store.get(SEQUENCE_KEY)
    value = held.state.get(SEQ_STATE) if is_mark(held, "sequence") and held is not None else 0
    return value if isinstance(value, int) else 0


def next_seq(store: _Store) -> int:
    """Number a consumption (under :func:`store_lock`): one more than the counter, which is put back."""
    seq = current_seq(store) + 1
    store.put(SEQUENCE_KEY, new_mark("sequence", now=_utcnow(), token="", expires_at=NEVER, fields={SEQ_STATE: seq}))
    return seq


def consumed_after(held: Pending, seq: int | None, taken_at: datetime) -> bool:
    """Whether the consumption ``held`` records came after a turn that started at sequence number ``seq`` (clock time
    ``taken_at``): by the sequence when both carry one, else by the clock (``created_at`` at or after ``taken_at``),
    which orders exactly within one process only."""
    recorded = held.state.get(SEQ_STATE)
    if seq is not None and isinstance(recorded, int):
        return recorded > seq
    return held.created_at >= taken_at


# --------------------------------------------------------------------------------------------------------------------
# A router's spent ids and claims, shared through a store
# --------------------------------------------------------------------------------------------------------------------

SPENT_STATE = "adapter_spent"
"""``Pending.state`` key of a spent mark: the id of the card that replaced the spent one."""

CALL_IDS_STATE = "adapter_call_ids"
"""``Pending.state`` key of a router call mark: the pending ids of the live cards of the call."""

RESUMING_STATE = "adapter_resuming"
"""``Pending.state`` key of a router call mark: the pending id a resume is running for (``None``: none)."""


class SharedCards:
    """What a :class:`~jevtools.router.Router` keeps in its ``pending_store``, so that every router sharing the store
    (workers in several processes, a restart) holds it too (DECISIONS "§7.2.4 pending cards across processes"):

    - the ids it spent (a card a reply brought back, the other cards of a call one card of which was answered), under
      :meth:`spent_key`: a kept handle of a spent card is refused by every router, not only the one that spent it;
    - the resume running for a pending id (:meth:`resuming_key`): a second resume of it, in any router, is refused;
    - the live cards of each call (:meth:`call_key`: requester, tool and a digest of the real arguments, under an HMAC
      with the router's ``id_key``): claiming one card spends every other, whichever router raised it, and a resume of
      one is refused while another card of its call is being resumed.

    Every mark is kept :data:`PENDING_TTL`, as long as the card it refers to can live. Each method holds the store
    (:func:`store_lock`) for its reads and writes."""

    def __init__(self, store: _Store, id_key: bytes) -> None:
        self.store = store
        self.id_key = id_key

    @staticmethod
    def spent_key(pending_id: str) -> str:
        return sha256_of({"spent": pending_id})

    @staticmethod
    def resuming_key(pending_id: str) -> str:
        return sha256_of({"resuming": pending_id})

    def call_key(self, call: Sequence[str]) -> str:
        """The store key of a call ``(requester_sha256, tool, arguments digest)``: an HMAC under the router's
        ``id_key``, so the key is no hash a guess of the arguments (a secret among them) can be checked against."""
        return secret_tag(self.id_key, canonical_str({"router_call": list(call)}))

    def status(self, pending_id: str) -> tuple[bool, str | None]:
        """``(known, replaced_by)``: whether the store holds a spent mark of ``pending_id`` at all, and the id of the
        card that replaced it (``None`` for a card raised again after it was spent: :meth:`revive`). Every change a
        router makes to its own spent ids is written here too, so a mark found here is never older than the router's
        own record and overrides it; a router falls back on its own record only when the store holds none."""
        with store_lock(self.store):
            held = self.store.get(self.spent_key(pending_id))
        if not is_mark(held, "spent") or held is None:
            return False, None
        value = held.state.get(SPENT_STATE)
        return True, value if isinstance(value, str) else None

    def spent(self, pending_id: str) -> str | None:
        """The id of the card that replaced ``pending_id``, when a router sharing the store spent it."""
        return self.status(pending_id)[1]

    def spend(self, pending_id: str, replaced_by: str) -> str | None:
        """Mark ``pending_id`` spent, replaced by ``replaced_by``; returns the card it was replaced by before (the
        chain a router follows), if any."""
        with store_lock(self.store):
            before = self.spent(pending_id)
            self.store.put(self.spent_key(pending_id),
                           new_mark("spent", now=_utcnow(), fields={SPENT_STATE: replaced_by}))  # fmt: skip
            return before

    def revive(self, pending_id: str) -> str | None:
        """``pending_id`` was raised again (the same decision): it is live, and the card that replaced it, returned,
        is to be spent. The spent mark is replaced by a revived one (no successor), kept as long, so that a router
        that spent ``pending_id`` itself reads the store's newer word over its own record (:meth:`status`)."""
        with store_lock(self.store):
            known, before = self.status(pending_id)
            if known:
                self.store.put(self.spent_key(pending_id), new_mark("spent", now=_utcnow(), fields={SPENT_STATE: None}))
            return before

    def _call(self, call: Sequence[str]) -> tuple[list[str], str | None]:
        held = self.store.get(self.call_key(call))
        if not is_mark(held, "router_call") or held is None:
            return [], None
        ids = held.state.get(CALL_IDS_STATE)
        resuming = held.state.get(RESUMING_STATE)
        return ([i for i in ids if isinstance(i, str)] if isinstance(ids, list) else [],
                resuming if isinstance(resuming, str) else None)  # fmt: skip

    def _put_call(self, call: Sequence[str], ids: Sequence[str], resuming: str | None) -> None:
        fields = {CALL_IDS_STATE: list(ids), RESUMING_STATE: resuming}
        self.store.put(self.call_key(call), new_mark("router_call", now=_utcnow(), token="", fields=fields))

    def register(self, pending_id: str, call: Sequence[str]) -> list[str]:
        """Record ``pending_id`` as a live card of ``call``; returns the cards listed beyond :data:`MAX_CALL_CARDS`,
        which the router spends."""
        with store_lock(self.store):
            ids, resuming = self._call(call)
            ids = [i for i in ids if i != pending_id and self.spent(i) is None] + [pending_id]
            dropped, ids = ids[:-MAX_CALL_CARDS], ids[-MAX_CALL_CARDS:]
            self._put_call(call, ids, resuming)
            return dropped

    def claim(self, pending_id: str, call: Sequence[str] | None) -> tuple[str, list[str]]:
        """Claim ``pending_id`` for a resume: :class:`~jevtools.errors.PendingSpentError` when a router sharing the
        store spent it, :class:`~jevtools.errors.PendingClaimedError` when one is resuming it or another card of its
        call (both ``KeyError`` subclasses). Returns the claim's token and the other live cards of the call, which the
        router spends. A spent refusal does not name the card that replaced it: the id may be another requester's, whose
        scope the resuming router could not check (it names it only after checking a handle, ``Router._claimed``)."""
        with store_lock(self.store):
            if self.spent(pending_id) is not None:
                raise PendingSpentError(f"pending {pending_id!r} was answered, or another card of its call was",
                                        pending_id=pending_id)  # fmt: skip
            if is_mark(self.store.get(self.resuming_key(pending_id)), "resuming"):
                raise PendingClaimedError(f"pending {pending_id!r} is being resumed; resume the decision that resume "
                                          "returns", pending_id=pending_id)  # fmt: skip
            siblings: list[str] = []
            if call is not None:
                ids, resuming = self._call(call)
                if resuming not in (None, pending_id) and is_mark(self.store.get(self.resuming_key(str(resuming))),
                                                                  "resuming"):  # fmt: skip
                    raise PendingClaimedError(f"another card of the call {pending_id!r} shows is being resumed",
                                              pending_id=pending_id, sibling=True)  # fmt: skip
                siblings = [i for i in ids if i != pending_id]
                self._put_call(call, [pending_id], pending_id)
            token = secrets.token_hex(8)
            self.store.put(self.resuming_key(pending_id), new_mark("resuming", now=_utcnow(), token=token))
            return token, siblings

    def release(self, pending_id: str, call: Sequence[str] | None, token: str) -> None:
        """End the resume ``claim`` returned ``token`` for."""
        with store_lock(self.store):
            held = self.store.get(self.resuming_key(pending_id))
            if is_mark(held, "resuming") and held is not None and held.state.get(CONSUMED_STATE) == token:
                self.store.delete(self.resuming_key(pending_id))
            if call is not None:
                ids, resuming = self._call(call)
                if resuming == pending_id:
                    self._put_call(call, ids, None)


def expires_with(*held: Pending, now: datetime, ttl: timedelta = PENDING_TTL) -> datetime:
    """The latest of the entries' ``expires_at`` and ``now + ttl``: how long a mark about them is kept."""
    return max([now + ttl, *(h.expires_at for h in held)])


__all__ = [
    "CALL_IDS_STATE",
    "CONSUMED_STATE",
    "MARK_STATE",
    "MAX_CALL_CARDS",
    "RESUMING_STATE",
    "NEVER",
    "SCOPE_STATE",
    "SEQUENCE_KEY",
    "SEQ_STATE",
    "SPENT_STATE",
    "SharedCards",
    "consumed_after",
    "current_seq",
    "expires_with",
    "is_mark",
    "new_mark",
    "next_seq",
    "shared",
    "store_lock",
]
