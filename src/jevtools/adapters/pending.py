"""Pending CONFIRM/CLARIFY handles for stateless clients (spec §7.2.1, §7.2.4).

A drop-in client (OpenAI SDK, LangChain, Pydantic AI, the ``jevtools serve`` proxy) sends the whole conversation on
every request and knows nothing about :class:`~jevtools.decision.Pending`. When a decision ends in ``confirm`` or
``clarify``, the adapter stores its pending handle in a :class:`PendingStore` under **two** keys:

1. the ``pending_id`` (``x_jev.pending_id`` on the assistant message, for clients that echo it), stored as
   :func:`pending_key` (the id with the scope mixed in, so two requesters whose identical conversations derive the
   same id each keep their own entry);
2. the **prefix hash** ``sha256(canonical([scope, *messages[0..k]]))``: the conversation up to and including the
   assistant prompt message ``k``. Clients echo the assistant text verbatim, so the next request's prefix reproduces
   the key without any visible marker.

Both keys are bound to the **scope** of the request that stored the handle (:func:`pending_scope`: the requester's
user, zone, locale, shareable fields, system-message setting, source contents and tool names). A request from
another scope never resumes the handle, even with an identical conversation and card text or an echoed
``pending_id``: it is a miss, and the handle stays for its own requester.

On the next request, :func:`match_pending` looks for trailing ``user`` messages after an assistant message, and
resumes (:meth:`Router.resume <jevtools.router.Router.resume>` with the reply) when either key hits. A miss (expiry,
restart, another process) simply compiles a fresh turn: the history then holds the card and the reply as
``user``-channel evidence, so the result is still correct at the cost of one round.

A handle is consumed by the reply that resumes it (a click, a cancel or a free-text round), whichever key found it,
before the resume runs. The request first **claims** it: it takes the handle out of its ``pending_id`` key, and only
the request that took it resumes it (a concurrent one that finds it gone is a miss). :func:`forget` then deletes
every entry of the same scope reachable from the handle's keys and the request's: the keys :func:`remember` stored it
under (the handle records them), the keys of the cards it replaced at one of them, and the request's own prefix and
``pending_id`` keys. A request that found the card by ``pending_id`` behind another assistant turn therefore leaves
no prefix entry behind that an echo of the card text could resume a second time, and a conversation asked twice
(two cards with the same text under one prefix key) resumes once, whichever card the reply names. The twin may also
land after the reply: consuming a card leaves a consumption mark under the conversation it answered
(:func:`asked_key`) and under its ``pending_id`` (:func:`consumed_key`), and a turn that was already deciding when a
mark of its conversation or of its card's ``pending_id`` was left stores no card (:func:`remember`), so a retried
reply compiles a fresh turn. Matching, the claim and remembering run under one lock
per store (:func:`jevtools.marks.store_lock`), so threads sharing a store never both resume a card; workers in several
processes share a store that defines ``atomic()`` (:class:`SharedPendingStore`), which the lock enters, so each of
those steps is atomic across them too.

Cards of one **call** (the requester's scope, the tool and a digest of the real arguments, under an HMAC with the
router's ``id_key``: :func:`call_key`) are linked through a call mark in the store, whichever conversation and worker
raised them: consuming one consumes every other, and a turn that was deciding when a card of its call was consumed
stores no late twin of it. In a store with ``atomic()``, consumptions and the start of turns are numbered from one
counter per store, which never expires, so their order asks no clock; the marks themselves expire by the reading
worker's clock, so a late twin is recognized while the workers' clocks agree within :data:`PENDING_TTL` less the
twin turn's duration (DECISIONS "§7.2.4 pending cards across processes").

Messages are hashed in a normalized form (``role``, text ``content``, tool calls with parsed arguments,
``tool_call_id``) so that extra fields a client adds or drops (``x_jev``, ``refusal: null``, content-part lists)
never change the key.
"""

from __future__ import annotations

import json
import threading
import weakref
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Protocol, runtime_checkable

from jevtools.canonical import canonical_str, jsonable, sha256_of
from jevtools.context import Context, Turn
from jevtools.decision import PENDING_TTL, Decision, Pending, ToolCall
from jevtools.errors import PendingScopeError
from jevtools.marks import (
    CONSUMED_STATE,
    MAX_CALL_CARDS,
    SCOPE_STATE,
    SEQ_STATE,
    consumed_after,
    current_seq,
    is_mark,
    new_mark,
    next_seq,
    shared,
    store_lock,
)
from jevtools.plan import parse_tool_choice
from jevtools.redact import ID_KEY, SECRET_MARKER, secret_tag
from jevtools.router import Router

MessageLike = Mapping[str, Any] | Turn
"""An OpenAI-style message dict (``role``, ``content``, ``tool_calls``, ``tool_call_id``, ``x_jev``) or a Turn."""


# --------------------------------------------------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------------------------------------------------


@runtime_checkable
class PendingStore(Protocol):
    """Where pending CONFIRM/CLARIFY handles live between two stateless requests (spec §7.2.4).

    Implement ``get``/``put``/``delete`` over a shared store (Redis, a database) to run several proxy workers; a
    :class:`~jevtools.decision.Pending` round-trips through ``pending.model_dump_json()`` /
    ``Pending.model_validate_json(...)``. ``get`` returns ``None`` for unknown or expired keys. A store shared by
    workers in several processes implements :class:`SharedPendingStore` as well.

    A store may also define ``take(key) -> Pending | None``, an atomic get-and-delete (Redis ``GETDEL``, a
    ``DELETE … RETURNING``). A reply claims its card with it, so that of two workers answering the same card at once
    only one resumes it. Without ``take`` the claim is a ``get`` then a ``delete``, which is atomic only within one
    process (the adapters hold a lock per store across it) or inside ``atomic()``.

    A store must keep a mark (an entry whose ``state`` holds :data:`CONSUMED_STATE`: a consumption mark, a call mark,
    a sequence counter, a router's spent mark or claim; :mod:`jevtools.marks`) until its ``expires_at``, and at least
    :data:`~jevtools.decision.PENDING_TTL` after it was put, whatever shorter lifetime it gives cards, and never evict
    one before then: a store that drops a mark early lets a turn that was deciding when its twin was consumed store
    that late twin (:func:`remember`), and forgets a spent card or a call's other cards.
    """

    def get(self, key: str) -> Pending | None: ...

    def put(self, key: str, pending: Pending) -> None: ...

    def delete(self, key: str) -> None: ...


