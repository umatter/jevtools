"""Where an :class:`~jevtools.loop.Agent` keeps its paused runs and its executed keys (DECISIONS "§6.5 paused runs
across processes", "§6.5 idempotency across processes").

A run paused on a confirm or clarify waits for its reply in a :class:`RunStore`. The default,
:class:`InMemoryRunStore`, holds the live :class:`~jevtools.loop.PausedRun` objects by pending id and an in-process
execution ledger: one store per Agent is exactly what an Agent did before stores existed.

A *durable* store (``durable = True``) is one that other processes read. It keeps every row bound to a principal
(:func:`principal_tag`, from the requester and the ``scope=`` an Agent then requires) and sealed with HMAC-SHA256
under the store's own key, over the exact stored bytes, checked before they are parsed (:func:`seal_record`,
:func:`open_record`). A paused run is stored as :func:`run_document`, which refuses a run that would not decode to
the same values (types included), and read back with :func:`run_from_document`, which checks the decode invariants
even under a valid MAC (a turn's role, an observation item's channel, an entity's channel are what trust is computed
from). Claiming a run replaces it, and every paused row of the same principal showing the same call (its sibling
cards, :func:`call_tag`), with a tombstone for the run's lifetime; :meth:`RunStore.release_run` puts them back when
the resume fails before any executor ran. The execution ledger claims a key (``running``) before the executor runs
and records it ``done`` afterwards; a key running elsewhere, interrupted, or whose row does not verify is in doubt
and never executed again automatically.

A durable store keeps the handle of a card (a secret slot's real value among its options), the user's turns and the
tool results the run read, and a done row keeps a tool's full output for :data:`EXECUTED_TTL`: SECURITY.md requires
such a store to be encrypted at rest (``cipher=`` on :func:`seal_record` / :func:`open_record`, or an encrypted
disk). Nothing here logs, and no error repeats a value a row holds: errors name the row key, the check and the part
of a run.
"""

from __future__ import annotations

import hmac
import json
import re
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any, Literal, NamedTuple, Protocol, runtime_checkable

from pydantic import BaseModel

from jevtools.candidates import Channel
from jevtools.canonical import jsonable, sha256_of
from jevtools.context import Context, Observation, Turn
from jevtools.decision import PENDING_TTL, Pending, ToolCall
from jevtools.errors import RunRecordError, RunStoreError
from jevtools.loop import Entity, LoopObservation, LoopStep, LoopUsage, PausedRun
from jevtools.redact import Redactor, secret_tag

RUN_FORMAT = "jevtools/runs/1"
"""The format every sealed row names (and its MAC binds)."""
RUN_TTL = timedelta(hours=24)
"""How long a paused run waits in a durable store (it outlives its card's 15 minutes)."""
EXECUTED_TTL = timedelta(days=7)
"""How long a durable store remembers a done key (and keeps its observation for replay)."""

_PREFIX = b"jr1."
_MAC_HEX = 64
_KINDS = ("run", "execution", "meta")
_OBSERVATION_CLASSES: dict[str, type[Observation]] = {"Observation": Observation, "LoopObservation": LoopObservation}


# ====================================================================================================================
# Results and the protocol
# ====================================================================================================================


@dataclass(frozen=True)
class RunTaken:
    """The run was claimed before (resumed), or a sibling card of its call was: it never resumes again."""

    pending_id: str
    spent_by: str | None = None
    """The sibling pending id whose claim spent it; ``None`` when it was claimed itself."""


class RunClaim(NamedTuple):
    """A claimed run (``claim[0]``) and the claim's random token (:meth:`RunStore.release_run`)."""

    run: PausedRun
    token: str


@dataclass(frozen=True)
class ExecutionEntry:
    """What :meth:`RunStore.begin_execution` found: ``claimed`` (this caller runs the key now), ``running`` (another
    caller holds it, or held it and was interrupted: in doubt) or ``done`` (with the recorded observation)."""

    state: Literal["claimed", "running", "done"]
    observation: LoopObservation | None = None


class RunCipher(Protocol):
    """Encryption at rest for a durable store's rows (Fernet-like). The MAC is checked after :meth:`decrypt`, so a
    cipher that does not authenticate still adds secrecy without weakening integrity."""

    def encrypt(self, data: bytes) -> bytes: ...

    def decrypt(self, token: bytes) -> bytes: ...


