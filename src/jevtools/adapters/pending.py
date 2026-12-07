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
per store, so threads sharing a store never both resume a card; workers in several processes need a store with an
atomic ``take`` (:class:`PendingStore`).

Messages are hashed in a normalized form (``role``, text ``content``, tool calls with parsed arguments,
``tool_call_id``) so that extra fields a client adds or drops (``x_jev``, ``refusal: null``, content-part lists)
never change the key.
"""

from __future__ import annotations

import json
import secrets
import threading
import weakref
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Protocol, runtime_checkable

from jevtools.canonical import canonical_str, jsonable, sha256_of
from jevtools.context import Context, Turn
from jevtools.decision import PENDING_TTL, Decision, Pending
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
    ``Pending.model_validate_json(...)``. ``get`` returns ``None`` for unknown or expired keys.

    A store may also define ``take(key) -> Pending | None``, an atomic get-and-delete (Redis ``GETDEL``, a
    ``DELETE … RETURNING``). A reply claims its card with it, so that of two workers answering the same card at once
    only one resumes it. Without ``take`` the claim is a ``get`` then a ``delete``, which is atomic only within one
    process (the adapters hold a lock per store across it).

    A store must keep a consumption mark (an entry whose ``state`` holds :data:`CONSUMED_STATE`) until its
    ``expires_at``, at least :data:`~jevtools.decision.PENDING_TTL` after it was put, whatever shorter lifetime it
    gives cards: a store that drops a mark early lets a turn that was deciding when its twin was consumed store that
    late twin (:func:`remember`).
    """

    def get(self, key: str) -> Pending | None: ...

    def put(self, key: str, pending: Pending) -> None: ...

    def delete(self, key: str) -> None: ...


class InMemoryPendingStore:
    """The default :class:`PendingStore`: a thread-safe in-process dict with a TTL (15 min) and a size bound.

    An entry expires at the earlier of the handle's own ``expires_at`` and ``put`` time + ``ttl``, except a
    consumption mark (:data:`CONSUMED_STATE`), which is kept at least :data:`~jevtools.decision.PENDING_TTL` after
    ``put`` whatever ``ttl`` (a late twin is recognized only while the mark lives). When more than ``max_entries``
    keys are held, the oldest are evicted first.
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
        self._lock = threading.Lock()

    def get(self, key: str) -> Pending | None:
        """The pending handle stored under ``key``, or ``None`` (unknown or expired; expired entries are dropped)."""
        with self._lock:
            item = self._items.get(key)
            if item is None:
                return None
            pending, deadline = item
            if self._clock() >= deadline:
                del self._items[key]
                return None
            return pending

    def put(self, key: str, pending: Pending) -> None:
        """Store ``pending`` under ``key`` (replacing any previous entry)."""
        now = self._clock()
        deadline = min(pending.expires_at, now + self.ttl)
        if CONSUMED_STATE in pending.state:
            deadline = max(deadline, now + PENDING_TTL)
        with self._lock:
            self._items.pop(key, None)
            self._items[key] = (pending, deadline)
            while len(self._items) > self.max_entries:
                self._items.popitem(last=False)

    def delete(self, key: str) -> None:
        """Forget ``key`` (no error when absent)."""
        with self._lock:
            self._items.pop(key, None)

    def take(self, key: str) -> Pending | None:
        """Atomically remove and return the handle stored under ``key`` (``None`` when unknown or expired)."""
        with self._lock:
            item = self._items.pop(key, None)
            if item is None or self._clock() >= item[1]:
                return None
            return item[0]

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and self.get(key) is not None


_STORES: weakref.WeakKeyDictionary[Router, InMemoryPendingStore] = weakref.WeakKeyDictionary()
_STORES_LOCK = threading.Lock()
_CLAIM_LOCKS: weakref.WeakKeyDictionary[Any, threading.RLock] = weakref.WeakKeyDictionary()
_CLAIM_LOCK = threading.RLock()
"""The claim lock of a store that cannot key :data:`_CLAIM_LOCKS` (no weak reference, or no hash)."""


def _claim_lock(store: PendingStore) -> threading.RLock:
    """The lock that serializes matching, claiming and remembering cards in ``store`` within one process."""
    with _STORES_LOCK:
        try:
            lock = _CLAIM_LOCKS.get(store)
            if lock is None:
                lock = _CLAIM_LOCKS[store] = threading.RLock()
            return lock
        except TypeError:
            return _CLAIM_LOCK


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
            return json.loads(raw)
        except ValueError:
            return raw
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
    "pending_id"}))``. A ``pending_id`` is derived from the round's content, so two requesters (``jevtools serve``
    principals) with the same conversation get the same id; keyed by scope, neither's card replaces or deletes the
    other's."""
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