@runtime_checkable
class SharedPendingStore(PendingStore, Protocol):
    """A :class:`PendingStore` that workers in several processes (or hosts) share. Besides ``get``/``put``/``delete``
    and keeping marks (above), it implements:

    - ``atomic()``: a context manager holding the store for a sequence of reads and writes, against every process
      sharing it (SQLite ``BEGIN IMMEDIATE``, a database transaction that locks, a Redis lock with a lease longer than
      the section). :func:`jevtools.marks.store_lock` enters it around matching and claiming a card, consuming it,
      numbering the consumption, checking and storing a new card, and a router's spent marks and claims; it is never
      nested within a thread, so it need not be re-entrant. A section that raises leaves the store as it was or with
      its writes applied in order (a rolled-back transaction, or none).
    - ``take(key)``: atomic get-and-delete.

    Handles hold a secret slot's real value: store them as secrets (encrypted at rest, never logged). The reference
    implementation is :class:`jevtools.adapters.pending_sqlite.SqlitePendingStore` (one SQLite file, several processes
    on one host); :class:`InMemoryPendingStore` implements both under a lock of its own (several threads).
    """

    def atomic(self) -> Any: ...

    def take(self, key: str) -> Pending | None: ...


_SWEEP_EVERY = timedelta(seconds=1)
"""How often, at most, :class:`InMemoryPendingStore` scans for expired entries once it holds more than
``max_entries`` keys (marks included): a store held past its bound by live marks is not scanned on every put."""