@runtime_checkable
class RunStore(Protocol):
    """Paused runs and the execution ledger of the Agents that share one store.

    For the paused-run methods ``principal`` is :func:`principal_tag` of the requester and scope a row belongs to: a
    durable store keys every row by it, so another requester or scope finds no run. :class:`InMemoryRunStore` ignores
    it for runs (its runs are the Agent's own, or admitted fully by ``Agent._admit``). For the ledger methods it is
    :func:`owner_tag` of the scope alone: a key belongs to the user, whatever the profile of one request. No method
    may let a store error, a row that does not verify or a refused admission reach an executor:
    :class:`~jevtools.errors.RunRecordError` for a row that does not verify, :class:`~jevtools.errors.RunStoreError`
    for any other failure."""

    durable: bool

    def bind(self, id_key_tag: str) -> None:
        """Durable: seal ``id_key_tag`` (a keyed tag of the router's ``id_key``) into the store on first use, and
        raise :class:`~jevtools.errors.RunStoreError` when it holds another. In memory: nothing."""

    def put_run(self, principal: str, run: PausedRun) -> bool:
        """Keep ``run`` under its pending id (durable: under ``run:<principal>:<pending_id>``, sealed, replacing a
        paused row of that key). ``False`` when a tombstone holds the key (the card was claimed before)."""

    def claim_run(
        self, principal: str, pending_id: str, admit: Callable[[PausedRun], None]
    ) -> RunClaim | RunTaken | None:
        """Atomically: read (durable: verify and decode) the paused run, call ``admit(run)``, which raises to refuse
        (nothing is claimed), then take it (durable: replace it, and every paused row of its principal whose verified
        body carries its ``call_tag``, by a sealed tombstone). ``None``: no row, or it expired. :class:`RunTaken`: a
        tombstone holds the key."""

    def release_run(self, principal: str, claim: RunClaim) -> None:
        """Undo a claim whose resume failed before any executor ran: put the run back and revert the sibling
        tombstones this claim wrote (matched by its token). Nothing when the key is not held by this claim."""

    def begin_execution(self, principal: str, key: str, token: str, tool: str) -> ExecutionEntry:
        """Claim ``key`` for ``token`` (``claimed``) unless it is running (``running``) or done (``done``, with its
        observation). A durable store never claims over a row that does not verify (it raises
        :class:`~jevtools.errors.RunRecordError`: in doubt)."""

    def finish_execution(self, principal: str, key: str, token: str, observation: LoopObservation) -> None:
        """Record the claimed ``key`` done with its observation."""

    def abort_execution(self, principal: str, key: str, token: str) -> None:
        """The execution of the claimed ``key`` was interrupted, and its executor may have run.
        :class:`InMemoryRunStore` forgets the key (it may run again, as before stores existed); a durable store keeps
        the row ``running``, so the key stays in doubt."""

    def executed(self, principal: str, key: str) -> LoopObservation | None:
        """The observation of ``key`` when it is done for ``principal``, else ``None`` (running, absent, expired)."""


TAKEN_MAX = 10_000
"""How many claimed ids an :class:`InMemoryRunStore` remembers once their cards have expired: a tombstone younger
than :data:`~jevtools.decision.PENDING_TTL` is kept over the cap, since a card of its run may still be resumed."""


@dataclass(frozen=True)
class _Taken:
    """The tombstone of a claimed id in an :class:`InMemoryRunStore`: what admits a later claim (the claimed run
    without its turns, observations, steps and base context, :func:`_admission_view`; a spent sibling whole, which a
    release puts back), the claim's token, the id whose claim spent it (``None``: claimed itself; the claim carries
    the run) and when it was laid (the store's monotonic clock)."""

    run: PausedRun
    token: str
    spent_by: str | None
    at: float = 0.0


def _admission_view(run: PausedRun) -> PausedRun:
    """``run`` as a tombstone keeps it: what ``Agent._admit`` reads (its tags, digests, host settings and handle,
    whose state holds the conversation: admission compares the whole handle), without the base context, turns,
    observations, steps and entities a remembered claim need not hold."""
    return replace(run, base=Context(), messages=[], observations=[], steps=[], decisions=[], outcomes={},
                   contents=set(), notes=[], entity_ids=[], entity_snapshot=[], entities=None,
                   catalog=None)  # fmt: skip