SCOPE_STATE = "adapter_scope"
"""``Pending.state`` key of the scope a stored handle belongs to (written by :func:`remember`)."""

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

CONSUMED_STATE = "adapter_consumed"
"""``Pending.state`` key of a consumption mark: an entry under an :func:`asked_key` or a :func:`consumed_key`, never
resumable, whose value is a fresh token per consumption and whose ``created_at`` is when the card was consumed. A turn
that was already running when a mark of its conversation changed, or when a card with its card's ``pending_id`` was
consumed, raises a late twin of the consumed card, which :func:`remember` does not store."""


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
    there (``None``: no card of this conversation was consumed within the last :data:`PENDING_TTL`) and when it was
    taken. Taken by :func:`ask_mark` before the turn runs Jev, and checked by :func:`remember` after."""

    key: str
    consumed: str | None
    taken_at: datetime = field(default_factory=_stamp)
    """When the turn started. A card whose ``pending_id`` was consumed at or after it is a late twin, and a turn that
    ran :data:`PENDING_TTL` or longer may have outlived a mark, so it stores nothing either."""


def _consumed_at(store: PendingStore, key: str, scope: str | None) -> str | None:
    held = store.get(key)
    if held is None or held.state.get(SCOPE_STATE) != scope:
        return None
    token = held.state.get(CONSUMED_STATE)
    return token if isinstance(token, str) else None


def ask_mark(store: PendingStore, messages: Sequence[MessageLike], scope: str | None = None) -> AskMark:
    """The :class:`AskMark` of ``messages`` under ``scope`` now (:func:`decide_turn` takes it before deciding)."""
    key = asked_key(messages, scope)
    taken_at = _stamp()
    return AskMark(key=key, consumed=_consumed_at(store, key, scope), taken_at=taken_at)


def _late(store: PendingStore, mark: AskMark, pending_id: str, scope: str | None) -> bool:
    """Whether a card with ``pending_id`` raised by the turn ``mark`` started is a late twin, or may be one: the mark
    of its conversation changed while it ran, a card with its ``pending_id`` was consumed since it started, or it ran
    :data:`PENDING_TTL` or longer (longer than a mark is sure to be kept, so a missing mark proves nothing)."""
    if datetime.now(timezone.utc) - mark.taken_at >= PENDING_TTL:
        return True
    if _consumed_at(store, mark.key, scope) != mark.consumed:
        return True
    held = store.get(consumed_key(pending_id, scope))
    return (
        held is not None and held.state.get(SCOPE_STATE) == scope and CONSUMED_STATE in held.state
        and held.created_at >= mark.taken_at
    )  # fmt: skip


def _consumption_mark(held: Pending, scope: str | None, now: datetime) -> Pending:
    """The entry a card consumed at ``now`` leaves under its :func:`asked_key` and its :func:`consumed_key`: a fresh
    token, kept at least :data:`PENDING_TTL` (:class:`PendingStore`); a turn still deciding when the card was consumed
    that outlives the mark stores nothing anyway (:func:`remember`)."""
    state: dict[str, Any] = {CONSUMED_STATE: secrets.token_hex(8)}
    if scope is not None:
        state[SCOPE_STATE] = scope
    return Pending(pending_id=held.pending_id, decision_id=held.decision_id, ballot_sha256=held.ballot_sha256,
                   created_at=now, expires_at=max(held.expires_at, now + PENDING_TTL), state=state)  # fmt: skip


def remember(
    store: PendingStore,
    messages: Sequence[MessageLike],
    decision: Decision,
    *,
    scope: str | None = None,
    mark: AskMark | None = None,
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

    With ``mark`` (the :func:`ask_mark` taken when the turn started), a card of this conversation, or a card with
    this card's ``pending_id``, consumed while the turn ran makes this card a late twin of it (a double submit whose
    second ask returned after the reply to the first card): nothing is stored, and a reply to it compiles a fresh
    turn. So does a turn that ran :data:`PENDING_TTL` or longer, which may have outlived the mark. Returns the keys
    written (``[]`` then)."""
    pending = decision.pending
    if pending is None:
        return []
    keys = [pending_key(pending.pending_id, scope), prefix_key([*messages, decision.to_openai_message()], scope)]
    with _claim_lock(store):
        if mark is not None and _late(store, mark, pending.pending_id, scope):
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
        state = {**pending.state, KEYS_STATE: list(dict.fromkeys([*keys, *links[:MAX_LINKS]])),
                 ASKED_STATE: mark.key if mark is not None else asked_key(messages, scope)}  # fmt: skip
        if scope is not None:
            state[SCOPE_STATE] = scope
        pending = pending.model_copy(update={"state": state})
        for key in keys:
            store.put(key, pending)
    return keys