class InMemoryPendingStore:
    """The default :class:`PendingStore`: a thread-safe in-process dict with a TTL (15 min) and a size bound. It is a
    :class:`SharedPendingStore` for the threads of one process (``atomic()`` and ``take`` hold a lock of its own).

    An entry expires at the earlier of the handle's own ``expires_at`` and ``put`` time + ``ttl``, except a mark
    (:data:`CONSUMED_STATE`), which is kept until its ``expires_at`` and at least
    :data:`~jevtools.decision.PENDING_TTL` after ``put`` whatever ``ttl`` (a late twin is recognized, a spent card
    refused, only while the mark lives). ``max_entries`` bounds the keys holding a card: past it the oldest cards go,
    never a key of the card just put (a card is stored under two). Marks do not count against it and are never
    evicted before their time: they are bounded by their lifetime (a few per consumed card, each kept 15 minutes), and
    expired entries are dropped once the store holds more than ``max_entries`` keys. ``len`` counts the keys holding
    a card, :meth:`marks` the live marks.
    """

    def __init__(
        self,
        *,
        ttl: timedelta = PENDING_TTL,
        max_entries: int = 10_000,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.ttl = ttl
        self.max_entries = max_entries
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._items: OrderedDict[str, tuple[Pending, datetime]] = OrderedDict()
        self._cards: OrderedDict[str, None] = OrderedDict()
        """The keys holding a card, oldest first (``max_entries`` bounds these)."""
        self._swept = datetime.min.replace(tzinfo=timezone.utc)
        self._lock = threading.Lock()
        self._section = threading.RLock()

    @contextmanager
    def atomic(self) -> Iterator[None]:
        """Hold the store for a sequence of reads and writes against every other thread that enters ``atomic()``
        (re-entrant)."""
        with self._section:
            yield

    def get(self, key: str) -> Pending | None:
        """The pending handle stored under ``key``, or ``None`` (unknown or expired; expired entries are dropped)."""
        with self._lock:
            item = self._items.get(key)
            if item is None:
                return None
            pending, deadline = item
            if self._clock() >= deadline:
                self._pop(key)
                return None
            return pending

    def put(self, key: str, pending: Pending) -> None:
        """Store ``pending`` under ``key`` (replacing any previous entry)."""
        now = self._clock()
        mark = CONSUMED_STATE in pending.state
        if mark:
            deadline = max(pending.expires_at, now + PENDING_TTL)
        else:
            deadline = min(pending.expires_at, now + self.ttl)
        with self._lock:
            self._pop(key)
            self._items[key] = (pending, deadline)
            if not mark:
                self._cards[key] = None
            if len(self._items) > self.max_entries and now - self._swept >= _SWEEP_EVERY:
                self._swept = now
                for stale in [k for k, (_, d) in self._items.items() if now >= d and k != key]:
                    self._pop(stale)
            if len(self._cards) > self.max_entries:
                self._evict(key, pending)

    def _pop(self, key: str) -> None:
        self._items.pop(key, None)
        self._cards.pop(key, None)

    def _evict(self, keep: str, pending: Pending) -> None:
        """Bring the cards back to ``max_entries`` (under ``_lock``): the oldest go, never ``keep`` nor another key of
        the card just put (``remember`` puts a card under two keys). Marks do not count and are never evicted."""
        own = (pending.pending_id, pending.state.get(SCOPE_STATE))
        excess = len(self._cards) - self.max_entries
        for key in list(self._cards):
            if excess <= 0:
                break
            held = self._items[key][0]
            if key == keep or (held.pending_id, held.state.get(SCOPE_STATE)) == own:
                continue
            self._pop(key)
            excess -= 1

    def delete(self, key: str) -> None:
        """Forget ``key`` (no error when absent)."""
        with self._lock:
            self._pop(key)

    def take(self, key: str) -> Pending | None:
        """Atomically remove and return the handle stored under ``key`` (``None`` when unknown or expired)."""
        with self._lock:
            item = self._items.get(key)
            self._pop(key)
            if item is None or self._clock() >= item[1]:
                return None
            return item[0]

    def __len__(self) -> int:
        """The number of keys holding a card (marks are not counted)."""
        with self._lock:
            return len(self._cards)

    def marks(self) -> int:
        """The number of live marks held (they do not count against ``max_entries``)."""
        now = self._clock()
        with self._lock:
            return sum(k not in self._cards and now < d for k, (_, d) in self._items.items())

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and self.get(key) is not None


_STORES: weakref.WeakKeyDictionary[Router, InMemoryPendingStore] = weakref.WeakKeyDictionary()
_STORES_LOCK = threading.Lock()

_claim_lock = store_lock
"""Holds a store while cards are matched, claimed, consumed and remembered: a lock per store within this process, and
the store's ``atomic()`` across processes (:func:`jevtools.marks.store_lock`)."""


def default_store(router: Router) -> InMemoryPendingStore:
    """The in-memory store kept per router, used by the adapters when the host passes none."""
    with _STORES_LOCK:
        store = _STORES.get(router)
        if store is None:
            store = _STORES[router] = InMemoryPendingStore()
        return store


# --------------------------------------------------------------------------------------------------------------------
# Prefix key
# --------------------------------------------------------------------------------------------------------------------


def _role(message: MessageLike) -> str:
    if isinstance(message, Turn):
        return message.role
    role = str(message.get("role", "user"))
    return "system" if role == "developer" else role


def _text(message: MessageLike) -> str:
    if isinstance(message, Turn):
        return message.text
    return Turn.from_message({"role": "user", "content": message.get("content")}).text


def _arguments(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            canonical_str(parsed)  # NaN or Infinity: no canonical form, hashed as the text
        except ValueError:
            return raw
        return parsed
    return raw


def _call(call: Mapping[str, Any]) -> dict[str, Any]:
    function = call.get("function") or {}
    return {"id": call.get("id"), "name": function.get("name"), "arguments": _arguments(function.get("arguments"))}


def normalize_message(message: MessageLike) -> dict[str, Any]:
    """The form a message is hashed in: ``{"role", "content"}`` (text) plus ``tool_calls`` (parsed arguments)
    and ``tool_call_id`` when present. Client-side extras (``x_jev``, ``refusal``, ``name``…) are ignored."""
    doc: dict[str, Any] = {"role": _role(message), "content": _text(message)}
    if isinstance(message, Turn):
        calls: Sequence[Mapping[str, Any]] = message.tool_calls
        call_id = message.tool_call_id
    else:
        calls = message.get("tool_calls") or ()
        call_id = message.get("tool_call_id")
    if calls:
        doc["tool_calls"] = [_call(c) for c in calls]
    if call_id:
        doc["tool_call_id"] = str(call_id)
    return doc


def prefix_key(messages: Sequence[MessageLike], scope: str | None = None) -> str:
    """``sha256(canonical(messages[0..k]))`` over the normalized messages (spec §7.2.4), with the requester's
    :func:`pending_scope` mixed in front when given (``sha256(canonical([scope, *messages]))``)."""
    normalized = [normalize_message(m) for m in messages]
    return sha256_of(normalized if scope is None else [scope, *normalized])


def pending_key(pending_id: str, scope: str | None = None) -> str:
    """The store key of a ``pending_id``: the bare id without a scope, else ``sha256(canonical({"scope",
    "pending_id"}))``. A ``pending_id`` is derived from the round's content (and the router's ``scope``, when
    :func:`decide_turn` passes one), so two requesters with the same conversation can get the same id from a router
    the scope did not reach; keyed by scope, neither's card replaces or deletes the other's."""
    return pending_id if scope is None else sha256_of({"scope": scope, "pending_id": pending_id})


def asked_key(messages: Sequence[MessageLike], scope: str | None = None) -> str:
    """The store key of the conversation a turn decides (``messages`` without the card), under ``scope``:
    ``sha256(canonical({"asked", "scope"}))``, which no prefix or ``pending_id`` key equals. A consumed card leaves
    its consumption mark here (:data:`CONSUMED_STATE`)."""
    return sha256_of({"asked": [normalize_message(m) for m in messages], "scope": scope})


def consumed_key(pending_id: str, scope: str | None = None) -> str:
    """The store key of the consumption mark the cards with ``pending_id`` under ``scope`` leave:
    ``sha256(canonical({"consumed", "scope"}))``, which no prefix, ``pending_id`` or :func:`asked_key` key equals. A
    card with the same ``pending_id`` behind another conversation is a twin too, and a turn that raises one after the
    first was consumed stores nothing (:func:`remember`)."""
    return sha256_of({"consumed": pending_id, "scope": scope})


def call_key(id_key: bytes, scope: str | None, call: ToolCall) -> str:
    """The store key of the call mark linking the cards of ``call`` under ``scope``: an HMAC under the router's
    ``id_key`` of the scope, the tool and a digest of the real arguments. The arguments may hold a secret, so the key is
    no unkeyed hash a guess could be checked against; workers sharing a store share one ``id_key`` (as their ids need
    anyway), or their cards of one call are not linked."""
    return secret_tag(id_key, canonical_str({"call": [scope, call.name, sha256_of(jsonable(call.arguments))]}))


KEYS_STATE = "adapter_keys"
"""``Pending.state`` key of the store keys a handle was stored under, followed by the keys that link it to the cards
it replaced (written by :func:`remember`, deleted together by :func:`forget` once the handle is consumed). At most
four (:data:`MAX_LINKS` links): a card links to a replaced card where that card still lives, or takes over its
links when it lives nowhere else, and drops the cards it cannot link to."""

MAX_LINKS = 2
"""The most links :func:`remember` records for a card besides its own two keys. A card that would need more (only
when one ``pending_id`` is shared by cards of different conversations) drops the cards reachable only through the
links beyond it: they are deleted, and a reply to one of them compiles a fresh turn."""

ASKED_STATE = "adapter_asked"
"""``Pending.state`` key of the :func:`asked_key` of the conversation a handle answered (written by
:func:`remember`). Consuming the handle leaves a consumption mark there (:data:`CONSUMED_STATE`)."""

CALL_STATE = "adapter_call"
"""``Pending.state`` key of the :func:`call_key` of the call a stored card shows (written by :func:`remember` when it
is given the router's ``id_key``). Consuming the card consumes every card the call mark there lists."""

CALL_CARDS_STATE = "adapter_call_cards"
"""``Pending.state`` key of a call mark (kind ``call``, under a :func:`call_key`): the store keys of the live cards of
the call, at most :data:`~jevtools.marks.MAX_CALL_CARDS`. Its :data:`CONSUMED_STATE` token (``""`` before any) and
:data:`~jevtools.marks.SEQ_STATE` record the call's last consumption."""


def _source_identity(source: Any) -> str | None:
    """The content hash of a source whose rows are given (registries, files); ``None`` for a source that fetches
    its rows lazily (``ToolSource``, MCP resources): hashing it would fetch them (a tool call, which an async
    caller cannot even make here) and its hash changes with every refresh."""
    if callable(getattr(source, "refresh", None)):
        return None
    digest = getattr(source, "content_sha256", None)
    value = digest() if callable(digest) else digest
    return value if isinstance(value, str) else None


def pending_scope(router: Router, context: Context | None = None, *, principal: str | None = None) -> str:
    """The identity of a request a pending handle belongs to: the effective context's settings that identify the
    requester (``user``, ``tz``, ``locale``, ``shareable``, ``include_system``), its sources (names, and the content
    hashes of the sources whose rows are given) and the router's tool names. ``now`` and the messages are left out
    (a wall-clock ``now`` would make every lookup miss; the messages are the prefix key itself). ``principal`` is
    the authenticated client (``jevtools serve``: the bearer token's name); a handle stored for one principal is a
    miss for every other, whatever context they send. The profile enters in its outward view
    (:meth:`jevtools.redact.Redactor.outward_user`: its secret fields, every secret-named key at any depth, every
    declared path and every profile secret the marker) plus an HMAC of the whole profile under the router's
    ``id_key`` (:func:`jevtools.redact.secret_tag`) when that view hides anything, so no store key is a hash a PIN's
    guess can be checked against; workers that share a store and serve such requesters share one ``id_key``, as
    their ids need anyway."""
    from jevtools.kinds.base import secret_user_fields
    from jevtools.redact import Redactor

    ctx = context if context is not None else router.context
    user = jsonable(ctx.user)
    hidden = sorted(k for k in secret_user_fields(router.catalog, ctx) if k in user)
    shown = Redactor.of(router.catalog, ctx).outward_user(user) if user else {}
    shown.update({k: SECRET_MARKER for k in hidden})
    doc: dict[str, Any] = {
        "user": shown,
        "tz": ctx.tz, "locale": ctx.locale, "include_system": ctx.include_system,
        "shareable": list(ctx.shareable) if ctx.shareable is not None else None,
        "sources": {name: _source_identity(source) for name, source in sorted(ctx.sources.items())},
        "tools": sorted(router.catalog.names),
    }  # fmt: skip
    if shown != user:
        # the secrets only through an HMAC under the router's id key (as Router._ids mixes them in): the scope is a
        # store key, and an unkeyed hash over a PIN is checked against 10^4 guesses
        secrets = {k: user[k] for k in hidden} if shown == {**user, **{k: SECRET_MARKER for k in hidden}} else user
        doc["secrets"] = secret_tag(getattr(router, "id_key", ID_KEY), canonical_str(secrets))
    if principal is not None:
        doc["principal"] = principal
    return sha256_of(doc)


def _x_jev_pending_id(message: MessageLike) -> str | None:
    if isinstance(message, Turn):
        return None
    x = message.get("x_jev")
    if isinstance(x, Mapping) and isinstance(x.get("pending_id"), str):
        return str(x["pending_id"])
    return None


# --------------------------------------------------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class PendingMatch:
    """A request that answers a stored prompt: the handle, the user's reply and how it was found."""

    pending: Pending
    reply: str
    via: Literal["pending_id", "prefix"]
    prefix: str
    """The prefix key of the request's ``messages[0..k]`` under its scope (the key the handle was found by when
    ``via == "prefix"``)."""
    keys: tuple[str, ...] = ()
    """The ``pending_id`` keys the request named (explicit and ``x_jev``), under its scope. :func:`forget` consumes
    the entries under these and under :attr:`prefix` together with the handle."""


def split_reply(messages: Sequence[MessageLike]) -> tuple[int, str] | None:
    """``(k, reply)`` when the conversation ends with user message(s) right after an assistant message ``k``."""
    i = len(messages)
    while i > 0 and _role(messages[i - 1]) == "user":
        i -= 1
    if i == len(messages) or i == 0 or _role(messages[i - 1]) != "assistant":
        return None
    reply = "\n".join(t for t in (_text(m).strip() for m in messages[i:]) if t)
    return i - 1, reply


def match_pending(
    store: PendingStore,
    messages: Sequence[MessageLike],
    *,
    pending_id: str | None = None,
    now: datetime | None = None,
    scope: str | None = None,
) -> PendingMatch | None:
    """Find the pending prompt that ``messages`` answer: by an explicit ``pending_id``, by ``x_jev.pending_id`` on
    the assistant message (each looked up as :func:`pending_key` under ``scope``), then by the prefix hash (spec
    §7.2.4). ``None`` on a miss, when the handle expired, or
    when it was stored for another ``scope`` (:func:`pending_scope`; the other requester's entry is kept)."""
    split = split_reply(messages)
    if split is None:
        return None
    k, reply = split
    if not reply:
        return None
    prefix = prefix_key(messages[: k + 1], scope)
    candidates: list[tuple[str, Literal["pending_id", "prefix"]]] = []
    for pid in (pending_id, _x_jev_pending_id(messages[k])):
        if pid:
            candidates.append((pending_key(pid, scope), "pending_id"))
    candidates.append((prefix, "prefix"))
    named = tuple(key for key, via in candidates if via == "pending_id")
    for key, via in candidates:
        pending = _card(store.get(key), scope)
        if pending is None or pending.expired(now):
            continue
        return PendingMatch(pending=pending, reply=reply, via=via, prefix=prefix, keys=named)
    return None


def _card(held: Pending | None, scope: str | None) -> Pending | None:
    """``held`` when it is a card of ``scope``; ``None`` for nothing, another requester's entry or a consumption mark
    (:data:`CONSUMED_STATE`), none of which a request of ``scope`` resumes, links to or consumes."""
    if held is None or held.state.get(SCOPE_STATE) != scope or CONSUMED_STATE in held.state:
        return None
    return held


def _keys_of(pending: Pending, scope: str | None) -> list[str]:
    """The store keys a stored handle is reached by: its ``pending_id`` key and the keys it records."""
    stored = pending.state.get(KEYS_STATE)
    recorded = [k for k in stored if isinstance(k, str)] if isinstance(stored, list) else []
    return [pending_key(pending.pending_id, scope), *recorded]


def _links(store: PendingStore, scope: str | None, held: Pending, own: Sequence[str]) -> tuple[list[str], list[str]]:
    """The keys a card stored under ``own`` should record for ``held``, the card of its scope it replaces at one of
    them, as ``(lives, taken)``: the keys where ``held`` itself still lives (at most one: ``held`` has two keys and
    loses one), so that consuming the new card reaches ``held`` and, through ``held``'s own record, every card
    ``held`` links to; or, when ``held`` lives nowhere else, the keys of ``held``'s record that still hold a card of
    the scope (its links, taken over). A conversation asked N times links each card to the one before, so no record
    grows with N; more than :data:`MAX_LINKS` arise only when cards of different conversations share a
    ``pending_id``, and :func:`remember` then drops the cards behind the extra ones (:func:`_drop`)."""
    others = [k for k in dict.fromkeys(_keys_of(held, scope)) if k not in own]
    live = {k: card for k in others if (card := _card(store.get(k), scope)) is not None}
    lives = [k for k, card in live.items() if card == held]
    return (lives, []) if lives else ([], list(live))


def _drop(store: PendingStore, scope: str | None, keys: Sequence[str], keep: set[str]) -> None:
    """Delete the cards of ``scope`` reachable from ``keys``, transitively, without entering a key of ``keep``: the
    cards a new card cannot link to within :data:`MAX_LINKS`. Every card that was reachable from the new card's keys
    stays reachable through ``keep`` or is gone (fail closed: a reply to a dropped card compiles a fresh turn). No
    consumption mark is left, since nobody replied to them."""
    frontier = list(keys)
    seen = set(keep)
    while frontier:
        key = frontier.pop()
        if key in seen:
            continue
        seen.add(key)
        held = _card(store.get(key), scope)
        if held is None:
            continue
        store.delete(key)
        frontier.extend(_keys_of(held, scope))


_STAMP_LOCK = threading.Lock()
_last_stamp = datetime.min.replace(tzinfo=timezone.utc)


def _stamp() -> datetime:
    """The current UTC time, strictly later than every earlier stamp of this process: a consumption and the start of
    a turn (:class:`AskMark`) never share a stamp, so :func:`remember` orders them exactly within one process."""
    global _last_stamp
    with _STAMP_LOCK:
        now = datetime.now(timezone.utc)
        _last_stamp = now if now > _last_stamp else _last_stamp + timedelta(microseconds=1)
        return _last_stamp


@dataclass(frozen=True)
class AskMark:
    """Where a turn's conversation stood when the turn started: its :func:`asked_key`, the consumption mark found
    there (``None``: no card of this conversation was consumed within the last :data:`PENDING_TTL`), when it was
    taken and, in a store with ``atomic()``, the store's sequence number then. Taken by :func:`ask_mark` before the
    turn runs Jev, and checked by :func:`remember` after."""

    key: str
    consumed: str | None
    taken_at: datetime = field(default_factory=lambda: _stamp())
    """When the turn started, by this process's clock. A turn that ran :data:`PENDING_TTL` or longer may have outlived
    a mark, so it stores nothing; without :attr:`seq`, a card whose ``pending_id`` or call was consumed at or after it
    is a late twin."""
    seq: int | None = None
    """The store's sequence number when the turn started (:func:`jevtools.marks.current_seq`; ``None`` in a store
    without ``atomic()``). A consumption numbered higher came after the turn started, by no clock (the mark that
    carries the number is read while it lives by the reader's clock)."""


def _consumed_at(store: PendingStore, key: str, scope: str | None) -> str | None:
    held = store.get(key)
    if held is None or held.state.get(SCOPE_STATE) != scope:
        return None
    token = held.state.get(CONSUMED_STATE)
    return token if isinstance(token, str) else None


def ask_mark(store: PendingStore, messages: Sequence[MessageLike], scope: str | None = None) -> AskMark:
    """The :class:`AskMark` of ``messages`` under ``scope`` now (:func:`decide_turn` takes it before deciding)."""
    key = asked_key(messages, scope)
    with _claim_lock(store):
        taken_at = _stamp()
        seq = current_seq(store) if shared(store) else None
        return AskMark(key=key, consumed=_consumed_at(store, key, scope), taken_at=taken_at, seq=seq)


def _consumed_since(store: PendingStore, key: str, scope: str | None, mark: AskMark) -> bool:
    """Whether the mark under ``key`` (a :func:`consumed_key` or a :func:`call_key`) of ``scope`` records a
    consumption after the turn ``mark`` started (:func:`jevtools.marks.consumed_after`)."""
    held = store.get(key)
    if held is None or held.state.get(SCOPE_STATE) != scope or not held.state.get(CONSUMED_STATE):
        return False
    return consumed_after(held, mark.seq, mark.taken_at)


def _late(store: PendingStore, mark: AskMark, pending_id: str, scope: str | None, call: str | None = None) -> bool:
    """Whether a card with ``pending_id`` (of the call ``call``) raised by the turn ``mark`` started is a late twin, or
    may be one: the mark of its conversation changed while it ran, a card with its ``pending_id`` or of its call was
    consumed since it started, or it ran :data:`PENDING_TTL` or longer (longer than a mark is sure to be kept, so a
    missing mark proves nothing)."""
    if _stamp() - mark.taken_at >= PENDING_TTL:
        return True
    if _consumed_at(store, mark.key, scope) != mark.consumed:
        return True
    if _consumed_since(store, consumed_key(pending_id, scope), scope, mark):
        return True
    return call is not None and _consumed_since(store, call, scope, mark)


def _consumption_mark(held: Pending, scope: str | None, now: datetime, seq: int | None = None) -> Pending:
    """The entry a card consumed at ``now`` (sequence number ``seq``) leaves under its :func:`asked_key` and its
    :func:`consumed_key`: a fresh token, kept at least :data:`PENDING_TTL` (:class:`PendingStore`); a turn still
    deciding when the card was consumed that outlives the mark stores nothing anyway (:func:`remember`)."""
    fields = {SEQ_STATE: seq} if seq is not None else {}
    return new_mark("consumed", now=now, scope=scope, pending_id=held.pending_id, decision_id=held.decision_id,
                    ballot_sha256=held.ballot_sha256, expires_at=max(held.expires_at, now + PENDING_TTL),
                    fields=fields)  # fmt: skip


def _call_mark(store: PendingStore, key: str, scope: str | None) -> Pending | None:
    held = store.get(key)
    return held if is_mark(held, "call") and held is not None and held.state.get(SCOPE_STATE) == scope else None


def _call_cards(held: Pending | None) -> list[str]:
    listed = held.state.get(CALL_CARDS_STATE) if held is not None else None
    return [k for k in listed if isinstance(k, str)] if isinstance(listed, list) else []


def _link_call(store: PendingStore, scope: str | None, key: str, card: str, record: Sequence[str]) -> None:
    """List the card stored at ``card`` (its ``pending_id`` key) in the call mark under ``key``: the cards listed
    there that still hold a card of the scope and are not reached through the new card's own ``record`` of keys, then
    it. A call with more than :data:`~jevtools.marks.MAX_CALL_CARDS` live cards drops the oldest (:func:`_drop`)."""
    held = _call_mark(store, key, scope)
    listed = [k for k in _call_cards(held) if k not in record and _card(store.get(k), scope) is not None]
    listed.append(card)
    if len(listed) > MAX_CALL_CARDS:
        _drop(store, scope, listed[:-MAX_CALL_CARDS], keep={*record, *listed[-MAX_CALL_CARDS:]})
        listed = listed[-MAX_CALL_CARDS:]
    now = _stamp()
    token, seq = "", None
    if held is not None:
        token, seq, now = str(held.state.get(CONSUMED_STATE) or ""), held.state.get(SEQ_STATE), held.created_at
    fields: dict[str, Any] = {CALL_CARDS_STATE: listed, **({SEQ_STATE: seq} if isinstance(seq, int) else {})}
    store.put(key, new_mark("call", now=now, scope=scope, token=token, expires_at=_stamp() + PENDING_TTL,
                            fields=fields))  # fmt: skip


def remember(
    store: PendingStore,
    messages: Sequence[MessageLike],
    decision: Decision,
    *,
    scope: str | None = None,
    mark: AskMark | None = None,
    id_key: bytes | None = None,
) -> list[str]:
    """Store the decision's pending handle (if any) under its id and under the prefix key of ``messages`` plus the
    assistant message the client will echo, bound to ``scope`` (:func:`pending_scope`). The stored copy records the
    scope (:data:`SCOPE_STATE`), the conversation's :func:`asked_key` (:data:`ASKED_STATE`) and its keys
    (:data:`KEYS_STATE`): the two it is stored under, and links to a card of the same scope it replaces at one of
    them (the same conversation asked again: the same card text under another ``pending_id``, or the same
    ``pending_id`` behind another conversation; :func:`_links`). :func:`forget` then reaches every one of them
    whichever key the reply found the card by, and a reply to either card consumes both.

    A card that would need more than :data:`MAX_LINKS` links (cards of different conversations sharing a
    ``pending_id``) keeps the first and drops the cards reachable only through the others (:func:`_drop`), so no
    record exceeds four keys.

    With ``id_key`` (the router's), a card that shows a call also records its :func:`call_key` (:data:`CALL_STATE`)
    and is listed in the call mark there, which links it to every other card of the same call and scope, whatever
    conversation or worker raised them: consuming one consumes them all.

    With ``mark`` (the :func:`ask_mark` taken when the turn started), a card of this conversation, a card with this
    card's ``pending_id`` or a card of its call, consumed while the turn ran makes this card a late twin of it (a
    double submit whose second ask returned after the reply to the first card, the reply turn sent again to another
    worker): nothing is stored, and a reply to it compiles a fresh turn. So does a turn that ran :data:`PENDING_TTL`
    or longer, which may have outlived the mark. Returns the keys written (``[]`` then)."""
    pending = decision.pending
    if pending is None:
        return []
    keys = [pending_key(pending.pending_id, scope), prefix_key([*messages, decision.to_openai_message()], scope)]
    call = call_key(id_key, scope, pending.call) if id_key is not None and pending.call is not None else None
    with _claim_lock(store):
        if mark is not None and _late(store, mark, pending.pending_id, scope, call):
            return []
        lives: list[str] = []
        taken: list[str] = []
        for key in keys:
            held = _card(store.get(key), scope)
            if held is not None:
                found = _links(store, scope, held, keys)
                lives += found[0]
                taken += found[1]
        links = list(dict.fromkeys([*lives, *taken]))
        if len(links) > MAX_LINKS:
            _drop(store, scope, links[MAX_LINKS:], keep={*keys, *links[:MAX_LINKS]})
        record = list(dict.fromkeys([*keys, *links[:MAX_LINKS]]))
        state = {**pending.state, KEYS_STATE: record,
                 ASKED_STATE: mark.key if mark is not None else asked_key(messages, scope)}  # fmt: skip
        if scope is not None:
            state[SCOPE_STATE] = scope
        if call is not None:
            state[CALL_STATE] = call
        pending = pending.model_copy(update={"state": state})
        for key in keys:
            store.put(key, pending)
        if call is not None:
            _link_call(store, scope, call, keys[0], record)
    return keys


def forget(store: PendingStore, match: PendingMatch, *, calls: bool = True) -> None:
    """Consume a handle: delete every entry of its scope reachable from its keys (its ``pending_id`` key and the
    keys :func:`remember` recorded, those of the cards it replaced included) and from the request's own keys (its
    prefix, the ``pending_id`` keys it named), then from the keys of each handle found there, and from the cards the
    call mark of each lists (:data:`CALL_STATE`), transitively. A request that resumed the card by ``pending_id``
    behind another assistant turn leaves no prefix entry to echo, a card asked twice (two ``pending_id``s, one card
    text) goes with its twin, and a card of the same call raised by another conversation or worker goes too. Keys are
    scoped, and an entry of another scope is never deleted: one requester never consumes another's card. Each
    consumed card's conversation, ``pending_id`` and call get a fresh consumption mark (:data:`CONSUMED_STATE`), so
    that a turn still deciding stores no late twin of it (:func:`remember`). ``calls=False`` leaves the other cards
    of the call and its mark (the router spent this card: another card is the call's live one)."""
    scope = match.pending.state.get(SCOPE_STATE)
    with _claim_lock(store):
        _consume(store, scope, [*_keys_of(match.pending, scope), match.prefix, *match.keys], [match.pending],
                 calls=calls)  # fmt: skip


def _consume(
    store: PendingStore, scope: str | None, keys: Sequence[str], consumed: Sequence[Pending] = (), *, calls: bool = True
) -> None:
    """Delete the cards of ``scope`` reachable from ``keys`` and (with ``calls``) from the call marks of the cards
    found, transitively, and mark the conversation, the ``pending_id`` and the call of each of them and of the
    ``consumed`` handles consumed."""
    frontier = list(keys)
    seen: set[str] = set()
    asked: dict[str, Pending] = {}
    linked: dict[str, None] = {}

    def visit(handle: Pending) -> None:
        asked.setdefault(consumed_key(handle.pending_id, scope), handle)
        where = handle.state.get(ASKED_STATE)
        if isinstance(where, str):
            asked.setdefault(where, handle)
        call = handle.state.get(CALL_STATE)
        if calls and isinstance(call, str) and call not in linked:
            linked[call] = None
            frontier.extend(_call_cards(_call_mark(store, call, scope)))

    for handle in consumed:
        visit(handle)
    while frontier:
        key = frontier.pop()
        if key in seen:
            continue
        seen.add(key)
        held = _card(store.get(key), scope)
        if held is None:
            continue
        store.delete(key)
        frontier.extend(_keys_of(held, scope))
        visit(held)
    now = _stamp()
    seq = next_seq(store) if shared(store) else None
    for where, held in asked.items():
        store.put(where, _consumption_mark(held, scope, now, seq))
    marked: dict[str, Any] = {CALL_CARDS_STATE: [], **({SEQ_STATE: seq} if seq is not None else {})}
    for call in linked:
        store.put(call, new_mark("call", now=now, scope=scope, fields=marked))


def _claim(store: PendingStore, match: PendingMatch, *, calls: bool = True) -> bool:
    """Take the matched handle out of the store and consume it (:func:`forget`). ``True`` when this request took
    it; ``False`` when a concurrent request (another worker sharing the store) took it first. The claim is made on
    the handle's ``pending_id`` key whichever key found it, so that replies by different routes race for one key;
    inside the store's ``atomic()`` (or with its ``take``) it is atomic across processes. ``calls=False``: the router
    spent the card, so the other cards of its call stay (:func:`forget`)."""
    scope = match.pending.state.get(SCOPE_STATE)
    key = pending_key(match.pending.pending_id, scope)
    take = getattr(store, "take", None)
    held: Pending | None
    if callable(take):
        taken = take(key)
        held = taken if isinstance(taken, Pending) else None
        if held is not None and _card(held, scope) is None:
            store.put(key, held)  # not this requester's card (keys are scoped, so it cannot be): left as it was
            held = None
    else:
        held = _card(store.get(key), scope)
        if held is not None:
            store.delete(key)
    forget(store, match, calls=calls)
    if held is None:
        return False
    _consume(store, scope, _keys_of(held, scope), [held], calls=calls)  # a card that took the key over goes too
    return held.pending_id == match.pending.pending_id


# --------------------------------------------------------------------------------------------------------------------
# One conversation turn (decide, or resume a pending prompt)
# --------------------------------------------------------------------------------------------------------------------


def _resumable(router: Router, pending: Pending, tool_choice: Any) -> bool:
    """Whether the request's ``tool_choice`` lets a matched prompt resume (§7.2.2): never under ``none`` (no tool
    call may come back), and under a named choice only when it names the pending tool; ``auto``/``required``
    resume. An invalid ``tool_choice`` raises ``ValueError`` as on a fresh decide."""
    mode, name = parse_tool_choice(tool_choice, router.catalog)
    if mode == "none":
        return False
    if mode == "named":
        tool = pending.state.get("tool") or (pending.call.name if pending.call is not None else None)
        return tool == name
    return True


def _match(
    router: Router,
    messages: Sequence[MessageLike],
    tool_choice: Any,
    store: PendingStore | None,
    pending_id: str | None,
    scope: str | None,
) -> PendingMatch | None:
    if store is None:
        return None
    with _claim_lock(store):
        match = match_pending(store, messages, pending_id=pending_id, scope=scope)
        if match is None or not _resumable(router, match.pending, tool_choice):
            return None  # a declined resume leaves the handle for a later request that allows it
        # a card the router spent (another card is its call's live one) goes alone, and its resume raises KeyError
        spent = getattr(router, "spent_by", None)
        calls = not callable(spent) or spent(match.pending.pending_id) is None
        if not _claim(store, match, calls=calls):
            return None  # another request resumed it first: compile a fresh turn (the documented miss)
        return match


def _requester_scope(router: Router, context: Context | None, scope: str | None) -> str | None:
    """The ``scope`` argument for the router (:meth:`Router.decide`, :meth:`Router.resume`) when a given ``scope`` says
    more than the context does (it differs from the default :func:`pending_scope`: a ``jevtools serve`` principal):
    the router mixes it into the pending ids and its cards' call identity, so two principals with the same context
    and conversation never share a pending id, a spent mark or a call's cards in any router sharing a store. A
    default scope adds nothing the context does not, and the ids stay as they were."""
    if scope is None or scope == pending_scope(router, context):
        return None
    return scope


def decide_turn(
    router: Router,
    messages: Sequence[MessageLike],
    *,
    context: Context | None = None,
    tool_choice: Any = "auto",
    parallel_tool_calls: bool = False,
    store: PendingStore | None = None,
    pending_id: str | None = None,
    scope: str | None = None,
) -> Decision:
    """Decide the next action for a stateless client's conversation.

    If ``messages`` answer a stored CONFIRM/CLARIFY (:func:`match_pending`) of the same requester (``scope``,
    default :func:`pending_scope` of ``router`` and ``context``) and ``tool_choice`` allows it (not ``none``; a
    named choice must name the pending tool), the reply resumes it (a click when it equals an option number or
    text, ``yes``/``ok``/``send`` or ``cancel``; else a free-text resume round); otherwise :meth:`Router.decide`
    runs on the whole conversation with ``tool_choice``. A resumed handle is claimed and consumed (:func:`forget`)
    before the resume runs, under the store's lock, so it resumes at most once whatever the threads; a request that
    loses the claim compiles a fresh turn, and so does a resume the router refuses for its scope
    (:class:`~jevtools.errors.PendingScopeError`: the handle's scope tag was made under another ``id_key``, by
    another worker or before a restart); a resume that raises otherwise leaves no card, so the next reply compiles
    afresh. A new pending handle is remembered under ``scope`` and linked to the other cards of its call (the
    router's ``id_key`` keys the link), unless a card of the same conversation, one with the same ``pending_id`` or
    one of the same call was consumed while this turn decided (a double submit whose second ask lands after the reply
    to the first card): that late twin is not stored (:func:`ask_mark`, :func:`remember`), so no reply resumes it.
    With a store that defines ``atomic()`` (:class:`SharedPendingStore`), all of this holds across the processes
    sharing it.
    """
    requester = _requester_scope(router, context, scope)
    if store is not None and scope is None:
        scope = pending_scope(router, context)
    match = _match(router, messages, tool_choice, store, pending_id, scope)  # claimed and consumed
    mark = ask_mark(store, messages, scope) if store is not None else None
    decision = None
    if match is not None:
        try:
            decision = router.resume(match.pending, reply=match.reply, context=context, scope=requester)
        except PendingScopeError:
            pass  # found under this requester's scope, tagged under another id_key (a restart): the documented miss
    if decision is None:
        decision = router.decide(list(messages), context=context, tool_choice=tool_choice,
                                  parallel_tool_calls=parallel_tool_calls, scope=requester)  # fmt: skip
    if store is not None:
        remember(store, messages, decision, scope=scope, mark=mark, id_key=getattr(router, "id_key", None))
    return decision


async def adecide_turn(
    router: Router,
    messages: Sequence[MessageLike],
    *,
    context: Context | None = None,
    tool_choice: Any = "auto",
    parallel_tool_calls: bool = False,
    store: PendingStore | None = None,
    pending_id: str | None = None,
    scope: str | None = None,
) -> Decision:
    """Async :func:`decide_turn`."""
    requester = _requester_scope(router, context, scope)
    if store is not None and scope is None:
        scope = pending_scope(router, context)
    match = _match(router, messages, tool_choice, store, pending_id, scope)  # claimed before the resume awaits Jev
    mark = ask_mark(store, messages, scope) if store is not None else None
    decision = None
    if match is not None:
        try:
            decision = await router.aresume(match.pending, reply=match.reply, context=context, scope=requester)
        except PendingScopeError:
            pass  # as decide_turn: a fresh turn
    if decision is None:
        decision = await router.adecide(list(messages), context=context, tool_choice=tool_choice,
                                        parallel_tool_calls=parallel_tool_calls, scope=requester)  # fmt: skip
    if store is not None:
        remember(store, messages, decision, scope=scope, mark=mark, id_key=getattr(router, "id_key", None))
    return decision


__all__ = [
    "ASKED_STATE",
    "CALL_CARDS_STATE",
    "CALL_STATE",
    "CONSUMED_STATE",
    "KEYS_STATE",
    "MAX_LINKS",
    "SCOPE_STATE",
    "AskMark",
    "InMemoryPendingStore",
    "MessageLike",
    "PendingMatch",
    "PendingStore",
    "SharedPendingStore",
    "adecide_turn",
    "ask_mark",
    "asked_key",
    "call_key",
    "consumed_key",
    "decide_turn",
    "default_store",
    "forget",
    "match_pending",
    "normalize_message",
    "pending_key",
    "pending_scope",
    "prefix_key",
    "remember",
    "split_reply",
]