class InMemoryRunStore:
    """The default run store: ``durable = False``. Live :class:`~jevtools.loop.PausedRun` objects by pending id (no
    serialization or expiry) and an in-process ledger by principal and key, under one lock. One store per Agent keeps
    an Agent's behaviour as it was before stores existed. Agents sharing one admit each other's runs fully
    (``Agent._admit``: requester, scope, policy, catalog, host settings, the sealed handle), and a key running in
    another Agent is in doubt (not waited on). A claim leaves a tombstone, as a durable store's does, for the claimed
    id and every paused run showing the same call (``call_tag``): a later claim of one is admitted as the run was and
    then :class:`RunTaken`, so an Agent whose router still holds the card never rebuilds the run from it and runs its
    reply again (DECISIONS "§6.5 a run claimed from a shared in-memory store never resumes again"). A tombstone is
    kept at least :data:`~jevtools.decision.PENDING_TTL`, as long as a card of its run can live, and beyond that
    only while fewer than ``taken_max`` (:data:`TAKEN_MAX`) are kept (DECISIONS "§6.5 an in-memory tombstone outlives
    its card"); pausing again under a claimed id replaces its tombstone."""

    durable = False

    def __init__(self, *, taken_max: int = TAKEN_MAX) -> None:
        self._runs: dict[str, PausedRun] = {}
        self._taken: OrderedDict[str, _Taken] = OrderedDict()
        self._taken_max = taken_max
        self._clock: Callable[[], float] = time.monotonic
        self._ledger: dict[tuple[str, str], tuple[str, str, LoopObservation | None]] = {}
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._runs)

    def __repr__(self) -> str:
        return f"InMemoryRunStore({len(self)} paused runs, {len(self._ledger)} keys)"

    def bind(self, id_key_tag: str) -> None:
        return None

    def put_run(self, principal: str, run: PausedRun) -> bool:
        with self._lock:
            self._taken.pop(run.pending_id, None)
            self._runs[run.pending_id] = run
        return True

    def claim_run(
        self, principal: str, pending_id: str, admit: Callable[[PausedRun], None]
    ) -> RunClaim | RunTaken | None:
        with self._lock:
            run = self._runs.get(pending_id)
            if run is None:
                taken = self._taken.get(pending_id)
                if taken is None:
                    return None
                admit(taken.run)  # another requester is refused as for the live run, never told it was claimed
                return RunTaken(pending_id, taken.spent_by)
            admit(run)  # raises to refuse: the run stays
            token = secrets.token_hex(16)
            del self._runs[pending_id]
            now = self._clock()
            self._tombstone(pending_id, _Taken(_admission_view(run), token, None, now))
            if run.call_tag is not None:
                for other, sibling in [(i, r) for i, r in self._runs.items() if r.call_tag == run.call_tag]:
                    del self._runs[other]
                    self._tombstone(other, _Taken(sibling, token, pending_id, now))
            return RunClaim(run, token)

    def _tombstone(self, pending_id: str, taken: _Taken) -> None:
        self._taken[pending_id] = taken
        self._taken.move_to_end(pending_id)
        expired = taken.at - PENDING_TTL.total_seconds()
        while len(self._taken) > self._taken_max and next(iter(self._taken.values())).at < expired:
            self._taken.popitem(last=False)  # only once no card of its run can be resumed: else it would run again

    def release_run(self, principal: str, claim: RunClaim) -> None:
        with self._lock:
            held = self._taken.get(claim.run.pending_id)
            if held is None or held.token != claim.token or held.spent_by is not None:
                return  # not this claim's (forged, stale, or released already): fail closed
            for pending_id, taken in list(self._taken.items()):
                if taken.token == claim.token:
                    del self._taken[pending_id]
                    self._runs.setdefault(pending_id, claim.run if taken.spent_by is None else taken.run)

    def begin_execution(self, principal: str, key: str, token: str, tool: str) -> ExecutionEntry:
        with self._lock:
            held = self._ledger.get((principal, key))
            if held is None:
                self._ledger[(principal, key)] = ("running", token, None)
                return ExecutionEntry("claimed")
            if held[0] == "done":
                return ExecutionEntry("done", held[2])
            return ExecutionEntry("running")

    def finish_execution(self, principal: str, key: str, token: str, observation: LoopObservation) -> None:
        with self._lock:
            held = self._ledger.get((principal, key))
            if held is not None and held[:2] == ("running", token):
                self._ledger[(principal, key)] = ("done", token, observation)

    def abort_execution(self, principal: str, key: str, token: str) -> None:
        with self._lock:
            held = self._ledger.get((principal, key))
            if held is not None and held[:2] == ("running", token):
                del self._ledger[(principal, key)]

    def executed(self, principal: str, key: str) -> LoopObservation | None:
        with self._lock:
            held = self._ledger.get((principal, key))
        return held[2] if held is not None and held[0] == "done" else None


# ====================================================================================================================
# Keys and tags
# ====================================================================================================================