def forget(store: PendingStore, match: PendingMatch) -> None:
    """Consume a handle: delete every entry of its scope reachable from its keys (its ``pending_id`` key and the
    keys :func:`remember` recorded, those of the cards it replaced included) and from the request's own keys (its
    prefix, the ``pending_id`` keys it named), then from the keys of each handle found there, transitively. A
    request that resumed the card by ``pending_id`` behind another assistant turn leaves no prefix entry to echo,
    and a card asked twice (two ``pending_id``s, one card text) goes with its twin. Keys are scoped, and an entry
    of another scope is never deleted: one requester never consumes another's card. Each consumed card's
    conversation and ``pending_id`` get a fresh consumption mark (:data:`CONSUMED_STATE`), so that a turn still
    deciding stores no late twin of it (:func:`remember`)."""
    scope = match.pending.state.get(SCOPE_STATE)
    with _claim_lock(store):
        _consume(store, scope, [*_keys_of(match.pending, scope), match.prefix, *match.keys], [match.pending])


def _consume(store: PendingStore, scope: str | None, keys: Sequence[str], consumed: Sequence[Pending] = ()) -> None:
    """Delete the cards of ``scope`` reachable from ``keys``, transitively, and mark the conversation and the
    ``pending_id`` of each of them and of the ``consumed`` handles consumed."""
    frontier = list(keys)
    seen: set[str] = set()
    asked: dict[str, Pending] = {}
    for handle in consumed:
        asked.setdefault(consumed_key(handle.pending_id, scope), handle)
        where = handle.state.get(ASKED_STATE)
        if isinstance(where, str):
            asked.setdefault(where, handle)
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
        asked.setdefault(consumed_key(held.pending_id, scope), held)
        where = held.state.get(ASKED_STATE)
        if isinstance(where, str):
            asked.setdefault(where, held)
    now = _stamp()
    for where, held in asked.items():
        store.put(where, _consumption_mark(held, scope, now))


def _claim(store: PendingStore, match: PendingMatch) -> bool:
    """Take the matched handle out of the store and consume it (:func:`forget`). ``True`` when this request took
    it; ``False`` when a concurrent request (another worker sharing the store) took it first. The claim is made on
    the handle's ``pending_id`` key whichever key found it, so that replies by different routes race for one key;
    with the store's ``take`` it is atomic across processes."""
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
    forget(store, match)
    if held is None:
        return False
    _consume(store, scope, _keys_of(held, scope), [held])  # a card that took the key over meanwhile goes too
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
        if not _claim(store, match):
            return None  # another request resumed it first: compile a fresh turn (the documented miss)
        return match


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
    loses the claim compiles a fresh turn, and a resume that raises leaves no card, so the next reply compiles
    afresh. A new pending handle is remembered under ``scope``, unless a card of the same conversation, or one with
    the same ``pending_id``, was consumed while this turn decided (a double submit whose second ask lands after the
    reply to the first card): that late twin is not stored (:func:`ask_mark`, :func:`remember`), so no reply resumes
    it.
    """
    if store is not None and scope is None:
        scope = pending_scope(router, context)
    match = _match(router, messages, tool_choice, store, pending_id, scope)  # claimed and consumed
    mark = ask_mark(store, messages, scope) if store is not None else None
    if match is not None:
        decision = router.resume(match.pending, reply=match.reply, context=context)
    else:
        decision = router.decide(list(messages), context=context, tool_choice=tool_choice,
                                  parallel_tool_calls=parallel_tool_calls)  # fmt: skip
    if store is not None:
        remember(store, messages, decision, scope=scope, mark=mark)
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
    if store is not None and scope is None:
        scope = pending_scope(router, context)
    match = _match(router, messages, tool_choice, store, pending_id, scope)  # claimed before the resume awaits Jev
    mark = ask_mark(store, messages, scope) if store is not None else None
    if match is not None:
        decision = await router.aresume(match.pending, reply=match.reply, context=context)
    else:
        decision = await router.adecide(list(messages), context=context, tool_choice=tool_choice,
                                        parallel_tool_calls=parallel_tool_calls)  # fmt: skip
    if store is not None:
        remember(store, messages, decision, scope=scope, mark=mark)
    return decision


__all__ = [
    "ASKED_STATE",
    "CONSUMED_STATE",
    "KEYS_STATE",
    "MAX_LINKS",
    "SCOPE_STATE",
    "AskMark",
    "InMemoryPendingStore",
    "MessageLike",
    "PendingMatch",
    "PendingStore",
    "adecide_turn",
    "ask_mark",
    "asked_key",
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
