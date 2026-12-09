"""The Decision document and its emitted formats (spec §3.10, §9.1).

A Decision carries the outcome, the rule that fired, the proposed ``call``, the ``tool_calls`` to run now
(non-empty only for ``execute``), the confidence record, the prompt and the pending handle. It serializes to the
native canonical JSON (numbers rounded half-even to 4 decimals, argument values untouched), to an OpenAI assistant
message and to Anthropic ``tool_use`` blocks.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from jevtools._version import SPEC_VERSION
from jevtools.canonical import canonical_json, canonical_str, jsonable, round4, sha256_hex, short_id
from jevtools.explain import NOT_SHOWN, _p, explain_decision, readable_trace
from jevtools.policy import Outcome
from jevtools.redact import SECRET_MARKER, redact_value, scrub

if TYPE_CHECKING:
    from jevtools.context import Context
    from jevtools.policy import Policy
    from jevtools.spec.models import ToolSpec

PENDING_TTL = timedelta(minutes=15)
"""How long a pending confirm/clarify stays resumable (spec §7.2.4)."""

CALL_TEXT_MAX = 120
"""The longest call text a decision's one-line ``repr``/``str`` shows (longer ones end in ``…``)."""

ARGUMENTS_NOT_SHOWN = "arguments_not_shown"
"""The key a record document puts after a call's empty ``arguments`` when it cannot show them: the number of arguments
the call has (a decision rebuilt from a dump without a trace, DECISIONS "§3.10 / §14 a decision without its record
view")."""


def _r(x: float | None) -> float | None:
    return None if x is None else round4(x)


def _call_text(name: str, arguments: Mapping[str, Any]) -> str:
    """Python-call form: ``get_weather(city='Zurich', unit='fahrenheit')`` (``!r`` keeps it on one line)."""
    return f"{name}({', '.join(f'{key}={value!r}' for key, value in arguments.items())})"


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


# --------------------------------------------------------------------------------------------------------------------
# Ids (§3.10, §6.5)
# --------------------------------------------------------------------------------------------------------------------


def call_hash(trace_id: str, name: str, arguments: dict[str, Any]) -> str:
    """``sha256(trace_id ‖ name ‖ canonical(arguments))[:16]``: shared by call ids and idempotency keys."""
    return sha256_hex(trace_id + name + canonical_str(arguments))[:16]


def call_id(trace_id: str, name: str, arguments: dict[str, Any]) -> str:
    """``call_jev_<hash>``: re-emitting a decision yields the same id, so executors can dedupe."""
    return "call_jev_" + call_hash(trace_id, name, arguments)


def idempotency_key(trace_id: str, name: str, arguments: dict[str, Any]) -> str:
    """``idem_<hash>`` (spec §6.5)."""
    return "idem_" + call_hash(trace_id, name, arguments)


class DecisionIds(BaseModel):
    """``dec_``/``tr_``/``pnd_`` ids sharing one 16-hex digest."""

    model_config = ConfigDict(frozen=True)

    decision_id: str
    trace_id: str
    pending_id: str

    @classmethod
    def derive(cls, *parts: str) -> DecisionIds:
        """Deterministic ids from the round's content (e.g. ballot and response hashes plus the policy hash)."""
        digest = short_id("", "\x1f".join(parts))
        return cls(decision_id="dec_" + digest, trace_id="tr_" + digest, pending_id="pnd_" + digest)


# --------------------------------------------------------------------------------------------------------------------
# Parts
# --------------------------------------------------------------------------------------------------------------------