def principal_tag(id_key: bytes, requester_sha256: str, scope: str) -> str:
    """Who a row belongs to: ``secret_tag(id_key, "run-principal", requester_sha256, scope)``. Keyed, because
    ``requester_sha256`` is an unkeyed hash of the profile and would confirm a guess of a secret in it."""
    return secret_tag(id_key, "run-principal", requester_sha256, scope)


def owner_tag(id_key: bytes, scope: str) -> str:
    """Who an executed key and a finished resume belong to: ``secret_tag(id_key, "run-owner", scope)``, the scope
    alone (DECISIONS "§6.5 idempotency across processes"). Not the requester: a host that passes a per-request context
    (one more profile field) to one call and none to the next is still one user, and a key runs at most once for it.
    Without a scope (a default Agent) the owner is one per ``id_key``, so the key alone decides, as before stores."""
    return secret_tag(id_key, "run-owner", scope)


def call_tag(id_key: bytes, principal: str, call: ToolCall) -> str:
    """The keyed tag of the call a card shows, for one principal: ``secret_tag(id_key, "run-call-card", principal,
    name, sha256(arguments))``, the router's call identity (``_call_key``) under a key. Two cards of one call carry the
    same tag; claiming one spends the others for the run's lifetime."""
    return secret_tag(id_key, "run-call-card", principal, call.name, sha256_of(jsonable(call.arguments)))


def run_row_key(principal: str, pending_id: str) -> str:
    """``run:<principal>:<pending_id>``."""
    return f"run:{principal}:{pending_id}"


def execution_row_key(principal: str, key: str) -> str:
    """``exec:<owner>:<idempotency key>`` (``principal`` is the key's :func:`owner_tag`)."""
    return f"exec:{principal}:{key}"


META_ROW_KEY = "meta:binding"
"""The row a durable store binds its ``id_key`` tag in (``kind = "meta"``)."""


def binding_tag(id_key: bytes) -> str:
    """What a durable store binds: ``secret_tag(id_key, "jevtools-run-store-binding")``."""
    return secret_tag(id_key, "jevtools-run-store-binding")


# ====================================================================================================================
# Sealed records
# ====================================================================================================================


def _mac(key: bytes, row_key: str, kind: str, payload: bytes) -> str:
    message = RUN_FORMAT.encode() + b"\x1f" + row_key.encode("utf-8") + b"\x1f" + kind.encode() + b"\x1f" + payload
    return hmac.new(key, message, sha256).hexdigest()


def _stamp(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError("record times must be timezone-aware")
    return moment.isoformat(timespec="microseconds")


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def seal_record(
    key: bytes,
    row_key: str,
    kind: str,
    body: Mapping[str, Any],
    *,
    written_at: datetime,
    expires_at: datetime,
    cipher: RunCipher | None = None,
) -> bytes:
    """``b"jr1." + mac_hex + b"." + payload`` (encrypted with ``cipher`` when given), where ``payload`` is the JSON
    envelope ``{"format", "kind", "key", "written_at", "expires_at", "body"}`` (``json.dumps``, not the canonical
    form, so no text is NFC-folded) and the MAC is HMAC-SHA256 under ``key`` over the format, the row key, the kind
    and the payload bytes: a row copied to another key, or read as another kind, does not verify."""
    if kind not in _KINDS:
        raise ValueError(f"unknown record kind {kind!r}")
    envelope = {"format": RUN_FORMAT, "kind": kind, "key": row_key, "written_at": _stamp(written_at),
                "expires_at": _stamp(expires_at), "body": dict(body)}  # fmt: skip
    try:
        payload = _dumps(envelope).encode("utf-8")
    except (TypeError, ValueError):
        raise RunStoreError(f"{row_key}: the record is not JSON") from None
    sealed = _PREFIX + _mac(key, row_key, kind, payload).encode() + b"." + payload
    return cipher.encrypt(sealed) if cipher is not None else sealed


def open_record(
    key: bytes, row_key: str, kind: str, value: bytes, *, cipher: RunCipher | None = None
) -> tuple[dict[str, Any], datetime]:
    """``(body, expires_at)`` of a sealed row, or :class:`~jevtools.errors.RunRecordError` naming the row key and the
    failed check, in order: ``cipher``, ``prefix``, ``mac`` (compared before anything is parsed), ``json``,
    ``format``, ``kind``, ``key``, ``expires_at_format``. It does not judge expiry: the store compares ``expires_at``
    with its clock after the MAC, and treats an expired row as absent (a row that does not verify is never
    expired)."""

    def fail(check: str) -> RunRecordError:
        return RunRecordError(f"{row_key}: {check}", row_key=row_key, check=check)

    if cipher is not None:
        try:
            value = cipher.decrypt(value)
        except Exception:  # noqa: BLE001 - any failure of the cipher is a row that does not verify
            raise fail("cipher") from None
    if not isinstance(value, (bytes, bytearray)):
        raise fail("prefix")
    raw = bytes(value)
    head = len(_PREFIX) + _MAC_HEX
    if not raw.startswith(_PREFIX) or len(raw) <= head or raw[head : head + 1] != b".":
        raise fail("prefix")
    mac, payload = raw[len(_PREFIX) : head], raw[head + 1 :]
    if not re.fullmatch(rb"[0-9a-f]{64}", mac) or not hmac.compare_digest(
        mac, _mac(key, row_key, kind, payload).encode()
    ):
        raise fail("mac")
    try:
        envelope = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise fail("json") from None
    if not isinstance(envelope, dict) or not isinstance(envelope.get("body"), dict):
        raise fail("json")
    if envelope.get("format") != RUN_FORMAT:
        raise fail("format")
    if envelope.get("kind") != kind:
        raise fail("kind")
    if envelope.get("key") != row_key:
        raise fail("key")
    try:
        expires_at = datetime.fromisoformat(str(envelope.get("expires_at")))
    except ValueError:
        raise fail("expires_at_format") from None
    if expires_at.tzinfo is None:
        raise fail("expires_at_format")
    return envelope["body"], expires_at


# ====================================================================================================================
# Fidelity: what a run decodes to must equal what paused
# ====================================================================================================================


def _same(a: Any, b: Any) -> bool:
    """Equal in type and value, recursively: a model field by field (its declared fields, as read), a dict key by key
    in order (key types included), a list or tuple item by item; floats by ``==`` (so NaN is never the same)."""
    if type(a) is not type(b):
        return False
    if isinstance(a, BaseModel):
        return all(_same(getattr(a, name), getattr(b, name)) for name in type(a).model_fields)
    if isinstance(a, dict):
        if [(type(k), k) for k in a] != [(type(k), k) for k in b]:
            return False
        return all(_same(a[k], b[k]) for k in a)
    if isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b, strict=True))
    try:
        return bool(a == b)
    except Exception:  # noqa: BLE001 - a value that cannot compare is not the same
        return False


def _first_difference(a: BaseModel, b: BaseModel) -> str | None:
    """The first declared field of ``a`` that ``b`` does not reproduce (a field *name*, never a value)."""
    if type(a) is not type(b):
        return "class"
    for name in type(a).model_fields:
        if not _same(getattr(a, name), getattr(b, name)):
            return name
    return None


def _json_trip(doc: Any) -> Any:
    return json.loads(_dumps(doc))


def _dump(model: BaseModel, part: str, pending_id: str) -> dict[str, Any]:
    try:
        doc = model.model_dump(mode="json")
        _dumps(doc)
    except Exception:  # noqa: BLE001 - a value JSON cannot hold: refused, the value is not repeated
        raise RunStoreError(f"run {pending_id} does not round-trip: {part}") from None
    return doc


def _checked(model: BaseModel, back: BaseModel, part: str, pending_id: str) -> None:
    field = _first_difference(model, back)
    if field is not None:
        raise RunStoreError(f"run {pending_id} does not round-trip: {part} {field}")


def observation_document(observation: Observation) -> dict[str, Any]:
    """``{"class": "Observation" | "LoopObservation", "doc": model_dump(mode="json")}``;
    :class:`~jevtools.errors.RunStoreError` unless :func:`observation_from_document` reproduces it (types included:
    a ``datetime``, ``tuple``, ``set``, ``bytes``, ``Decimal`` or model in ``content`` would come back as another
    type)."""
    name = type(observation).__name__
    part = f"observation step {observation.step}"
    if _OBSERVATION_CLASSES.get(name) is not type(observation):
        raise RunStoreError(f"an observation of class {name} cannot be stored: {part}")
    doc = {"class": name, "doc": _dump(observation, part, "")}
    try:
        back = observation_from_document(_json_trip(doc))
    except RunRecordError:
        raise RunStoreError(f"the observation does not round-trip: {part}") from None
    field = _first_difference(observation, back)
    if field is not None:
        raise RunStoreError(f"the observation does not round-trip: {part} {field}")
    return doc