class _Doc(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ToolCall(_Doc):
    """A concrete call: name, validated arguments, deterministic id and idempotency key.

    ``secret_paths`` are the argument paths of the tool's secret slots (:mod:`jevtools.redact`): ``arguments`` holds
    their real values, for the executor, while the ids derive from :attr:`redacted_arguments` and ``str``/``repr``
    show those. :meth:`redacted` is the copy records keep. A call the router builds also knows how every outward
    text shows its arguments (``shown``: the secret paths and every profile secret the marker, DECISIONS "§3.5.1 /
    §14 secrets in every outward text"); that is then :attr:`redacted_arguments`. It is held in memory only: a call
    rebuilt from a document (``model_validate``; a JSON queue, LangGraph state, a shared pending store) or built by
    hand has no such view, and its records fail closed: ``str`` and ``repr`` show the name and the argument count,
    :attr:`redacted_arguments` is empty (DECISIONS "§3.10 / §14 a decision without its record view")."""

    name: str
    arguments: dict[str, Any]
    id: str
    idempotency_key: str
    secret_paths: tuple[tuple[str, ...], ...] = ()

    _shown: dict[str, Any] | None = PrivateAttr(default=None)

    _shown_known: bool = PrivateAttr(default=False)
    """True on a call :meth:`build` made (its view: ``shown``, else the arguments with the secret paths redacted) and
    on copies of it (``model_copy``, ``copy.deepcopy``, pickle). False on a call rebuilt from a dump or built by hand:
    which of its values are profile secrets is not known, so no record of it shows an argument. Never serialized."""

    @classmethod
    def build(cls, name: str, arguments: dict[str, Any], *, trace_id: str,
              secret_paths: Sequence[Sequence[str]] = (), shown: dict[str, Any] | None = None) -> ToolCall:  # fmt: skip
        """A call whose ids derive from ``(trace_id, name, arguments)`` with its secrets (``secret_paths``) replaced
        by the marker, or from ``shown`` (:meth:`jevtools.redact.Redactor.arguments`: every profile secret the marker
        too) when given: a hash of the real values would let anyone holding the key try every PIN."""
        paths = tuple(tuple(p) for p in secret_paths)
        hashed = shown if shown is not None else redact_value(arguments, paths) if paths else arguments
        call = cls(
            name=name,
            arguments=arguments,
            id=call_id(trace_id, name, hashed),
            idempotency_key=idempotency_key(trace_id, name, hashed),
            secret_paths=paths,
        )
        if shown is not None and shown != arguments:
            call._shown = dict(shown)
        call._shown_known = True
        return call

    @property
    def redacted_arguments(self) -> dict[str, Any]:
        """The arguments with every secret replaced by :data:`~jevtools.redact.SECRET_MARKER`; ``{}`` for a call
        without its view (:attr:`_shown_known`: rebuilt from a dump or built by hand), whose secrets are not known."""
        if self._shown is not None:
            return dict(self._shown)
        return self._path_redacted() if self._shown_known else {}

    def _path_redacted(self) -> dict[str, Any]:
        """The arguments with the secret paths alone redacted (what a caller that also hides every profile secret,
        the trace's :class:`~jevtools.redact.Redactor`, starts from)."""
        return dict(redact_value(self.arguments, self.secret_paths)) if self.secret_paths else dict(self.arguments)

    def redacted(self) -> ToolCall:
        """This call as records keep it: the same name and ids, the secrets replaced by the marker (no argument for a
        call without its view)."""
        if self._shown_known and not self.secret_paths and self._shown is None:
            return self
        return self.model_copy(update={"arguments": self.redacted_arguments})

    def _not_shown(self) -> int | None:
        """The argument count a record shows in place of the arguments of a call without its view, else ``None``."""
        return None if self._shown_known else len(self.arguments)

    def __str__(self) -> str:
        """Python-call form for logs and the quickstart: ``get_weather(city='Zurich', unit='fahrenheit')`` (secrets
        shown as the marker); ``name(N argument(s) not shown)`` for a call without its view."""
        hidden = self._not_shown()
        if hidden is not None:
            return f"{self.name}({hidden} argument(s) not shown)"
        return _call_text(self.name, self.redacted_arguments)

    @model_serializer(mode="wrap")
    def _dump(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """``secret_paths`` is dumped only when the tool has secrets: a dump of any other call is unchanged."""
        data: dict[str, Any] = handler(self)
        if not self.secret_paths:
            data.pop("secret_paths", None)
        return data

    def __repr_args__(self) -> Iterator[tuple[str | None, Any]]:
        """``repr`` shows the redacted arguments, as ``str`` does; for a call without its view none, and their count
        (``arguments_not_shown``, as a record document puts it)."""
        hidden = self._not_shown()
        for key, value in super().__repr_args__():
            yield key, (self.redacted_arguments if key == "arguments" else value)
            if key == "arguments" and hidden:
                yield ARGUMENTS_NOT_SHOWN, hidden

    def arguments_json(self) -> str:
        """Canonical JSON of the arguments (what OpenAI's ``function.arguments`` carries)."""
        return canonical_str(self.arguments)

    def to_openai(self) -> dict[str, Any]:
        """``{"id", "type": "function", "function": {"name", "arguments"}}``."""
        return {"id": self.id, "type": "function", "function": {"name": self.name, "arguments": self.arguments_json()}}

    def to_anthropic(self) -> dict[str, Any]:
        """``{"type": "tool_use", "id": "toolu_jev_…", "name", "input"}``."""
        suffix = self.id.removeprefix("call_jev_")
        return {"type": "tool_use", "id": "toolu_jev_" + suffix, "name": self.name, "input": jsonable(self.arguments)}

    def to_doc(self, *, with_ids: bool = True) -> dict[str, Any]:
        """Native form: ``{"name", "arguments"}`` for the proposed call; ``tool_calls`` entries add the ids."""
        doc: dict[str, Any] = {"name": self.name, "arguments": jsonable(self.arguments)}
        if with_ids:
            doc = {"id": self.id, **doc, "idempotency_key": self.idempotency_key}
        return doc


class PromptOption(_Doc):
    """One prompt option: a machine id (``ok``, ``alt:start:1``, ``change``, ``cancel``…) and its text."""

    id: str
    text: str


PromptKind = Literal["confirm", "menu", "open", "notice"]
"""``confirm`` card, clarify ``menu`` (slot, tool or yes/no), ``open`` question, or a refuse/abstain ``notice``."""


class Prompt(_Doc):
    """A templated prompt (§3.8.4): filled with candidate labels, never generated."""

    kind: PromptKind
    text: str
    options: list[PromptOption] = Field(default_factory=list)


class PendingAction(_Doc):
    """What a prompt option does on resume: ``bind`` a slot value, ``confirm``, ``cancel``, ``open`` a slot's
    question, or choose a ``tool``."""

    action: Literal["bind", "confirm", "cancel", "open", "tool"]
    slot: str | None = None
    value: Any = None
    label: str | None = None
    tool: str | None = None


def _redacted_action(action: PendingAction, paths: Sequence[Sequence[str]]) -> PendingAction:
    """``action`` with the value it binds redacted at the call's secret ``paths``, and its label (a typed secret's
    own text) the marker when the slot holds one."""
    if action.slot is None or action.value is None:
        return action
    update: dict[str, Any] = {"value": redact_value({action.slot: action.value}, paths)[action.slot]}
    if action.label is not None and any(tuple(p[:1]) == (action.slot,) for p in paths):
        update["label"] = SECRET_MARKER
    return action.model_copy(update=update)


class Pending(_Doc):
    """Resumable handle of a confirm/clarify (§3.8.5, §9.1). ``state`` holds router-private resume data
    (factors and bindings to reuse on a click, the conversation, the entity store)."""

    pending_id: str
    decision_id: str
    ballot_sha256: str
    response_sha256s: list[str] = Field(default_factory=list)
    call: ToolCall | None = None
    options: dict[str, PendingAction] = Field(default_factory=dict)
    created_at: datetime
    expires_at: datetime
    state: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def new(cls, *, pending_id: str, decision_id: str, ballot_sha256: str, created_at: datetime | None = None,
            ttl: timedelta = PENDING_TTL, **fields: Any) -> Pending:  # fmt: skip
        """A pending handle that expires ``ttl`` after ``created_at`` (default: now, UTC)."""
        created = created_at or datetime.now(timezone.utc)
        return cls(pending_id=pending_id, decision_id=decision_id, ballot_sha256=ballot_sha256, created_at=created,
                   expires_at=created + ttl, **fields)  # fmt: skip

    _hidden: frozenset[str] = PrivateAttr(default=frozenset())

    _hidden_known: bool = PrivateAttr(default=False)
    """True once :meth:`hide` has run (the router always calls it on a card's handle). False on a handle rebuilt from
    a dump (a shared pending store keeps its cards as JSON; private attributes are not dumped), built by hand, or a
    store's mark: ``repr`` then fails closed (DECISIONS "§3.10 / §14 a decision without its record view"). Never
    serialized."""

    def expired(self, now: datetime | None = None) -> bool:
        """Whether the handle can no longer be resumed."""
        return (now or datetime.now(timezone.utc)) >= self.expires_at

    def hide(self, secrets: Iterable[str]) -> Pending:
        """Mark the profile secrets ``repr`` shows as the marker (:attr:`jevtools.redact.Redactor.secrets`; held in
        memory only); returns this handle."""
        self._hidden = frozenset(secrets)
        self._hidden_known = True
        return self

    def _kind(self) -> str:
        """``confirm`` (an option confirms), ``mark`` (a pending store's mark, :mod:`jevtools.marks`) or ``clarify``."""
        from jevtools.marks import CONSUMED_STATE

        if any(action.action == "confirm" for action in self.options.values()):
            return "confirm"
        return "mark" if CONSUMED_STATE in self.state else "clarify"

    def __repr_args__(self) -> Iterator[tuple[str | None, Any]]:
        """The handle holds a secret's real value to resume with (DECISIONS "§3.5.1 / §14 secrets never leave the
        host"), so ``repr`` (and with it ``repr`` of the decision) shows the options' values redacted at the call's
        secret paths, every profile secret the router hid the marker (DECISIONS "§3.5.1 / §14 secrets in every
        outward text"), and only the keys of the router-private ``state``. Without the record view
        (:attr:`_hidden_known`: a handle rebuilt from a dump has lost the hidden secrets and its call's ``shown``
        arguments) only the id, the kind, the expiry and the option ids."""
        if not self._hidden_known:
            yield "pending_id", self.pending_id
            yield "kind", self._kind()
            yield "expires_at", self.expires_at
            yield "options", sorted(self.options)
            return
        paths = self.call.secret_paths if self.call is not None else ()
        for key, value in super().__repr_args__():
            if key == "options" and (paths or self._hidden):
                value = {k: _scrubbed_action(_redacted_action(a, paths), self._hidden) for k, a in self.options.items()}
            elif key == "state":
                value = sorted(self.state)
            yield key, value


def _scrubbed_action(action: PendingAction, hidden: frozenset[str]) -> PendingAction:
    """``action`` with every profile secret in ``hidden`` the marker in the value it binds and its label."""
    if not hidden:
        return action
    return action.model_copy(update={"value": scrub(action.value, hidden), "label": scrub(action.label, hidden)})


class Confidence(_Doc):
    """The confidence record (§3.7, §3.10). ``call`` is the final C; W/PI/L/J are always recorded."""

    call: float
    tier: str
    composition: str
    W: float
    PI: float
    L: float
    J: float | None = None
    calibrated: bool = False
    execute_at: float | None = None
    """``None`` when the tier never auto-executes (critical, uncertified)."""
    confirm_at: float | None = None

    def to_doc(self) -> dict[str, Any]:
        """Native form with rounded numbers."""
        return {
            "call": _r(self.call), "tier": self.tier, "composition": self.composition, "W": _r(self.W),
            "PI": _r(self.PI), "L": _r(self.L), "J": _r(self.J), "calibrated": self.calibrated,
            "execute_at": _r(self.execute_at), "confirm_at": _r(self.confirm_at),
        }  # fmt: skip


class Bottleneck(_Doc):
    """The weakest slot and its shape (``ambiguous``, ``missing``, ``diffuse``, ``out_of_pool``…)."""

    slot: str
    shape: str


class AlternativeReport(_Doc):
    """A runner-up value in a slot report; ``part`` names the list/record part it belongs to."""

    value: Any
    p: float
    part: str | None = None

    def to_doc(self) -> dict[str, Any]:
        doc: dict[str, Any] = {"part": self.part} if self.part is not None else {}
        return {**doc, "value": jsonable(self.value), "p": _r(self.p)}


class SlotReport(_Doc):
    """Per-slot summary in the Decision: elected value, its probability, stakes, channel and alternatives."""

    value: Any
    p: float
    stakes: str
    channel: str | None = None
    alternatives: list[AlternativeReport] = Field(default_factory=list)

    def to_doc(self) -> dict[str, Any]:
        return {
            "value": jsonable(self.value), "p": _r(self.p), "stakes": self.stakes, "channel": self.channel,
            "alternatives": [a.to_doc() for a in self.alternatives],
        }  # fmt: skip


class DecisionUsage(_Doc):
    """Resource use of the whole decision."""

    jev_calls: int = 0
    jev_input_tokens: int = 0
    llm_calls: int = 0
    cost_usd: float | None = None


# --------------------------------------------------------------------------------------------------------------------
# Decision
# --------------------------------------------------------------------------------------------------------------------


class Decision(BaseModel):
    """The native decision (spec §3.10). ``tool_calls`` is non-empty only when ``outcome == "execute"``."""

    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True)

    spec: str = SPEC_VERSION
    decision_id: str
    trace_id: str
    outcome: Outcome
    rule: str
    call: ToolCall | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    confidence: Confidence | None = None
    """``None`` when no tool was decided (abstain on ``NO_TOOL``, backend failure)."""
    bottleneck: Bottleneck | None = None
    slots: dict[str, SlotReport] = Field(default_factory=dict)
    gates: dict[str, float] = Field(default_factory=dict)
    flags: list[str] = Field(default_factory=list)
    prompt: Prompt | None = None
    pending: Pending | None = None
    rounds: int = 1
    usage: DecisionUsage = Field(default_factory=DecisionUsage)
    content: str | None = None
    """Text for abstain/escalate handoffs (from ``text_llm`` or the Escalator); not part of the native document."""
    trace: Any = None
    """The :class:`jevtools.trace.Trace` warrant; not part of the native document."""

    _hidden: frozenset[str] = PrivateAttr(default=frozenset())
    """The profile secrets the router hid from every record (:attr:`jevtools.redact.Redactor.secrets`; in memory
    only): the card or menu text and the handoff text show them to the requester, the records do not."""

    _hidden_known: bool = PrivateAttr(default=False)
    """True once :meth:`hide` has run (the router always calls it): :attr:`_hidden` is the profile secrets of this
    decision. False on a decision rebuilt from a dump (``model_validate(model_dump())`` drops private attributes) or
    built by hand: ``repr``, ``str`` and :meth:`explain` then fail closed (DECISIONS "§3.10 / §14 a decision without
    its record view"). Never serialized."""

    def hide(self, secrets: Iterable[str]) -> Decision:
        """Mark the profile secrets every record of this decision hides (:meth:`to_doc` with ``redacted``,
        ``repr``, ``str``, :meth:`explain`), though the requester's card, menu and handoff text show them (DECISIONS
        "§3.5.1 / §14 the requester sees no hidden value"); returns this decision."""
        self._hidden = frozenset(secrets)
        self._hidden_known = True
        return self

    def __repr_args__(self) -> Iterator[tuple[str | None, Any]]:
        """The field view rich and devtools show is a record (logs keep it): the prompt, the handoff text and the
        bottleneck with every hidden secret the marker. Without the record view (:attr:`_hidden_known`: a decision
        rebuilt from a dump has lost the hidden secrets and its calls' ``shown`` arguments) it fails closed as ``repr``
        does (DECISIONS "§3.10 / §14 a decision without its record view")."""
        if not self._hidden_known:
            yield from self._blind_repr_args()
            return
        for key, value in super().__repr_args__():
            if key in ("prompt", "content") and self._hidden and value is not None:
                value = value.model_copy(update=scrub(value.model_dump(), self._hidden, doc=True)) \
                    if key == "prompt" else scrub(value, self._hidden)  # fmt: skip
            elif key == "bottleneck" and self._hidden and value is not None:
                value = value.model_copy(update={"slot": scrub(value.slot, self._hidden)})
            yield key, value

    def _blind_repr_args(self) -> Iterator[tuple[str | None, Any]]:
        """The field view without the record view: each call as :meth:`_record_call` shows it (an emitted call other
        than ``call`` as its name and argument count), no prompt or option text, no handoff text, the bottleneck slot
        only from the trace, and of the pending handle only its id and option ids."""
        for key, value in super().__repr_args__():
            if key == "call" and value is not None:
                value = self._record_call(None)
            elif key == "tool_calls":
                call_id = self.call.id if self.call is not None else None
                value = [self._record_call(None) if c.id == call_id else f"{c.name}({len(c.arguments)} argument(s) "
                         "not shown)" for c in self.tool_calls]  # fmt: skip
            elif key == "prompt" and value is not None:
                value = value.model_copy(update={"text": NOT_SHOWN, "options": [
                    o.model_copy(update={"text": NOT_SHOWN}) for o in value.options]})  # fmt: skip
            elif key == "content" and value is not None:
                value = NOT_SHOWN
            elif key == "bottleneck" and value is not None:
                value = value.model_copy(update={"slot": self._record_bottleneck() or NOT_SHOWN})
            elif key == "pending" and value is not None:
                value = (f"Pending(pending_id={value.pending_id!r}, options={sorted(value.options)!r}, "
                         "call and values not shown)")  # fmt: skip
            yield key, value

    def _record_call(self, limit: int | None = CALL_TEXT_MAX) -> str | None:
        """The call as records show it (``None`` without a call): its record arguments with every hidden secret the
        marker (scrubbed before formatting, clipped to ``limit`` after); without the record view (:attr:`_hidden_known`)
        the call the trace recorded (redacted when it was built), else only the name and the argument count."""
        if self.call is None:
            return None
        if self._viewed(self.call):
            text = _call_text(self.call.name, scrub(self.call.redacted_arguments, self._hidden))
        else:
            recorded = self._traced_call()
            if recorded is None:
                return f"{self.call.name}({len(self.call.arguments)} argument(s) not shown)"
            text = _call_text(str(recorded.get("name")), recorded["arguments"])
        return text if limit is None else _clip(text, limit)

    def _viewed(self, call: ToolCall) -> bool:
        """Whether this decision and ``call`` both have their record view (the router gives every decision and call
        it builds one): their records then show the call's :attr:`ToolCall.redacted_arguments`, every hidden secret
        the marker; else they fail closed (DECISIONS "§3.10 / §14 a decision without its record view")."""
        return self._hidden_known and call._shown_known

    def _call_record_arguments(
        self, call: ToolCall, catalog: Iterable[ToolSpec] | None = None, context: Context | None = None
    ) -> dict[str, Any] | None:
        """``call``'s arguments as a record outside the decision keeps them (the MCP adapter's loop observation): its
        :attr:`ToolCall.redacted_arguments` when the call has its view; else, for ``call`` itself (or the emitted call
        with its id), the trace's (redacted when it was built); else its arguments with its secret paths, ``catalog``'s
        secret slots and every profile secret of ``context`` and of this decision's record view the marker, as
        ``Agent.execute`` records such a call. ``None`` when nothing could hide its profile secrets (a decision without
        its record view, no trace of the call, no ``context`` or no ``catalog``): ``{}`` would let a lookup that only
        echoed an LLM-written argument vouch for it (DECISIONS "§6.4 an executed call without its record view keeps
        its arguments"), and without the catalog a secret slot filled from a nested profile field, under a name that
        is no secret name, would stay in clear (DECISIONS "§6.4 an observation without its call's view needs the
        catalog")."""
        if call._shown_known:
            return call.redacted_arguments
        recorded = self._traced_call() if self.call is not None and call.id == self.call.id else None
        if recorded is not None:
            return dict(jsonable(recorded["arguments"]))
        if not self._hidden_known and (context is None or catalog is None):
            return None
        from jevtools.redact import Redactor

        shown = Redactor.of(catalog, context).arguments(call.name, call._path_redacted())
        return scrub(shown, self._hidden) if self._hidden else shown

    def _traced_call(self) -> Mapping[str, Any] | None:
        """The call the trace recorded (``{"name", "arguments"}``, redacted when it was built), or ``None`` without a
        readable trace or a recorded call with arguments."""
        trace = readable_trace(self.trace)
        recorded = trace.call if trace is not None else None
        if not isinstance(recorded, Mapping) or not isinstance(recorded.get("arguments"), Mapping):
            return None
        return recorded

    def _record_arguments(self) -> dict[str, Any] | None:
        """``call``'s arguments as records keep them (``None`` without a call): with the record view its
        :attr:`ToolCall.redacted_arguments`; without it the trace's (redacted when it was built), else ``{}``."""
        if self.call is None:
            return None
        if self._viewed(self.call):
            return self.call.redacted_arguments
        recorded = self._traced_call()
        return dict(jsonable(recorded["arguments"])) if recorded is not None else {}

    def _blind_call_doc(self, call: ToolCall, *, with_ids: bool) -> dict[str, Any]:
        """``call``'s record document without the record view: ``call`` (and the emitted call with its id) as the
        trace recorded it, else ``{"name", "arguments": {}, "arguments_not_shown": N}`` (no key or value of the call
        shown; the count only when it has arguments); ``with_ids`` adds the ids as :meth:`ToolCall.to_doc` does."""
        recorded = self._traced_call() if self.call is not None and call.id == self.call.id else None
        doc: dict[str, Any]
        if recorded is not None:
            doc = {"name": str(recorded.get("name")), "arguments": jsonable(dict(recorded["arguments"]))}
        else:
            doc = {"name": call.name, "arguments": {}}
            if call.arguments:
                doc[ARGUMENTS_NOT_SHOWN] = len(call.arguments)
        if with_ids:
            doc = {"id": call.id, **doc, "idempotency_key": call.idempotency_key}
        return doc

    def _record_bottleneck(self) -> str | None:
        """The bottleneck slot as records show it: with the record view, every hidden secret the marker (a check
        refusal's slot is an argument key the proposer wrote); without it, the trace's (redacted when it was built),
        else none."""
        if self.bottleneck is None:
            return None
        if self._hidden_known:
            return str(scrub(self.bottleneck.slot, self._hidden))
        trace = readable_trace(self.trace)
        slot = trace.outcome.get("bottleneck") if trace is not None else None
        return slot if isinstance(slot, str) else None

    def __repr__(self) -> str:
        """One line, a record (DECISIONS "§3.10 Decision repr"): outcome, rule, the call (record arguments, clipped),
        C, the bottleneck and the ids. :meth:`__repr_args__` still gives rich and devtools every field, redacted."""
        c = self.confidence
        parts = [f"outcome={self.outcome.value!r}", f"rule={self.rule!r}", f"call={self._record_call()}",
                 f"C={round4(c.call) if c is not None else None}"]  # fmt: skip
        bottleneck = self._record_bottleneck()
        if bottleneck is not None:
            parts.append(f"bottleneck={bottleneck!r}")
        parts.append(f"decision_id={self.decision_id!r}")
        if self.pending_id is not None:
            parts.append(f"pending_id={self.pending_id!r}")
        return f"Decision({', '.join(parts)})"

    def __str__(self) -> str:
        """The log line: ``execute P9.read.execute get_weather(city='Zurich', unit='fahrenheit') C=0.92 [dec_…]``
        (each part only when set)."""
        parts = [self.outcome.value, self.rule]
        call = self._record_call()
        if call is not None:
            parts.append(call)
        if self.confidence is not None:
            parts.append(f"C={_p(self.confidence.call)}")
        bottleneck = self._record_bottleneck()
        if bottleneck is not None:
            parts.append(f"bottleneck={bottleneck}")
        parts.append(f"[{self.decision_id}]")
        return " ".join(parts)

    def explain(self, policy: Policy | None = None) -> str:
        """A multi-line account of this decision. It is a record: every secret that ``repr`` and
        ``to_doc(redacted=True)`` hide is the marker. With a trace: the trace's account (what ``jevtools explain``
        prints), then the prompt, pending id and handoff length. Without one: the same sections from the decision's
        own fields. ``policy`` names the thresholds: with a trace, those of the policy the trace names (else the
        thresholds the decision recorded, "as decided"); without one, the recorded thresholds always, and a given
        policy's as an unchecked second line (:func:`jevtools.explain.explain_decision`; never raises)."""
        return explain_decision(self, policy)

    @model_validator(mode="after")
    def _only_execute_emits(self) -> Decision:
        if self.tool_calls and self.outcome is not Outcome.EXECUTE:
            raise ValueError("tool_calls may be non-empty only when the outcome is execute")
        return self

    @property
    def pending_id(self) -> str | None:
        """Id of the pending handle, if any."""
        return self.pending.pending_id if self.pending is not None else None

    @property
    def finish_reason(self) -> str:
        """OpenAI ``finish_reason``: ``tool_calls`` when calls are emitted, else ``stop``."""
        return "tool_calls" if self.tool_calls else "stop"

    def to_doc(self, *, redacted: bool = False) -> dict[str, Any]:
        """The native document in normative key order (probabilities rounded; argument values untouched, except
        secrets). The secrets of ``call`` (:mod:`jevtools.redact`) are the marker unless the outcome is execute: a
        proposal on a card is no call anyone executes, and the pending handle holds what a resume needs. With
        ``redacted`` (what the adapters embed in message metadata, which checkpointers and tracing tools persist; the
        executable copy travels in the message's own tool calls) ``tool_calls`` and ``call`` hold the marker too, and
        so do the prompt and the bottleneck wherever a profile secret the records hide stands in them (:meth:`hide`;
        a check refusal's bottleneck is an argument key the proposer wrote). The document of any other outcome than
        execute is a record without ``redacted`` too: its prompt and bottleneck hide what its ``call`` and ``slots``
        hide, so no part of it shows a guessable secret as written beside the marker that hides it elsewhere (which
        would tell a reader that the value is the secret). What the requester sees is the prompt and bottleneck
        fields themselves, the message text and ``x_jev`` (DECISIONS "§3.5.1 / §14 the plain document of a card or a
        refusal is a record").

        Without the record view (:attr:`_hidden_known`: a decision rebuilt from a dump or built by hand) every such
        record fails closed (DECISIONS "§3.10 / §14 a decision without its record view"): ``call``, and an emitted call
        with its id, as the trace recorded it (redacted when it was built), else ``{"name", "arguments": {},
        "arguments_not_shown": N}``; any other emitted call that way too; the prompt's kind and option ids, each text
        :data:`~jevtools.explain.NOT_SHOWN`; the bottleneck slot the trace's, else ``NOT_SHOWN``. The executable
        document (execute, not ``redacted``) is unchanged."""
        executable = self.outcome is Outcome.EXECUTE and not redacted
        if executable or self._hidden_known:
            hide = self._hidden if not executable else frozenset()
            # a call without its own view (built by hand into a decision given one) fails closed as below
            call_doc = None if self.call is None else self.call.to_doc(with_ids=False) if executable else \
                self.call.redacted().to_doc(with_ids=False) if self.call._shown_known else \
                self._blind_call_doc(self.call, with_ids=False)  # fmt: skip
            tool_calls = [c.to_doc() if not redacted else c.redacted().to_doc() if c._shown_known else
                          self._blind_call_doc(c, with_ids=True) for c in self.tool_calls]  # fmt: skip
            bottleneck = (scrub(jsonable(self.bottleneck), hide) if hide else jsonable(self.bottleneck)) \
                if self.bottleneck is not None else None  # fmt: skip
            prompt = (scrub(jsonable(self.prompt), hide, doc=True) if hide else jsonable(self.prompt)) \
                if self.prompt is not None else None  # fmt: skip
        else:
            # a record without the record view (a decision rebuilt from a dump): fail closed (DECISIONS "§3.10 / §14
            # a decision without its record view")
            call_doc = self._blind_call_doc(self.call, with_ids=False) if self.call is not None else None
            tool_calls = [self._blind_call_doc(c, with_ids=True) for c in self.tool_calls]
            bottleneck = {"slot": self._record_bottleneck() or NOT_SHOWN, "shape": self.bottleneck.shape} \
                if self.bottleneck is not None else None  # fmt: skip
            prompt = {"kind": self.prompt.kind, "text": NOT_SHOWN,
                      "options": [{"id": o.id, "text": NOT_SHOWN} for o in self.prompt.options]} \
                if self.prompt is not None else None  # fmt: skip
        return {
            "spec": self.spec,
            "decision_id": self.decision_id,
            "trace_id": self.trace_id,
            "outcome": self.outcome.value,
            "rule": self.rule,
            "call": call_doc,
            "tool_calls": tool_calls,
            "confidence": self.confidence.to_doc() if self.confidence is not None else None,
            "bottleneck": bottleneck,
            "slots": {name: report.to_doc() for name, report in self.slots.items()},
            "gates": {name: _r(p) for name, p in self.gates.items()},
            "flags": list(self.flags),
            "prompt": prompt,
            "pending_id": self.pending_id,
            "rounds": self.rounds,
            "usage": jsonable(self.usage),
        }

    def to_json(self) -> bytes:
        """Canonical JSON of :meth:`to_doc`."""
        return canonical_json(self.to_doc())

    def _x_jev(self) -> dict[str, Any]:
        x: dict[str, Any] = {"outcome": self.outcome.value}
        if self.tool_calls:
            x["confidence"] = _r(self.confidence.call) if self.confidence is not None else None
            x["trace_id"] = self.trace_id
            x["idempotency_key"] = self.tool_calls[0].idempotency_key
            return x
        if self.prompt is not None and self.outcome in (Outcome.CONFIRM, Outcome.CLARIFY):
            x["options"] = [jsonable(o) for o in self.prompt.options]
            x["pending_id"] = self.pending_id
        x["trace_id"] = self.trace_id
        return x

    def to_openai_message(self) -> dict[str, Any]:
        """OpenAI-compatible assistant message (§3.10): tool calls on execute, the templated prompt on
        confirm/clarify/refuse, the handoff text (or ``""``) otherwise; ``x_jev`` carries the jevtools fields."""
        if self.tool_calls:
            return {
                "role": "assistant",
                "content": None,
                "tool_calls": [c.to_openai() for c in self.tool_calls],
                "x_jev": self._x_jev(),
            }
        text = self.prompt.text if self.prompt is not None else (self.content or "")
        return {"role": "assistant", "content": text, "x_jev": self._x_jev()}

    def to_anthropic_content(self) -> list[dict[str, Any]]:
        """Anthropic content blocks: ``tool_use`` blocks on execute, else one text block (none if empty)."""
        if self.tool_calls:
            return [c.to_anthropic() for c in self.tool_calls]
        text = self.prompt.text if self.prompt is not None else (self.content or "")
        return [{"type": "text", "text": text}] if text else []


__all__ = [
    "ARGUMENTS_NOT_SHOWN",
    "CALL_TEXT_MAX",
    "PENDING_TTL",
    "AlternativeReport",
    "Bottleneck",
    "Confidence",
    "Decision",
    "DecisionIds",
    "DecisionUsage",
    "Pending",
    "PendingAction",
    "Prompt",
    "PromptKind",
    "PromptOption",
    "SlotReport",
    "ToolCall",
    "call_hash",
    "call_id",
    "idempotency_key",
]