def observation_from_document(doc: Mapping[str, Any], *, where: str = "observation") -> Observation:
    """The observation of :func:`observation_document`, validated (``extra="forbid"``); every item's channel must be
    ``tool_output``. :class:`~jevtools.errors.RunRecordError` otherwise (``where`` names it)."""
    cls = _OBSERVATION_CLASSES.get(str(doc.get("class"))) if isinstance(doc, Mapping) else None
    if cls is None or not isinstance(doc.get("doc"), Mapping):
        raise _decode(where, "class")
    try:
        observation = cls.model_validate(doc["doc"])
    except Exception:  # noqa: BLE001 - pydantic's message quotes the input
        raise _decode(where, "fields") from None
    for item in getattr(observation, "items", ()):
        if item.channel is not Channel.TOOL_OUTPUT:
            raise _decode(where, "item channel")
    return observation


def _decode(where: str, check: str) -> RunRecordError:
    message = f"{where}: decode {check}"
    return RunRecordError(message, row_key=where, check=f"decode {check}")


def _stored_call(call: ToolCall, base: Context, catalog: Any = None) -> ToolCall:
    """A step's call as a stored run keeps it: :meth:`ToolCall.redacted` when the call has its record view; else (a
    step read back from the store, already stored redacted; a host router's call built by hand) its arguments with its
    secret paths, the catalog's secret slots and every profile secret of ``base`` the marker, as the Agent's
    observation of the call records it (``Agent._recorded_arguments``). ``redacted()`` of such a call holds no
    argument, so a restored run that paused again would store its earlier steps empty (DECISIONS "§6.5 a restored run
    stored again keeps its steps' arguments"); without ``catalog`` a secret slot whose name is no secret name, filled
    from a nested profile field, stayed in clear (DECISIONS "§6.5 a stored step call hides what its observation
    hides")."""
    if call._shown_known:
        return call.redacted()
    hidden = Redactor.of(catalog, base).arguments(call.name, call._path_redacted())
    return call.model_copy(update={"arguments": hidden})


def run_document(run: PausedRun, *, principal: str) -> dict[str, Any]:
    """The body a durable store seals for a paused run (``state = "paused"``). Not stored: the base context (only
    keyed tags of its requester and scope), earlier decisions and callables. ``steps`` keep their calls redacted.

    :class:`~jevtools.errors.RunStoreError` ``"run <id> does not round-trip: <part>"`` unless
    :func:`run_from_document` of the JSON-encoded body reproduces every turn, observation, snapshot entity and the
    handle in type and value: the restored run never decides on other values than the paused one."""
    pending = run.pending
    if pending is None:
        raise RunStoreError("a run without a pending handle cannot be stored")
    pid = pending.pending_id
    messages = [_dump(turn, f"message {i}", pid) for i, turn in enumerate(run.messages)]
    observations: list[dict[str, Any]] = []
    for observation in run.observations:
        name = type(observation).__name__
        part = f"observation step {observation.step}"
        if _OBSERVATION_CLASSES.get(name) is not type(observation):
            raise RunStoreError(f"run {pid} does not round-trip: {part} class")
        observations.append({"class": name, "doc": _dump(observation, part, pid)})
    steps = [_dump(s.model_copy(update={"call": _stored_call(s.call, run.base, run.catalog)})
                   if s.call is not None else s, f"step {s.step}", pid) for s in run.steps]  # fmt: skip
    shown = getattr(pending.call, "_shown", None) if pending.call is not None else None
    body: dict[str, Any] = {
        "state": "paused",
        "pending_id": pid,
        "principal": principal,
        "agent": run.agent,
        "pending": _dump(pending, "pending", pid),
        "pending_call_shown": jsonable(shown) if shown is not None else None,
        "scope_tag": run.scope_tag,
        "requester_tag": run.requester_tag,
        "host": {
            "trusted_tools": list(run.host.get("trusted_tools", ())),
            "secret_fields": list(run.host.get("secret_fields", ())),
        },  # fmt: skip
        "policy_sha256": run.policy_sha256,
        "catalog_sha256": run.catalog_sha256,
        "call_tag": run.call_tag,
        "run": {
            "messages": messages,
            "observations": observations,
            "turn": run.turn,
            "step": run.step,
            "steps": steps,
            "outcomes": dict(run.outcomes),
            "contents": sorted(run.contents),
            "stale": run.stale,
            "usage": _dump(run.usage, "usage", pid),
            "notes": list(run.notes),
        },
        "entity_ids": list(run.entity_ids),
        "entities": [_dump(e, f"entity {i}", pid) for i, e in enumerate(run.entity_snapshot)],
        "own_entities": run.entities is not None or run.own_entities,
    }
    try:
        trip = _json_trip(body)
    except (TypeError, ValueError):
        raise RunStoreError(f"run {pid} does not round-trip: body") from None
    try:
        back = run_from_document(trip, pid, principal=principal)
    except RunRecordError as exc:
        raise RunStoreError(f"run {pid} does not round-trip: {exc.check or 'decode'}") from None
    for i, (turn, again) in enumerate(zip(run.messages, back.messages, strict=True)):
        _checked(turn, again, f"message {i}", pid)
    for observation, again_o in zip(run.observations, back.observations, strict=True):
        _checked(observation, again_o, f"observation step {observation.step}", pid)
    for i, (entity, again_e) in enumerate(zip(run.entity_snapshot, back.entity_snapshot, strict=True)):
        _checked(entity, again_e, f"entity {i}", pid)
    assert back.pending is not None
    _checked(pending, back.pending, "pending", pid)
    if shown is not None and getattr(back.pending.call, "_shown", None) != shown:
        raise RunStoreError(f"run {pid} does not round-trip: pending call shown")
    if (back.turn, back.step, back.stale, back.outcomes, back.contents, back.notes) != (
        run.turn, run.step, run.stale, run.outcomes, run.contents, run.notes
    ):  # fmt: skip
        raise RunStoreError(f"run {pid} does not round-trip: run counters")
    return body


def _str(value: Any, where: str, check: str, *, optional: bool = False) -> Any:
    if (value is None and optional) or isinstance(value, str):
        return value
    raise _decode(where, check)


def _count(value: Any, where: str, check: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _decode(where, check)
    return value


def _strings(value: Any, where: str, check: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise _decode(where, check)
    return list(value)


def run_from_document(doc: Mapping[str, Any], pending_id: str, *, principal: str | None = None) -> PausedRun:
    """The paused run of :func:`run_document`, read back (``restored = True``, ``base`` a placeholder until an Agent
    admits it). The decode invariants hold even under a valid MAC: every model validates (``extra="forbid"``), an
    observation is an ``Observation`` or ``LoopObservation`` whose items are all ``tool_output``, every entity's
    channel is ``history`` and its id among ``entity_ids``, outcomes are ``ok``/``error``, counters are not negative,
    and the handle's ``pending_id`` is ``pending_id`` (the row key's), as the body's ``principal`` is ``principal``
    when given. :class:`~jevtools.errors.RunRecordError` otherwise, naming the row and the check."""
    where = run_row_key(principal or "?", pending_id)
    if not isinstance(doc, Mapping) or doc.get("state") != "paused":
        raise _decode(where, "state")
    if doc.get("pending_id") != pending_id:
        raise _decode(where, "pending_id")
    if principal is not None and doc.get("principal") != principal:
        raise _decode(where, "principal")
    body = doc.get("run")
    if not isinstance(body, Mapping):
        raise _decode(where, "run")
    try:
        pending = Pending.model_validate(doc.get("pending"))
    except Exception:  # noqa: BLE001 - pydantic's message quotes the input
        raise _decode(where, "pending") from None
    if pending.pending_id != pending_id:
        raise _decode(where, "pending id")
    shown = doc.get("pending_call_shown")
    if shown is not None:
        if not isinstance(shown, dict) or pending.call is None:
            raise _decode(where, "pending call shown")
        pending.call._shown = dict(shown)

    def models(raw: Any, cls: type[BaseModel], check: str) -> list[Any]:
        if not isinstance(raw, list):
            raise _decode(where, check)
        out = []
        for i, item in enumerate(raw):
            try:
                out.append(cls.model_validate(item))
            except Exception:  # noqa: BLE001 - pydantic's message quotes the input
                raise _decode(where, f"{check}[{i}]") from None
        return out

    messages: list[Turn] = models(body.get("messages"), Turn, "messages")
    raw_observations = body.get("observations")
    if not isinstance(raw_observations, list):
        raise _decode(where, "observations")
    observations = [observation_from_document(o, where=f"{where} observations[{i}]")
                    for i, o in enumerate(raw_observations)]  # fmt: skip
    steps: list[LoopStep] = models(body.get("steps"), LoopStep, "steps")
    try:
        usage = LoopUsage.model_validate(body.get("usage"))
    except Exception:  # noqa: BLE001
        raise _decode(where, "usage") from None
    outcomes = body.get("outcomes")
    if not isinstance(outcomes, dict) or not all(isinstance(k, str) and v in ("ok", "error")
                                                 for k, v in outcomes.items()):  # fmt: skip
        raise _decode(where, "outcomes")
    entity_ids = _strings(doc.get("entity_ids"), where, "entity_ids")
    entities: list[Entity] = models(doc.get("entities"), Entity, "entities")
    if any(e.channel is not Channel.HISTORY for e in entities):
        raise _decode(where, "entity channel")
    if not {e.id for e in entities} <= set(entity_ids):
        raise _decode(where, "entity ids")
    host = doc.get("host")
    if not isinstance(host, Mapping) or set(host) != {"trusted_tools", "secret_fields"}:
        raise _decode(where, "host")
    own_entities = doc.get("own_entities")
    if not isinstance(own_entities, bool):
        raise _decode(where, "own_entities")
    return PausedRun(
        base=Context(),
        messages=messages,
        observations=observations,
        turn=_count(body.get("turn"), where, "turn"),
        step=_count(body.get("step"), where, "step"),
        steps=steps,
        outcomes=dict(outcomes),
        contents=set(_strings(body.get("contents"), where, "contents")),
        stale=_count(body.get("stale"), where, "stale"),
        usage=usage,
        notes=_strings(body.get("notes"), where, "notes"),
        pending=pending,
        agent=_str(doc.get("agent"), where, "agent"),
        scope_tag=_str(doc.get("scope_tag"), where, "scope_tag", optional=True),
        requester_tag=_str(doc.get("requester_tag"), where, "requester_tag"),
        host={
            "trusted_tools": _strings(host["trusted_tools"], where, "host"),
            "secret_fields": _strings(host["secret_fields"], where, "host"),
        },  # fmt: skip
        policy_sha256=_str(doc.get("policy_sha256"), where, "policy_sha256"),
        catalog_sha256=_str(doc.get("catalog_sha256"), where, "catalog_sha256"),
        call_tag=_str(doc.get("call_tag"), where, "call_tag", optional=True),
        entity_ids=entity_ids,
        entity_snapshot=entities,
        restored=True,
        own_entities=own_entities,
    )


# ====================================================================================================================
# Tombstones and ledger rows
# ====================================================================================================================


def tombstone_document(
    pending_id: str, principal: str, token: str, claimed_at: datetime, *, spent_by: str | None = None
) -> dict[str, Any]:
    """The body that replaces a claimed run (``spent_by`` is ``None``) or a sibling card it spent (``spent_by``: the
    claimed id). It holds no payload; ``token`` is the claim's, so :meth:`RunStore.release_run` reverts only its
    own."""
    return {"state": "claimed", "pending_id": pending_id, "principal": principal, "token": token,
            "claimed_at": _stamp(claimed_at), "spent_by": spent_by}  # fmt: skip


def running_document(principal: str, key: str, token: str, tool: str, started_at: datetime) -> dict[str, Any]:
    """The ledger body of a claimed key (``running`` until it is done; in doubt if never finished)."""
    return {"state": "running", "principal": principal, "key": key, "token": token, "tool": tool,
            "started_at": _stamp(started_at)}  # fmt: skip


def done_document(
    principal: str, key: str, token: str, tool: str, observation: LoopObservation, finished_at: datetime
) -> dict[str, Any]:
    """The ledger body of a done key, with its observation (:func:`observation_document`, which refuses one that
    would not replay as itself)."""
    return {"state": "done", "principal": principal, "key": key, "token": token, "tool": tool,
            "finished_at": _stamp(finished_at), "observation": observation_document(observation)}  # fmt: skip


def execution_entry(body: Mapping[str, Any], *, principal: str, key: str) -> ExecutionEntry:
    """The :class:`ExecutionEntry` a verified ledger body records (``running`` → ``running``: in doubt). A body of
    another principal or key, or of another state, is :class:`~jevtools.errors.RunRecordError`."""
    where = execution_row_key(principal, key)
    if body.get("principal") != principal or body.get("key") != key:
        raise _decode(where, "key")
    state = body.get("state")
    if state == "running":
        return ExecutionEntry("running")
    if state == "done":
        observation = observation_from_document(body.get("observation") or {}, where=f"{where} observation")
        if not isinstance(observation, LoopObservation):
            raise _decode(where, "observation class")
        return ExecutionEntry("done", observation)
    raise _decode(where, "state")


__all__ = [
    "EXECUTED_TTL",
    "META_ROW_KEY",
    "RUN_FORMAT",
    "RUN_TTL",
    "ExecutionEntry",
    "InMemoryRunStore",
    "RunCipher",
    "RunClaim",
    "RunStore",
    "RunTaken",
    "binding_tag",
    "call_tag",
    "done_document",
    "execution_entry",
    "execution_row_key",
    "observation_document",
    "observation_from_document",
    "open_record",
    "owner_tag",
    "principal_tag",
    "run_document",
    "run_from_document",
    "run_row_key",
    "running_document",
    "seal_record",
    "tombstone_document",
]
