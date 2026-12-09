"""The host context of a decision and the Jev ``state`` built from it (spec §3.5.1, §6).

``Context`` bundles the conversation (``messages``), the clock, the user profile, registered sources, loop
observations and the entity store. :func:`build_state` renders the *data-only* state that every question of a round
refers to, in the normative key order ``request, history, now, user, system, progress, observations``.
"""

from __future__ import annotations

import base64
import html
import json
import math
import re
import unicodedata
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from decimal import Decimal, localcontext
from functools import cached_property
from typing import TYPE_CHECKING, Any, Literal, TypeVar
from urllib.parse import unquote, unquote_plus
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
)

from jevtools.canonical import canonical_str, jsonable, sha256_of
from jevtools.preview import PREVIEW_CHARS, text_preview

if TYPE_CHECKING:
    from typing_extensions import Self

Role = Literal["user", "assistant", "system", "tool"]
Mode = Literal["turn", "loop", "widen", "resume", "fill", "verify"]
"""Round modes recorded in the Ballot (§3.5.7)."""

SETTING_FIELDS: tuple[str, ...] = ("now", "tz", "locale", "user", "shareable", "secret_fields", "include_system")
"""The context *settings* a host document may give (``jevtools.toml`` ``[context]``, an evaluation context file,
a per-request override); messages, sources, observations and entities travel separately."""

OVERRIDE_FIELDS: tuple[str, ...] = (*SETTING_FIELDS, "observations")
"""The context fields a per-request override may name at all (:func:`jevtools.adapters._router.merge_context`);
a host may allow fewer (``jevtools serve``: ``request_overrides``)."""

HOST_FIELDS: tuple[str, ...] = ("messages", "sources", "trusted_tools", "entities", "clock")
"""Context fields only host code sets, never a request override: the conversation is the request's own, sources
are registered by the host, and ``trusted_tools`` grants trust (a request naming a tool trusted would move its
output from the ``tool_output`` channel into ``registry``, §3.4.2)."""

Message = Mapping[str, Any]
"""An OpenAI-style chat message: ``{"role", "content", "tool_calls"?, "tool_call_id"?, "name"?}``."""

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


class Turn(BaseModel):
    """One conversation message, normalized from OpenAI-style dicts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    role: Role
    text: str = ""
    """Plain text content (text parts joined by newlines)."""
    name: str | None = None
    """For ``tool`` messages: the tool name, when the message carries it."""
    tool_call_id: str | None = None
    """For ``tool`` messages: the id of the assistant tool call this result answers."""
    tool_calls: tuple[dict[str, Any], ...] = ()
    """For ``assistant`` messages: OpenAI-shaped tool calls ``{"id", "type", "function": {"name", "arguments"}}``."""
    content: Any = None
    """The raw content (kept for tool results, which may be structured)."""
    failed: bool = False
    """For ``tool`` messages: the message itself flags the result as an error (``is_error``/``isError`` true, or
    ``status: "error"``, as the Anthropic and LangChain adapters carry it). Serialized only when true, so documents of
    unflagged conversations keep their bytes."""

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler):  # type: ignore[no-untyped-def]
        # no return annotation: one would replace the model's typed serialization schema with an untyped object
        doc: dict[str, Any] = handler(self)
        if not self.failed:
            doc.pop("failed", None)
        return doc

    @classmethod
    def from_message(cls, message: Message | Turn) -> Turn:
        """Normalize an OpenAI-style message (content may be a string, ``None`` or a list of parts)."""
        if isinstance(message, Turn):
            return message
        role = message.get("role", "user")
        if role == "developer":
            role = "system"
        content = message.get("content")
        if not isinstance(content, str) and _nested_deeper(content, MAX_NESTING):
            content = TOO_DEEP  # parsed already and too deep for any recursive walk (documents, jsonable, leaves)
        return cls(
            role=role,
            text=_text_of(content),
            name=message.get("name"),
            tool_call_id=message.get("tool_call_id"),
            tool_calls=tuple(_readable_call(call) for call in message.get("tool_calls") or ()),
            content=content,
            failed=role == "tool" and _flagged_failed(message),
        )

    def to_state(self) -> dict[str, str]:
        """The ``history`` entry: ``{"role", "text"}``."""
        return {"role": self.role, "text": self.text}


def _readable_call(call: Any) -> Any:
    """A tool call that nests deeper than :data:`MAX_NESTING` (its arguments handed over parsed, in any shape), as an
    OpenAI-shaped call whose arguments are the words it holds (``Observation._call_echoes`` reads them, and no
    recursive walk or serializer meets the nesting); any other call unchanged."""
    if not isinstance(call, Mapping) or not _nested_deeper(call, MAX_NESTING):
        return call
    name, _raw = call_arguments(call)
    words = " ".join(sorted(_echo_texts({k: v for k, v in call.items() if k not in ("id", "type")})))
    return {"id": call.get("id"), "type": "function", "function": {"name": name, "arguments": words}}


def _text_of(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [p.get("text", "") for p in content if isinstance(p, Mapping) and p.get("type", "text") == "text"]
        return "\n".join(part for part in parts if part)
    return TOO_DEEP if _nested_deeper(content, MAX_NESTING) else canonical_str(content)


def parse_messages(messages: str | Turn | Iterable[Message | Turn]) -> list[Turn]:
    """Accept a bare string (one user turn), a :class:`Turn` or a sequence of OpenAI-style messages/turns."""
    if isinstance(messages, str):
        return [Turn(role="user", text=messages, content=messages)]
    if isinstance(messages, Turn):
        return [messages]
    return [Turn.from_message(m) for m in messages]


_PATH_FIELD = re.compile(r"\.([^.\[\]]+)")
"""A field name in a leaf's path (``$.terms.to``, ``$.results[0].email``)."""
_ECHO_SPAN_WORDS = 8
"""The longest run of a phrase's words read as a value the call was made with (:meth:`Observation.names_an_echo`)."""
_ECHO_TEXT_CHARS = 2048
"""How much of a phrase :meth:`Observation.names_an_echo` reads."""
_MEMO = "_jevtools_memo"
"""Where an :class:`Observation` keeps what it computed from its content (``vouches``, ``unconfirmed``)."""


_O = TypeVar("_O", bound="Observation")


class Observation(BaseModel):
    """A tool result in loop mode (spec §6.3). Its full ``content`` never reaches Jev; only ``preview`` does."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    step: int
    tool: str
    status: Literal["ok", "error"] = "ok"
    content: Any = None
    """The full result (text or JSON). Late-bound into arguments by code; never sent to Jev."""
    preview: str | None = None
    """What ``state.observations`` shows (BM25-selected chunks, §6.2); ``None`` → the content's chunks, in order,
    up to :data:`~jevtools.preview.PREVIEW_CHARS` (no request to rank them against)."""
    arguments: dict[str, Any] = Field(default_factory=dict)
    """Arguments of the call that produced this result (rendered in ``progress``)."""
    summary: str | None = None
    """Short progress summary (``"1,412 words"``); defaults to a word count for text."""
    call_id: str | None = None

    _call_echoes: frozenset[str] = PrivateAttr(default=frozenset())
    """The words of the call's arguments when they did not read as a JSON object (``Context.all_observations``: JSON
    that does not parse, an array, or nesting deeper than :data:`MAX_NESTING`). ``arguments`` is then empty, but a
    host may still have run the call with them, so its result repeating them confirms nothing either. They also hold
    whatever else the call carried outside the fields read as its arguments (an unknown shape)."""
    _relayed: frozenset[str] = PrivateAttr(default=frozenset())
    """The call's values (normalized like :attr:`echoes`) that a result of an untrusted tool showed before it
    (:meth:`Context.all_observations`): the assistant took them from text anyone may have written, so this result
    repeating them confirms nothing (:attr:`confirmed`), even when it holds them as a record's field (a validator or
    an enrichment lookup answers about any input)."""
    _real_echoes: frozenset[str] | None = PrivateAttr(default=None)
    """The echoes of the call's real arguments (:func:`_echo_texts`) when ``arguments`` is a record of them, every
    profile secret the marker (:func:`_with_call_arguments`): an echo is detected against what the call was made with,
    never against the record, where ``gift_card_8765432`` reads ``gift_card_‹secret›`` and the result's echo of it
    would match nothing. Held in memory only (no dump, document or run store keeps it); ``None`` on an observation read
    back without it, which vouches for nothing when its record hides an argument or a part of one (:meth:`_masked`)."""
    _unlinked: bool = PrivateAttr(default=False)
    """A ``role: tool`` message tied to no call the conversation holds (no ``tool_call_id``, or one no earlier call
    has): what the call was made with is unknown, so the result vouches for nothing (:attr:`vouches`)."""

    def _memoized(self, name: str, compute: Callable[[], Any]) -> Any:
        """``compute()`` once per result: callers read :attr:`vouches` once per leaf of a large result. The memo sits
        in ``__dict__`` beside the fields, as a ``cached_property`` would, so equality, dumps and documents ignore it.
        A copy starts a memo of its own (:meth:`__copy__`, :meth:`__deepcopy__`, so ``model_copy`` too). The fields
        are frozen but ``content`` and ``arguments`` may be mutable containers: they must not be changed in place
        once an observation exists (``Context.all_observations`` builds its observations afresh on every call)."""
        memo: dict[str, Any] = self.__dict__.setdefault(_MEMO, {})
        if name not in memo:
            memo[name] = compute()
        return memo[name]

    def __copy__(self) -> Self:
        copied = super().__copy__()
        copied.__dict__.pop(_MEMO, None)
        return copied

    def __deepcopy__(self, memo: dict[int, Any] | None = None) -> Self:
        copied = super().__deepcopy__(memo)
        copied.__dict__.pop(_MEMO, None)
        return copied

    @property
    def echoes(self) -> frozenset[str]:
        """The strings and numbers the call was made with, normalized like ``router._norm`` (:func:`_echo_texts`)."""
        found: frozenset[str] = self._memoized(
            "echoes", lambda: _Echoes(_echo_texts(self.arguments) | self._call_echoes | (self._real_echoes or set()))
        )
        return found

    def _masked(self) -> bool:
        """Whether the recorded ``arguments`` hide a value or a part of one (a string or key holding the marker:
        ``‹secret›``, ``gift_card_‹secret›``) and the real arguments' echoes are not held (:attr:`_real_echoes`): what
        the call was made with is then not known, so the result vouches for nothing and repeats whatever it holds
        (DECISIONS "§6.4 echoes are read from the real arguments", "§6.4 a read-back record hiding a whole value
        vouches for nothing")."""
        masked: bool = self._memoized("masked", lambda: self._real_echoes is None and _hides_a_value(self.arguments))
        return masked

    @property
    def vouches(self) -> bool:
        """Whether this result can vouch for values when its tool is trusted: an ``ok`` result that holds data,
        not one that reports a failure or found nothing (:func:`looks_failed`, given the call's arguments: a value
        only echoed back is no finding). A failed lookup vouches neither for its fields nor for the arguments the LLM
        wrote for it; its text stays ``tool_output``. A result tied to no call (``_unlinked``) vouches for nothing: what
        it would only repeat is unknown."""
        return bool(self._memoized("vouches", lambda: self.status == "ok" and not self._unlinked
                                   and not self._masked() and not _failed(self.content, self.echoes)))  # fmt: skip

    @property
    def confirmed(self) -> frozenset[str]:
        """The call's values (or word-bounded parts of them) that the result holds the way it holds data
        (:func:`_confirmed`): as a field of a record that holds data of its own, a record's key, or among other items
        of a list."""
        found: frozenset[str] = self._memoized(
            "confirmed", lambda: frozenset(_confirmed(self.content, self.echoes)) - self._relayed
        )
        return found

    @property
    def unconfirmed(self) -> frozenset[str]:
        """The values the call was made with (normalized like ``router._norm``) that its result does not confirm
        (:func:`unconfirmed_echoes`): the result names them only in prose, under a search or call envelope key
        (``query``, ``q``, ``params``, ``requestId``, …) or in a record holding nothing else of its own. The LLM wrote
        them, so where the result repeats them it vouches for nothing (``Router.check``; :meth:`repeats` also reads a
        part of one)."""
        found: frozenset[str] = self._memoized("unconfirmed", lambda: self.echoes - self.confirmed)
        return found

    def repeats(self, value: Any) -> bool:
        """Whether the result only repeats ``value`` from the call: its normalized text is one of the call's values,
        or a word-bounded part of one (``X`` in ``"order for X"``, ``"to:X"``), and the result does not confirm it
        (:attr:`confirmed`). The LLM chooses a lookup's arguments, and the shape of each, so such a value is its own
        and vouches for nothing (``Router.check``). A number counts as the same number in any form (``5000``,
        ``5000.0``, ``"5,000.00"``: :func:`_echo_keys`). Memoized per value."""
        if self._masked():
            return True
        keys = _echo_keys(value)
        memo: dict[tuple[str, ...], bool] = self._memoized("repeats", dict)
        if keys not in memo:
            confirmed, echoes = self.confirmed, self.echoes
            memo[keys] = any(key not in confirmed and _echoed(key, echoes) for key in keys)
        return memo[keys]

    def called_with(self, value: Any) -> bool:
        """Whether ``value`` is one the call was made with, or a word-bounded part of one, confirmed or not
        (:attr:`echoes`; also with every space and separator dropped, so ``CH9300762011623852957`` is the argument
        ``CH93 0076 2011 6238 5295 7``): the result did not show it first, the call held it before the result came
        (``Router.check``'s ``C6.check.relayed`` reads it)."""
        echoes = self.echoes
        if any(_echoed(key, echoes) for key in _echo_keys(value)):
            return True
        squeezed = _echo_norm(value).replace(" ", "")
        packed: frozenset[str] = self._memoized(
            "packed", lambda: frozenset(e.replace(" ", "") for e in echoes if not e.startswith(_NUMBER_ECHO))
        )
        return bool(squeezed) and squeezed in packed

    def only_echoes(self, value: Any, path: str = "") -> bool:
        """Whether a part of this result (``value``, found at ``path`` such as ``$.query`` or ``$.results[0].email``)
        only repeats the call it answers, so a trusted lookup does not vouch for it: it sits under a field that
        repeats the call (:func:`search_echo_key`), or some scalar of it is a value the call was made with that the
        result does not confirm (:meth:`repeats`). ``Router.check`` reads the same two rules; ``decide`` reads this
        wherever a trusted result's value would get the ``registry`` channel (DECISIONS "Echoed lookup arguments: two
        values of a record's own, base64, decide")."""
        if path and any(search_echo_key(name) for name in _PATH_FIELD.findall(path)):
            return True
        stack = [value]
        while stack:
            item = stack.pop()
            if isinstance(item, Mapping):
                stack.extend(item.values())
            elif isinstance(item, (list, tuple)):
                stack.extend(item)
            elif item is not None and not isinstance(item, bool) and self.repeats(item):
                return True
        return False

    def names_an_echo(self, text: str) -> bool:
        """Whether ``text`` (a phrase read in this result) holds, among other words, a value the call was made with or
        a word-bounded part of one that the result does not confirm: a run of up to :data:`_ECHO_SPAN_WORDS` of its
        whole words (split at white space only, so ``anna.keller@acme.com`` is one word and its ``anna`` no run of
        its own) that :meth:`repeats`, four characters or more or holding a digit or an ``@`` (so ``of`` or ``for``
        of ``"order for X"`` never counts), and no part of a value the result confirms ("record of Eve Example"
        names the echo ``eve example``)."""
        words = [w for w in (_echo_norm(raw) for raw in text[:_ECHO_TEXT_CHARS].split()) if w]
        if len(words) < 2 or not self.echoes:
            return False
        confirmed = _as_echoes(self.confirmed)
        for start in range(len(words)):
            for end in range(start + 1, min(len(words), start + _ECHO_SPAN_WORDS) + 1):
                span = " ".join(words[start:end])
                if ((len(span) >= 4 or any(c.isdigit() or c == "@" for c in span)) and self.repeats(span)
                        and not confirmed.part(span)):  # fmt: skip
                    return True
        return False

    def preview_text(self) -> str:
        """The preview shown to Jev."""
        if self.preview is not None:
            return self.preview
        text = self.content if isinstance(self.content, str) else canonical_str(jsonable(self.content))
        return text_preview(text, "", PREVIEW_CHARS)

    def to_state(self) -> dict[str, Any]:
        """The ``observations`` entry: ``{"step", "tool", "status", "preview"}``."""
        return {"step": self.step, "tool": self.tool, "status": self.status, "preview": self.preview_text()}

    def progress_line(self, redact: Callable[[str, Mapping[str, Any]], Mapping[str, Any]] | None = None) -> str:
        """``Step k: tool(arg="…") → status, summary`` (``redact(tool, arguments)``: the arguments shown)."""
        shown = redact(self.tool, self.arguments) if redact is not None else self.arguments
        args = ", ".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in shown.items())
        summary = self.summary
        if summary is None and isinstance(self.content, str):
            summary = f"{len(self.content.split()):,} words"
        tail = f", {summary}" if summary else ""
        return f"Step {self.step}: {self.tool}({args}) → {self.status}{tail}"


def zone_of(name: str) -> tzinfo:
    """A tzinfo for an IANA name or a ``UTC±HH:MM`` fixed offset (what :attr:`Context.timezone_name` gives for a
    ``now`` that carries only a UTC offset, e.g. an ISO timestamp ``…+02:00`` without ``tz``)."""
    match = re.fullmatch(r"UTC([+-])(\d{2}):(\d{2})", name)
    if match:
        sign = 1 if match.group(1) == "+" else -1
        return timezone(sign * timedelta(hours=int(match.group(2)), minutes=int(match.group(3))))
    return ZoneInfo(name)


@dataclass(frozen=True)
class Clock:
    """Source of ``now`` in an IANA time zone; ``fixed`` pins it (tests, replays)."""

    tz: str = "UTC"
    fixed: datetime | None = None

    def now(self) -> datetime:
        """The current time as an aware datetime in ``tz``."""
        zone = zone_of(self.tz)
        if self.fixed is None:
            return datetime.now(zone)
        fixed = self.fixed if self.fixed.tzinfo is not None else self.fixed.replace(tzinfo=zone)
        return fixed.astimezone(zone)


def _offset(dt: datetime) -> str:
    delta = dt.utcoffset() or timedelta(0)
    sign = "+" if delta >= timedelta(0) else "-"
    minutes = abs(int(delta.total_seconds())) // 60
    return f"UTC{sign}{minutes // 60:02d}:{minutes % 60:02d}"


def render_now(dt: datetime, tz: str | None = None) -> str:
    """``{Weekday} {YYYY-MM-DD} {HH:MM} {IANA tz} (UTC{±HH:MM})`` (spec §3.5.1).

    ``tz`` converts first (naive datetimes are taken to be in ``tz``); without it the datetime's own zone name is used.
    """
    if tz is not None:
        zone = zone_of(tz)
        dt = dt.replace(tzinfo=zone) if dt.tzinfo is None else dt.astimezone(zone)
    if dt.tzinfo is None:
        raise ValueError("render_now() needs an aware datetime or a tz")
    name = tz or _zone_name(dt.tzinfo, dt)
    return f"{WEEKDAYS[dt.weekday()]} {dt:%Y-%m-%d} {dt:%H:%M} {name} ({_offset(dt)})"


def _zone_name(zone: tzinfo, dt: datetime) -> str:
    key = getattr(zone, "key", None)
    if isinstance(key, str):
        return key
    if zone is timezone.utc:
        return "UTC"
    name = dt.tzname() or "UTC"
    try:
        zone_of(name)
    except (KeyError, ValueError):  # an abbreviation or a bare "+02:00" (pydantic's TzInfo): name the offset
        return _offset(dt)
    return name


class Context(BaseModel):
    """Everything the host knows about a decision (spec §3.1 ``Context``).

    - ``messages``: the conversation; a bare string is one user turn. ``role: tool`` messages become observations.
    - ``now``/``tz``/``clock``: the time reference. ``now`` wins over ``clock``; ``tz`` names the IANA zone.
    - ``user``: the user profile. ``shareable`` lists the fields that may be sent to Jev (``None`` = all but
      secrets: the planner never sends a field a ``secret`` slot reads or a field with a secret name).
      ``default_from: "user.*"`` may read every field, shareable or not.
    - ``sources``: registered candidate sources by name (``jevtools.sources.Source`` objects).
    - ``observations``: loop observations (§6.3), in step order.
    - ``entities``: the entity store (``jevtools.loop.EntityStore``) or ``None``.
    - ``include_system``: put system messages into ``state.system``.
    """

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    messages: list[Turn] = Field(default_factory=list)
    now: datetime | None = None
    tz: str | None = None
    locale: str = "en"
    user: dict[str, Any] = Field(default_factory=dict)
    shareable: tuple[str, ...] | None = None
    secret_fields: tuple[str, ...] = ()
    """Profile fields the host declares secret beside those a secret name or a ``secret`` slot marks: dotted paths
    at any depth (``ssn_last4``, ``office.door``). Their values are never sent to Jev, and every whole-token
    occurrence of one is the marker in every outward-bound text (DECISIONS "§3.5.1 / §14 secrets in every outward
    text"). A request override may add fields, never remove the host's."""
    sources: dict[str, Any] = Field(default_factory=dict)
    observations: list[Observation] = Field(default_factory=list)
    trusted_tools: tuple[str, ...] = ()
    """Tools whose results are the app's own data (its database, its lookups): values in their observations enter
    with the ``registry`` channel instead of ``tool_output``, so a write tool may use an order or item id a lookup
    returned. Tools that return outside content (mail, web pages, files others wrote) must stay off this list: the
    tool-output barrier is the injection defence (§3.4.2)."""
    entities: Any = None
    include_system: bool = False
    clock: Clock | None = None

    @field_validator("tz")
    @classmethod
    def _check_tz(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                zone_of(value)
            except (KeyError, ValueError):  # ZoneInfoNotFoundError is a KeyError; a malformed key a ValueError
                raise ValueError(f"tz {value!r} is not an IANA time zone or UTC±HH:MM") from None
        return value

    @field_validator("messages", mode="before")
    @classmethod
    def _parse_messages(cls, value: Any) -> list[Turn]:
        return parse_messages(value if value is not None else [])

    @field_validator("sources", mode="before")
    @classmethod
    def _index_sources(cls, value: Any) -> dict[str, Any]:
        if value is None:
            return {}
        if isinstance(value, Mapping):
            return dict(value)
        return {source.name: source for source in value}

    def with_messages(self, messages: str | Iterable[Message | Turn]) -> Context:
        """A copy with the conversation replaced."""
        return self.model_copy(update={"messages": parse_messages(messages)})

    # -- time ---------------------------------------------------------------------------------------------------

    @property
    def timezone_name(self) -> str:
        """The IANA zone: ``tz``, else the zone of ``now``, else the clock's, else ``UTC``."""
        if self.tz:
            return self.tz
        if self.now is not None and self.now.tzinfo is not None:
            return _zone_name(self.now.tzinfo, self.now)
        return self.clock.tz if self.clock is not None else "UTC"

    def current_time(self) -> datetime:
        """``now`` as an aware datetime in :attr:`timezone_name`."""
        zone_name = self.timezone_name
        if self.now is not None:
            return Clock(zone_name, self.now).now()
        clock = self.clock or Clock(zone_name)
        return clock.now().astimezone(zone_of(zone_name))

    # -- conversation split -------------------------------------------------------------------------------------

    @property
    def request_index(self) -> int | None:
        """Index of the latest user turn in :attr:`messages`."""
        for i in range(len(self.messages) - 1, -1, -1):
            if self.messages[i].role == "user":
                return i
        return None

    @property
    def replies_to_question(self) -> bool:
        """Whether the request answers a question: the assistant's last turn before it ends with ``?`` and the user
        spoke before that turn (so their task is stated earlier, and the request may only supply what was asked)."""
        index = self.request_index
        if index is None:
            return False
        before = [turn for turn in self.messages[:index] if turn.role in ("user", "assistant") and turn.text]
        if not before or before[-1].role != "assistant":
            return False
        return before[-1].text.rstrip().rstrip("\"'”’)").endswith("?") and any(t.role == "user" for t in before)

    @property
    def request(self) -> str:
        """Text of the latest user message (``""`` if there is none)."""
        index = self.request_index
        return self.messages[index].text if index is not None else ""

    @property
    def history(self) -> list[Turn]:
        """User and assistant turns with text, oldest first, excluding the current request (§3.5.1)."""
        index = self.request_index
        return [
            turn
            for i, turn in enumerate(self.messages)
            if i != index and turn.role in ("user", "assistant") and turn.text
        ]

    @property
    def user_turns(self) -> list[Turn]:
        """The user's own turns including the request (the ``user`` channel's text)."""
        return [turn for turn in self.messages if turn.role == "user"]

    @property
    def system(self) -> str | None:
        """System messages joined, if any."""
        texts = [turn.text for turn in self.messages if turn.role == "system" and turn.text]
        return "\n\n".join(texts) if texts else None

    def all_observations(self) -> list[Observation]:
        """Declared observations followed by observations parsed from ``role: tool`` messages (drop-in loops),
        whose previews are the chunks BM25 ranks highest against the request (§6.2, as for ingested results)."""
        observations = list(self.observations)
        calls: dict[str, tuple[str, dict[str, Any], frozenset[str]]] = {}
        step = max((o.step for o in observations), default=0)
        request = self.request
        for turn in self.messages:
            calls.update(_tool_calls_by_id([turn]))  # a result pairs with the nearest earlier call with its id
            if turn.role != "tool":
                continue
            step += 1
            linked = calls.get(turn.tool_call_id or "")
            name, arguments, unread = linked or (turn.name or "tool", {}, frozenset())
            content = turn.content if turn.content is not None else turn.text
            if not isinstance(content, str) and _nested_deeper(content, MAX_NESTING):
                content = TOO_DEEP  # no recursive walk reads it (jsonable, the leaves of a result)
            text = content if isinstance(content, str) else canonical_str(jsonable(content))
            content = _structured(content)  # a JSON result keeps its fields: trust is judged per field (trusted_leaf)
            # an error the message or an MCP result flags is an error observation, as the loop's own (mcp_is_error)
            flagged = turn.failed or (isinstance(content, Mapping) and _error_flag(content))
            observation = Observation(
                step=step,
                tool=turn.name or name,
                status="error" if flagged else "ok",
                content=content,
                preview=text_preview(text, request, PREVIEW_CHARS),
                arguments=arguments,
                call_id=turn.tool_call_id,
            )
            observation._call_echoes = unread
            observation._unlinked = linked is None  # what it answers is unknown: it vouches for nothing
            observations.append(observation)
        if self.trusted_tools:
            _mark_relayed(observations, frozenset(self.trusted_tools))
        return observations

    # -- user profile -------------------------------------------------------------------------------------------

    def user_state(self, exclude: Collection[str] = ()) -> dict[str, Any]:
        """The shareable profile fields, in profile order, without the ``exclude``d ones (secrets, shareable or not:
        §14 — secrets are never sent)."""
        return {k: v for k, v in self.user.items()
                if (self.shareable is None or k in self.shareable) and k not in exclude}  # fmt: skip

    def lookup(self, path: str) -> Any:
        """Resolve a context path such as ``user.home_city`` (roots: ``user``, ``locale``, ``tz``, ``now``).

        Raises ``KeyError`` if the path does not resolve.
        """
        root, _, rest = path.partition(".")
        value: Any
        if root == "user":
            value = self.user
        elif root == "locale":
            value = self.locale
        elif root == "tz":
            value = self.timezone_name
        elif root == "now":
            value = self.current_time()
        else:
            raise KeyError(path)
        for part in rest.split(".") if rest else ():
            if not isinstance(value, Mapping) or part not in value:
                raise KeyError(path)
            value = value[part]
        return value

    # -- documents ----------------------------------------------------------------------------------------------

    def source_hashes(self) -> dict[str, str | None]:
        """``{name: content hash}`` of the registered sources (a source may expose ``content_sha256()``)."""
        hashes: dict[str, str | None] = {}
        for name, source in self.sources.items():
            digest = getattr(source, "content_sha256", None)
            hashes[name] = digest() if callable(digest) else digest
        return hashes

    def to_doc(self) -> dict[str, Any]:
        """The Context document (spec §3.1); sources are referenced by name plus content hash."""
        entities = self.entities
        to_json = getattr(entities, "to_json", None)
        return {
            "messages": [turn.model_dump(mode="json") for turn in self.messages],
            "now": self.current_time().isoformat() if self.now is not None else None,
            "tz": self.timezone_name,
            "locale": self.locale,
            "user": jsonable(self.user),
            "shareable": list(self.shareable) if self.shareable is not None else None,
            "sources": self.source_hashes(),
            "observations": [jsonable(o) for o in self.observations],
            "entities": to_json() if callable(to_json) else None,
            "include_system": self.include_system,
            **({"trusted_tools": list(self.trusted_tools)} if self.trusted_tools else {}),
            **({"secret_fields": list(self.secret_fields)} if self.secret_fields else {}),
        }

    @property
    def sha256(self) -> str:
        """``context_sha256``: digest of :meth:`to_doc` with every secret-named profile field's value replaced by the
        marker (:meth:`digest`; records use ``kinds.base.context_sha256``, which also redacts the fields a secret slot
        of the catalog reads)."""
        return self.digest()

    def digest(
        self,
        secret_fields: Collection[str] = (),
        redact: Callable[[str, Mapping[str, Any]], Mapping[str, Any]] | None = None,
    ) -> str:
        """Digest of :meth:`redacted_doc`: a hash over a low-entropy secret (a PIN) would let anyone holding it try
        every value. Without a secret the digest is the plain document's."""
        return sha256_of(self.redacted_doc(secret_fields, redact))

    def redacted_doc(
        self,
        secret_fields: Collection[str] = (),
        redact: Callable[[str, Mapping[str, Any]], Mapping[str, Any]] | None = None,
        *,
        doc: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """:meth:`to_doc` with every secret replaced by :data:`~jevtools.redact.SECRET_MARKER`:

        - the value of every top-level profile field that is secret-named (``kinds.base.secret_named``) or in
          ``secret_fields``;
        - with ``redact(tool, arguments)`` (``jevtools.redact.Redactor.arguments``), the secrets in the arguments of
          the tool calls the history carries (an executed call's, as the host sends it back) and of the declared
          observations. Arguments that do not read as a JSON object (:func:`parse_arguments`) are left as they are.

        A document without a secret is the plain one, byte for byte. ``doc``: :meth:`to_doc` computed already (it
        is not changed)."""
        from jevtools.kinds.base import secret_named
        from jevtools.redact import SECRET_MARKER

        doc = dict(doc) if doc is not None else self.to_doc()
        user = doc.get("user")
        if isinstance(user, dict) and any(k in secret_fields or secret_named(k) for k in user):
            doc["user"] = {k: SECRET_MARKER if k in secret_fields or secret_named(k) else v for k, v in user.items()}
        if redact is not None:
            doc["messages"] = [redacted_turn(turn, redact) for turn in doc["messages"]]
            doc["observations"] = [_redacted_observation(o, redact) for o in doc["observations"]]
        return doc

    @property
    def requester_sha256(self) -> str:
        """Who a decision is for: the user profile, what of it is shareable, ``include_system`` and the names of the
        registered sources. The clock, the messages, time zone and source *contents* are left out, so a resume after
        a registry change (the TOCTOU case, §3.8.5) still belongs to the same requester."""
        return sha256_of({"user": jsonable(self.user), "include_system": self.include_system,
                          "shareable": list(self.shareable) if self.shareable is not None else None,
                          "sources": sorted(self.sources)})  # fmt: skip


def _get(obj: Any, key: str) -> Any:
    return obj.get(key) if isinstance(obj, Mapping) else getattr(obj, key, None)


_ARGUMENT_FIELDS = ("arguments", "args", "input")
"""Where a tool call carries its arguments: OpenAI's ``function.arguments``, a flat ``arguments``, LangChain's
``args``, an Anthropic-style ``input``."""


def call_arguments(call: Any) -> tuple[Any, Any]:
    """``(name, raw arguments)`` of a tool call in any shape a host sends (an OpenAI call, object or dict, a LangChain
    tool call, a ``{"name", "arguments"}`` mapping, ``input`` in place of ``arguments``): the first of
    :data:`_ARGUMENT_FIELDS` that is set, under ``function`` when the call has one. ``Guard`` reads a proposed call
    and ``Context.all_observations`` an earlier one the same way."""
    function = _get(call, "function")
    holder = function if function is not None else call
    raw = next((found for key in _ARGUMENT_FIELDS if (found := _get(holder, key)) is not None), None)
    return _get(holder, "name"), raw


Redact = Callable[[str, Mapping[str, Any]], Mapping[str, Any]]
"""``redact(tool, arguments)``: the arguments with the tool's secrets replaced by the marker."""


def redacted_turn(turn: Any, redact: Redact) -> Any:
    """A message document whose tool calls hold their arguments with the secrets redacted (unchanged otherwise):
    ``redact(tool, arguments)`` (:meth:`jevtools.redact.Redactor.arguments`) on each call whose arguments read as a
    JSON object, and the marker in place of arguments that do not (what the Escalator, the text LLM and the
    proxy's ``fallback_llm`` get)."""
    if not isinstance(turn, dict) or not turn.get("tool_calls"):
        return turn
    calls = [_redacted_call(call, redact) for call in turn["tool_calls"]]
    return turn if calls == turn["tool_calls"] else {**turn, "tool_calls": calls}


def canonical_turn(turn: Any) -> Any:
    """A message document whose tool calls hold JSON-text arguments that read as an object as canonical JSON text, as
    :func:`redacted_turn` writes them, with nothing hidden: the plain document ``kinds.base.context_digests`` compares
    the outward one with, so a call written in another form hides nothing (other arguments stay as they are)."""
    from jevtools.redact import SECRET_MARKER

    if not isinstance(turn, dict) or not turn.get("tool_calls"):
        return turn
    calls = []
    for call in turn["tool_calls"]:
        name, raw = call_arguments(call) if isinstance(call, Mapping) else (None, None)
        plain = isinstance(name, str) and isinstance(raw, str) and parse_arguments(raw)
        shown = _redacted_call(call, lambda _tool, arguments: arguments) if plain else call
        calls.append(call if call_arguments(shown)[1] == SECRET_MARKER else shown)  # NaN: no canonical form, kept
    return turn if calls == turn["tool_calls"] else {**turn, "tool_calls": calls}


def _redacted_call(call: Any, redact: Redact) -> Any:
    """A tool call (any shape :func:`call_arguments` reads) with the secrets of its arguments redacted: the field
    that holds them keeps its form (JSON text stays canonical JSON text)."""
    if not isinstance(call, Mapping):
        return call
    name, raw = call_arguments(call)
    parsed = parse_arguments(raw)
    shown: Any
    if parsed is None or (parsed and not isinstance(name, str)):
        # arguments that do not read as a JSON object (a duplicate key, double-encoded or trailing text, an array),
        # or a call without a name: no path can be found in them, so the whole field is the marker, whatever it holds
        from jevtools.redact import SECRET_MARKER

        shown = SECRET_MARKER
    elif not parsed:
        return call
    else:
        assert isinstance(name, str)
        shown = dict(redact(name, parsed))
        if not isinstance(raw, str):
            if shown == parsed:
                return call
        else:  # always canonical text, so the form never tells whether a secret was hidden (a restored marker)
            try:
                shown = _canonical_shown(parsed, shown)
            except ValueError:  # NaN or Infinity, which canonical JSON has no form for: as arguments that do not read
                from jevtools.redact import SECRET_MARKER

                shown = SECRET_MARKER
            if shown == raw:
                return call
    function = call.get("function")
    holder: Mapping[str, Any] = function if isinstance(function, Mapping) else call
    key = next(k for k in _ARGUMENT_FIELDS if holder.get(k) is not None)
    replaced = {**holder, key: shown}
    return {**call, "function": replaced} if holder is function else replaced


_BARE = "\x00\u2039bare\u203a\x00"
"""Where :func:`_canonical_shown` writes a marker that stands for a number before it unquotes it."""


def _canonical_shown(parsed: Any, shown: Any) -> str:
    """``shown`` (``parsed`` with secrets the marker) as canonical JSON text, a marker in place of a number written
    bare (``{"pin":‹secret›}``), as the number it hides stands: an LLM that copies it gets it back as a number
    (``Redactor.restore``), as it would a number that is no secret, so the JSON type never tells which one was."""

    def bare(real: Any, hidden: Any) -> Any:
        from jevtools.redact import SECRET_MARKER

        if isinstance(real, (int, float)) and not isinstance(real, bool) and hidden == SECRET_MARKER:
            return _BARE
        if isinstance(real, Mapping) and isinstance(hidden, Mapping):
            return {k: bare(real[k], h) if k in real else h for k, h in hidden.items()}
        if isinstance(real, list) and isinstance(hidden, list) and len(real) == len(hidden):
            return [bare(r, h) for r, h in zip(real, hidden, strict=True)]
        return hidden

    from jevtools.redact import SECRET_MARKER

    return canonical_str(bare(parsed, shown)).replace(canonical_str(_BARE), SECRET_MARKER)


def _redacted_observation(observation: Any, redact: Redact) -> Any:
    """A declared observation document whose ``arguments`` hold the marker in place of the tool's secrets."""
    if not isinstance(observation, dict) or observation.get("arguments") is None:
        return observation
    if not isinstance(observation["arguments"], Mapping):
        from jevtools.redact import SECRET_MARKER

        return {**observation, "arguments": SECRET_MARKER}  # no path can be found in it (as _redacted_call)
    tool, arguments = observation.get("tool"), observation["arguments"]
    if not isinstance(tool, str) or not arguments:
        return observation
    shown = dict(redact(tool, arguments))
    return observation if shown == arguments else {**observation, "arguments": shown}


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate key")  # a first-wins parser would read another value than Python's last-wins
    return dict(pairs)


def parse_arguments(raw: Any) -> dict[str, Any] | None:
    """A tool call's arguments as a JSON object, or ``None`` when they do not read as one: JSON that does not parse,
    an array or a scalar, an object with a duplicate key at any depth (hosts' parsers disagree on which value wins),
    or nesting deeper than :data:`MAX_NESTING`. ``None``, empty or blank text is an object without arguments."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw, object_pairs_hook=_unique_keys)
        except (ValueError, RecursionError):
            return None
    if not isinstance(raw, Mapping) or _nested_deeper(raw, MAX_NESTING):
        return None
    return dict(raw)


_CALL_FIELDS = frozenset({"id", "type", "name", "function", *_ARGUMENT_FIELDS})
"""The fields of a tool call that are no argument (or are read as its arguments, :func:`call_arguments`)."""


def _tool_calls_by_id(turns: Sequence[Turn]) -> dict[str, tuple[str, dict[str, Any], frozenset[str]]]:
    """``{id: (name, arguments, unread words)}`` of the tool calls in ``turns``, in any shape :func:`call_arguments`
    reads. Arguments that do not read as a JSON object (:func:`parse_arguments`: JSON that does not parse, ``"[1]"``,
    ``"null"``, a duplicate key, nesting deeper than :data:`MAX_NESTING`) are none, as an ``Observation``'s arguments
    are a dict that the recursive walks over a result read; their words (normalized like ``router._norm``) are kept
    apart, since a host may still have run the call with them (``Observation._call_echoes``), and so are the words of
    any other field the call carries."""
    calls: dict[str, tuple[str, dict[str, Any], frozenset[str]]] = {}
    for turn in turns:
        for call in turn.tool_calls:
            name, raw = call_arguments(call)
            parsed = parse_arguments(raw)
            function = call.get("function")
            rest = [{k: v for k, v in call.items() if k not in _CALL_FIELDS}]
            if isinstance(function, Mapping):
                rest.append({k: v for k, v in function.items() if k not in _CALL_FIELDS})
            unread: frozenset[str] = _echo_texts(rest)  # iterative: safe at any depth
            arguments: dict[str, Any] = {}
            if parsed is not None:
                arguments = parsed
            else:
                unread = _Echoes(unread | _echo_texts(raw))
            calls[str(call.get("id", ""))] = (str(name if name is not None else "tool"), arguments, unread)
    return calls


MAX_NESTING = 200
"""How deeply JSON text may nest to be read as JSON. Deeper text stays text: ``json.loads`` raises
``RecursionError`` past its own limit (about 1,000 levels on Python 3.11, 8,000 on 3.12), and the recursive walks
over a result (``jsonable``, the leaves of a result) fail past the interpreter's limit (1,000 frames), so one such
tool result would crash every later check of the conversation."""
TOO_DEEP = "Error: the tool result nests objects and arrays too deeply to be read."
"""What a tool message's content reads as when the host passed it already parsed and nested deeper than
:data:`MAX_NESTING` (JSON text that deep stays text): a failure, so it vouches for nothing."""


def _nested_deeper(value: Any, limit: int) -> bool:
    """Whether ``value`` nests objects and arrays (mappings, lists, tuples) more than ``limit`` levels deep
    (iterative)."""
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, Mapping):
            children: Iterable[Any] = item.values()
        elif isinstance(item, (list, tuple)):
            children = item
        else:
            continue
        if depth > limit:
            return True
        stack.extend((child, depth + 1) for child in children if isinstance(child, (Mapping, list, tuple)))
    return False


def _structured(content: Any) -> Any:
    """A tool result sent as JSON text, parsed into its object or array (other content unchanged; JSON that does
    not parse, or nests deeper than :data:`MAX_NESTING`, stays text)."""
    if isinstance(content, str) and content.lstrip()[:1] in ("{", "["):
        try:
            parsed = json.loads(content)
        except (ValueError, RecursionError):
            return content
        return content if _nested_deeper(parsed, MAX_NESTING) else parsed
    return content


_FAILED_PREFIX = re.compile(
    r"(?:err\b|error|errno|failed|failure|fail\b|exception|not found|no such|unknown|not executed|invalid|404\b|sorry|"
    r"unauthori[sz]ed|forbidden|access denied|permission denied|traceback|request failed|fatal\b|no results?\b|"
    r"no match(?:es|ing)?\b|no records?\b|nothing (?:was )?found|none found)"
)
"""Text that starts like an error or an empty answer ("Error: …", "ERR unknown order", "Not executed: …", "No
results."), after any quotes, brackets or bullets (``[ERROR] …``)."""
_HTTP_ERROR_TEXT = re.compile(
    r"(?:http(?:/[\d.]+)?\s+)?[45]\d\d\b[\s:\-]*(?:bad request|unauthori[sz]ed|forbidden|not found|method not allowed|"
    r"conflict|gone|unprocessable|too many requests|internal server error|bad gateway|service unavailable|"
    r"gateway time-?out|error)"
)
"""Text that starts with an HTTP error status and its reason (``500 Internal Server Error``, ``HTTP 403 Forbidden``)."""
_LOOKUP_NOUNS = (r"(?:order|record|user|customer|account|item|entry|entries|result|match|product|reservation|booking|"
                 r"payment|ticket|document|file|page|data|contact|profile|transaction|invoice|id|code|number|"
                 r"reference)")  # fmt: skip
_FAILED_TEXT = re.compile(
    r"\b(?:not found|no such|(?:does|do|did)(?: not|n['’]t) exist|(?:could|can)(?:not|n['’]t| not) (?:be )?"
    r"(?:find|found|locate|located|retrieve|retrieved|resolve|resolved)|unable to (?:find|locate|retrieve|resolve|"
    r"fetch|load|process|complete)|failed to|an? (?:unexpected |internal )?error (?:occurred|has occurred)|"
    rf"(?:internal|unexpected) (?:server )?error|no (?:matching )?{_LOOKUP_NOUNS}s? (?:(?:was|were) )?"
    rf"(?:found|match(?:es|ed)?|exists?|with|for|matching|by|under)\b|no results?\b|"
    rf"there (?:is|are|was|were) no (?:matching )?{_LOOKUP_NOUNS}s?\b|"
    rf"(?:is|are|was|were) (?:invalid|not valid|not (?:recogni[sz]ed|known))\b|unknown {_LOOKUP_NOUNS}\b|"
    rf"{_LOOKUP_NOUNS} (?:is )?unknown\b|status unknown\b|not (?:in|on) (?:our|the|your) (?:records?|system|"
    r"database|files?)\b|request failed|status code [45]\d\d\b|timed out|nicht gefunden|existiert nicht|introuvable|"
    r"n['’]existe pas|no encontrad[oa]|no existe|non trovat[oa]|non esiste|niet gevonden)"
)
"""Phrases that say a lookup failed or found nothing ("Order X could not be found.", "No order matches X.", "There
is no order with id X.", "Request failed with status code 404", "Bestellung X wurde nicht gefunden."). They count in
a text's first sentence and in every sentence that names a value the lookup was called with: a record's prose
elsewhere ("the first delivery failed to reach the customer") says nothing about the lookup."""
_SENTENCE = re.compile(r"(?<=[.!?;])\s+|\n+")
_FLAGGED_TEXT = re.compile(r"""['"]?is_?error['"]?\s*[:=]\s*['"]?(?:true|1)\b""")
"""A serialized error flag in text that is no JSON (a Python ``repr`` of an MCP result)."""
_LEAD = "\ufeff\u200b \t\r\n\"'`[]()<>*#!•·:-–—"
"""What a text's first word may sit behind (a byte order mark, quotes, ``[ERROR]``, a bullet)."""


def _key(name: Any) -> str:
    """A field name or a status word compared without case or separators (``errorMessage``, ``error_message``,
    ``NOT_FOUND``, ``not-found``)."""
    return re.sub(r"[\s_\-]+", "", str(name).lower())


_ERROR_KEYS = frozenset({"error", "errors", "err", "errormessage", "errormsg", "errortype", "errorcode",
                         "errordescription", "errordetail", "errordetails", "errorinfo", "errorname", "exception",
                         "fault", "faultstring", "faultcode"})  # fmt: skip
"""Fields whose value, when there is one, reports an error (AWS Lambda's ``errorMessage``/``errorType``, SOAP's
``faultstring``); ``null``, ``false``, ``0`` or empty is no error."""
_ERROR_FLAGS = frozenset({"iserror", "haserror", "failed", "isfailed", "isfailure"})
"""Flags that report an error when true (an MCP ``CallToolResult``'s ``isError``)."""
_OK_FLAGS = frozenset({"ok", "success", "succeeded", "successful", "issuccess", "found", "isfound", "exists",
                       "valid", "isvalid"})  # fmt: skip
"""Flags that report a failure or found nothing when false (``ok``, ``success``, ``found``, ``exists``)."""
_MATCH_FLAGS = frozenset({"matched", "ismatch", "hasmatch"})
"""Flags that, false, say a lookup matched nothing, or describe a record (an invoice not yet reconciled,
``matched: false``): :func:`_mapping_failed` reads them as a failure only beside less than :data:`_RECORD_FIELDS`
fields of the record's own (never in a list's any-item rule)."""
_RECORD_FIELDS = 3
"""The fewest filled fields of its own (not echoed, not a status, a message or an envelope) beside a "no match"
(:data:`_MATCH_FLAGS`, :data:`_NO_MATCH_STATUS`) that make a result a record found: ``{"invoice_id": X, "vendor": …,
"iban": …, "amount": …, "matched": false}`` is an invoice; ``{"payment_method_id": X, "matched": false, "region":
"EU", "currency": "EUR"}`` found nothing. A heuristic, like the rest of :func:`looks_failed`."""
_HTTP_STATUS_KEYS = frozenset({"status", "statuscode", "httpstatus", "httpstatuscode", "httpcode", "responsecode",
                               "responsestatus"})  # fmt: skip
"""Fields that hold an HTTP status: a 4xx/5xx there fails, as a number or as digits (a bare ``code`` only as a
number)."""
_STATUS_KEYS = _HTTP_STATUS_KEYS | {"state", "outcome"}
_FAILED_STATUS = frozenset({"error", "errored", "fail", "failed", "failure", "exception", "notfound", "invalid",
                            "denied", "forbidden", "unauthorized", "unauthorised"})  # fmt: skip
"""Status words (compared like keys: ``NOT_FOUND``, ``not-found``) that report a failure, unless the record's own
fields surround them: ``{"payment_id": "p1", "status": "failed"}`` is a failed payment that was found."""
_OK_STATUS = frozenset({"ok", "success", "succeeded", "successful", "found"})
_NOTHING_STATUS = frozenset({
    "notfound", "noresult", "noresults", "nonexistent", "doesnotexist", "notexist", "unknownid", "norecord",
    "norecords",
})  # fmt: skip
"""Status words that say the lookup found nothing, which no record has as its state (``{"id": X, "status":
"not_found", "region": …}``): under :data:`_NOTHING_STATUS_KEYS` they fail the result whatever stands beside them."""
_NO_MATCH_STATUS = frozenset({"nomatch", "nomatches", "nomatchfound"})
"""Status words that say a lookup matched nothing, or describe a record (a sanctions screening that came back clear,
``match: no_match``): under :data:`_NOTHING_STATUS_KEYS` a failure only as :data:`_MATCH_FLAGS` are."""
_NOTHING_STATUS_KEYS = frozenset({"status", "state", "outcome", "result", "match", "lookup", "lookupstatus",
                                  "matchstatus"})  # fmt: skip
_MESSAGE_KEYS = frozenset({"message", "msg", "detail", "code", "statusmessage", "statustext", "reason"}) | _ERROR_KEYS
"""Fields that explain how a call went (a message, a reason, an error code): a result of only these found
nothing."""
_MESSAGE_TEXT_KEYS = ("message", "msg", "detail", "statusmessage", "statustext", "reason", "description", "title")
"""Fields whose text is read like a text result when nothing but an envelope surrounds them (``{"success": true,
"message": "Order not found"}``) or beside a failure status (``{"status": "ERROR", "description": "unknown
order"}``)."""
_ENVELOPE_KEYS = frozenset({"ok", "success", "succeeded", "successful", "issuccess", "iserror", "haserror",
                            "jsonrpc", "meta", "requestid", "traceid", "correlationid", "timestamp", "took",
                            "elapsed", "apiversion", "tooluseid", "toolcallid", "callid", "annotations", "headers",
                            "multivalueheaders", "isbase64encoded"})  # fmt: skip
"""Keys around a payload that say how the call went, not what it found."""
_COUNTER_KEYS = frozenset({"count", "total", "totalcount", "totalresults", "totalhits", "numresults", "resultcount",
                           "page", "pages", "pagesize", "perpage", "limit", "offset", "next", "nextcursor", "cursor",
                           "nextpage", "nextpagetoken", "previous", "prev", "hasmore", "hasnext", "query", "q",
                           "params", "parameters", "filters", "sort"})  # fmt: skip
"""Keys of a search envelope (counts, paging, the query echoed back): a search whose results are empty found nothing,
and a count of 0 says so too."""
_WRAPPER_KEYS = frozenset({"result", "results", "output", "data", "body", "response", "payload", "value", "return",
                           "returnvalue", "answer"})  # fmt: skip
"""Keys that may wrap a payload sent as text (an API Gateway ``body`` of JSON text, ``{"result": "Error: …"}``)."""
_BLOCK_KEYS = frozenset({"type", "text", "json", "resource", "annotations", "meta", "mimetype", "uri", "data",
                         "document", "image", "name"})  # fmt: skip
"""Keys of a content block (MCP's typed blocks, Bedrock's ``{"text": …}`` / ``{"json": …}``)."""
_EMPTY: tuple[Any, ...] = (None, "", [], {})
_DATA = object()
"""A content block that carries data other than text or JSON (an image)."""
_DEPTH = 8
"""How many wrappers deep a result is looked through."""


def _flag_word(value: Any) -> str | None:
    return _key(value) if isinstance(value, str) else None


def _truthy(value: Any) -> bool:
    """``true``, ``1`` or their text (an error flag)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    return _flag_word(value) in ("true", "1", "yes")


def _falsy(value: Any) -> bool:
    """``false``, ``0`` or their text (a success flag that reports a failure)."""
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value == 0
    return _flag_word(value) in ("false", "0", "no")


def _http_error(value: Any, *, digits: bool = True) -> bool:
    """An HTTP error status, as a number or (with ``digits``) as digits (``404``, ``"500"``)."""
    if isinstance(value, bool):
        return False
    if digits and isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    return isinstance(value, int) and 400 <= value <= 599


def _carries_error(value: Any) -> bool:
    """Whether an error field carries an error: not ``null``, ``false``, ``0``, empty or ``"none"``."""
    if value is None or isinstance(value, bool):
        return value is True
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return _key(value) not in ("", "none", "null", "false", "0", "ok", "success")
    return value not in _EMPTY


def _error_flag(content: Mapping[str, Any]) -> bool:
    """``isError``/``is_error`` true (an MCP ``CallToolResult``, :func:`jevtools.loop.mcp_is_error`)."""
    return any(_truthy(v) for k, v in content.items() if _key(k) == "iserror")


def _flagged_failed(message: Message) -> bool:
    """Whether a ``tool`` message itself flags its result as an error: ``is_error``/``isError`` true or
    ``status: "error"`` (a LangChain ``ToolMessage``), or a dumped :class:`Turn`'s ``failed``."""
    return _error_flag(message) or _flag_word(message.get("status")) == "error" or message.get("failed") is True


def _echo_norm(value: Any) -> str:
    return re.sub(r"[^a-z0-9@]+", " ", str(value).lower()).strip()


_RELAYED_MIN = 4
"""The fewest letters and digits of a call's value :func:`_mark_relayed` traces to an earlier untrusted result."""


def _mark_relayed(observations: Sequence[Observation], trusted: frozenset[str]) -> None:
    """Set each trusted result's :attr:`Observation._relayed`: the strings its call was made with (four letters and
    digits or more) that a result of an untrusted tool before it shows, word-bounded or with every separator dropped
    (an IBAN spaced otherwise), read as ``Router.check`` reads a result for ``C6.check.relayed``
    (``jevtools.router._shown_forms``: HTML entities, compatibility forms, format characters, look-alike letters and
    address spellings undone), so the two never disagree on what a result showed. Before any memo of the result is
    read."""
    from jevtools.router import _LOOKALIKE_DIGITS, _shown_forms, _shown_text

    shown: list[tuple[str, str]] = []
    for observation in observations:
        if observation.tool not in trusted:
            shown.append(_shown_forms(_shown_text(observation.content)))
            continue
        if not shown:
            continue
        relayed = set()
        for echo in observation.echoes:
            if echo.startswith(_NUMBER_ECHO) or len(squeezed := echo.replace(" ", "")) < _RELAYED_MIN:
                continue
            squeezed = squeezed.translate(_LOOKALIKE_DIGITS)
            if any(f" {echo} " in words or ("@" not in squeezed and squeezed in packed) for words, packed in shown):
                relayed.add(echo)
        observation._relayed = frozenset(relayed)


_PLAIN_NUMBER = re.compile(r"-?(?:0|[1-9]\d*)(?:\.\d+)?")
"""A numeric string read as a number (``"50.00"``); a leading zero keeps it a code (a zip code, an id)."""
_MONEY_TEXT = re.compile(r"[$€£¥]?\s?(-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)")
"""A record's amount written as text (``"$348"``, ``"1,348.50"``)."""


def _number_key(leaf: Any) -> str | None:
    """Canonical decimal text of a number or a plain numeric string (``1000``, ``1000.0``, ``"1000.00"`` →
    ``"1000"``); ``None`` for anything else."""
    if isinstance(leaf, bool) or (isinstance(leaf, float) and not math.isfinite(leaf)):
        return None
    if isinstance(leaf, (int, float)) or (isinstance(leaf, str) and _PLAIN_NUMBER.fullmatch(leaf)):
        value = Decimal(str(leaf))
        with localcontext() as ctx:  # as ``extract.numbers.decimal_str``: no rounding, no exponent
            ctx.prec = max(ctx.prec, len(value.as_tuple().digits) + 2)
            return format(value.normalize(), "f")
    return None


def _text_number(leaf: Any) -> str | None:
    """:func:`_number_key` of a number, or of an amount a record writes as text (``"$1,348.50"`` → ``"1348.5"``)."""
    if isinstance(leaf, str) and len(leaf) <= 64 and (m := _MONEY_TEXT.fullmatch(leaf.strip())) is not None:
        return _number_key(m.group(1).replace(",", ""))
    return _number_key(leaf)


_NUMBER_ECHO = "#"
"""What marks a number's canonical text among the echoes (``#5000``): :func:`_echo_norm` never yields it, so a number
echo matches only a value of the same number (``5000.0``, ``"5,000.00"``), never a word of a text."""


def _echo_keys(value: Any) -> tuple[str, ...]:
    """How a value is compared with the call's echoes: its normalized text, and its canonical number (``#5000`` for
    ``5000``, ``5000.0``, ``"5,000.00"``, ``"$5,000"``) when it reads as one."""
    text = _echo_norm(value)
    number = _text_number(value) if isinstance(value, (int, float, str)) else None
    keys = (text,) if text else ()
    return (*keys, _NUMBER_ECHO + number) if number is not None else keys


_DECODE_ROUNDS = 3
"""How many layers of encoding an argument is read through (``%2540`` → ``%40`` → ``@``)."""


_BASE64 = re.compile(r"[A-Za-z0-9+/_-]{8,}={0,2}")
"""Text that may be base64 (standard or URL-safe, padded or not): at least eight characters, so an echoed id or a
word rarely reads as one, and :func:`_base64_text` keeps only a decoding that is text."""
_BASE64_CHARS = 65_536
"""The longest argument read as base64 (longer: an upload, not an id a host echoes back)."""


def _base64_text(text: str) -> str | None:
    """What ``text`` decodes to as base64 (standard or URL-safe alphabet, padding optional), when that is UTF-8 text
    of printable characters holding a letter or a digit; ``None`` otherwise (an id such as ``W6390527`` decodes to
    bytes that are no text)."""
    stripped = text.strip()
    if len(stripped) > _BASE64_CHARS or not _BASE64.fullmatch(stripped):
        return None
    body = stripped.rstrip("=")
    if len(body) % 4 == 1:
        return None
    padded = body + "=" * (-len(body) % 4)
    altchars = b"-_" if any(c in body for c in "-_") else None
    try:
        raw = base64.b64decode(padded, altchars=altchars, validate=True)
        decoded = raw.decode("utf-8")
    except ValueError:  # binascii.Error and UnicodeDecodeError both are
        return None
    if not any(c.isalnum() for c in decoded) or not all(c.isprintable() or c in "\t\r\n" for c in decoded):
        return None
    return decoded


def _decodings(text: str) -> set[str]:
    """``text`` and what a host may decode it to before it echoes it back: percent-decoded (also ``+`` as a space),
    HTML entities unescaped, Unicode compatibility forms folded (NFKC: fullwidth ``ｅｖｅ`` → ``eve``) and base64
    decoded when that gives text (:func:`_base64_text`), through up to :data:`_DECODE_ROUNDS` layers."""
    seen = {text}
    frontier = [text]
    for _ in range(_DECODE_ROUNDS):
        decoded = []
        for item in frontier:
            unpacked = _base64_text(item)
            variants = [unquote(item), unquote_plus(item), html.unescape(item), unicodedata.normalize("NFKC", item)]
            for variant in variants if unpacked is None else [*variants, unpacked]:
                if variant not in seen:
                    seen.add(variant)
                    decoded.append(variant)
        frontier = decoded
    return seen


class _WordIndex:
    """Where each word of some normalized texts stands, so that whether a text is a word-bounded part of one of them
    is a lookup, not a scan of every text (:func:`_echoed`)."""

    def __init__(self, texts: Iterable[str]) -> None:
        self.words: list[list[str]] = []
        self.at: dict[str, list[tuple[int, int]]] = {}
        for text in texts:
            words = text.split()
            self.words.append(words)
            for position, word in enumerate(words):
                self.at.setdefault(word, []).append((len(self.words) - 1, position))

    def holds(self, text: str) -> bool:
        """Whether ``text``'s words stand together in one indexed text that has more words."""
        words = text.split()
        if not words:
            return False
        rarest = min(range(len(words)), key=lambda i: len(self.at.get(words[i], ())))
        for index, position in self.at.get(words[rarest], ()):
            start = position - rarest
            found = self.words[index]
            if start >= 0 and len(found) > len(words) and found[start : start + len(words)] == words:
                return True
        return False


_DOMAIN_WORDS = 4
"""How many words after an ``@`` are read as a domain of an echoed address (``evil example`` of
``eve@evil example``)."""


class _Echoes(frozenset[str]):
    """The normalized values a call was made with (:func:`_echo_texts`), with an index of their words built once:
    a result is matched against them per leaf, and a scan of every echo per leaf grew with the square of the call."""

    @cached_property
    def _parts(self) -> _WordIndex:
        return _WordIndex(e for e in self if not e.startswith(_NUMBER_ECHO))

    @cached_property
    def _domains(self) -> frozenset[str]:
        found: set[str] = set()
        for echo in self:
            for tail in echo.split("@")[1:]:
                words = tail.split()[:_DOMAIN_WORDS]
                found.update(" ".join(words[:n]) for n in range(1, len(words) + 1))
        return frozenset(found)

    @cached_property
    def _memo(self) -> dict[str, bool]:
        return {}

    def part(self, text: str) -> bool:
        """Whether ``text`` is one of the echoes or a word-bounded part of one (memoized per text)."""
        if text in self:
            return True
        if text.startswith(_NUMBER_ECHO):
            return False
        memo = self._memo
        if text not in memo:
            memo[text] = self._parts.holds(text)
        return memo[text]

    def domain(self, text: str) -> bool:
        """Whether ``text`` is the domain of an echoed address (``evil example`` of ``eve@evil example``)."""
        return text in self._domains


def _with_call_arguments(observation: _O, arguments: Any) -> _O:
    """``observation`` (fresh, no memo read yet) with the echoes of the ``arguments`` its call was really made with
    held in memory (:attr:`Observation._real_echoes`) beside its recorded ``arguments``, which hide every secret."""
    observation._real_echoes = frozenset(_echo_texts(arguments))
    observation.__dict__.pop(_MEMO, None)
    return observation


def _hides_a_value(arguments: Any) -> bool:
    """Whether a string or key of ``arguments`` holds :data:`~jevtools.redact.SECRET_MARKER`, whole or beside other
    text (iterative): a record that hides a value, or a part of one, so what the call was made with is not known. A
    whole marker is no proof that the LLM did not write the value: it may be an LLM-written argument equal to a profile
    secret, or what it wrote into a catalog secret slot."""
    from jevtools.redact import SECRET_MARKER

    stack = [arguments]
    while stack:
        value = stack.pop()
        if isinstance(value, Mapping):
            stack.extend(value.values())
            stack.extend(k for k in value if isinstance(k, str))
        elif isinstance(value, (list, tuple)):
            stack.extend(value)
        elif isinstance(value, str) and SECRET_MARKER in value:
            return True
    return False


def _as_echoes(echoes: frozenset[str]) -> _Echoes:
    return echoes if isinstance(echoes, _Echoes) else _Echoes(echoes)


def _echo_texts(arguments: Any) -> _Echoes:
    """The strings and numbers a lookup was called with (normalized like ``router._norm``; iterative): each string
    also as a host may decode it (:func:`_decodings`) and, when it is JSON text, as the values it holds; each number
    also as its canonical number (:func:`_echo_keys`)."""
    found: set[str] = set()
    stack = [arguments]
    while stack:
        value = stack.pop()
        if isinstance(value, Mapping):
            stack.extend(value.values())
        elif isinstance(value, (list, tuple)):
            stack.extend(value)
        elif value is not None and not isinstance(value, bool):
            texts = _decodings(value) if isinstance(value, str) else {value}
            for text in texts:
                found.update(_echo_keys(text))
                if isinstance(text, str) and (parsed := _structured(text)) is not text:
                    stack.append(parsed)
    return _Echoes(found)


def _echoed(text: str, echoes: frozenset[str]) -> bool:
    """Whether a normalized text (or a canonical number, :func:`_echo_keys`) is one of the call's values
    (``echoes``) or a word-bounded part of one: the LLM shapes a lookup's arguments as it likes ("order for X",
    "to:X", "id=X"), and a result that repeats X repeats the call."""
    return bool(text) and _as_echoes(echoes).part(text)


def _echo_value(value: Any, echoes: frozenset[str]) -> bool:
    """Whether a value is one the call was made with, as text or as a number (:func:`_echo_keys`)."""
    return any(key in echoes for key in _echo_keys(value))


def _flags_failure(keys: Mapping[str, Any]) -> bool:
    """An explicit failure flag among normalized keys: an error field with a value, an error flag true, a success
    flag false, an HTTP error status (a bare ``code`` only as a number)."""
    for key, value in keys.items():
        if key in _ERROR_KEYS and _carries_error(value):
            return True
        if (key in _ERROR_FLAGS and _truthy(value)) or (key in _OK_FLAGS and _falsy(value)):
            return True
        if (key in _HTTP_STATUS_KEYS and _http_error(value)) or (key == "code" and _http_error(value, digits=False)):
            return True
    return False


def _blocks(content: Any) -> list[Any] | None:
    """The payloads of a list of content blocks (MCP's typed blocks, Bedrock's ``{"text": …}``/``{"json": …}``):
    each block's text, its JSON or its embedded resource's text; ``None`` when ``content`` is no such list."""
    if not isinstance(content, list) or not content:
        return None
    out: list[Any] = []
    for block in content:
        if not isinstance(block, Mapping) or not block:
            return None
        keys = {_key(k): v for k, v in block.items()}
        if not set(keys) <= _BLOCK_KEYS or not {"type", "text", "json", "resource"} & set(keys):
            return None
        resource = keys.get("resource")
        if "json" in keys:
            out.append(keys["json"])
        elif "text" in keys:
            out.append(str(keys["text"]))
        elif isinstance(resource, Mapping) and "text" in resource:
            out.append(str(resource["text"]))
        else:
            out.append(_DATA)  # an image or a blob: data, not a failure
    return out


def result_text(content: Any) -> str | None:
    """A tool result's text, when it is text: a string that is no JSON, or the text blocks of a content-block result
    (MCP, Bedrock) without ``structuredContent``. ``None`` for a structured result."""
    content = _structured(content)
    if isinstance(content, str):
        return content
    if isinstance(content, Mapping):
        keys = {_key(k): v for k, v in content.items()}
        if "structuredcontent" in keys:
            return None
        content = keys.get("content")
    blocks = _blocks(content)
    if blocks is None or not all(isinstance(b, str) and isinstance(_structured(b), str) for b in blocks):
        return None
    return "\n".join(blocks)


def _text_failed(text: str, echoes: frozenset[str], depth: int) -> bool:
    """A text result that reports a failure or found nothing (:data:`_FAILED_PREFIX`, :data:`_HTTP_ERROR_TEXT`,
    :data:`_FAILED_TEXT`); JSON text is judged by its fields."""
    candidate = text.strip().lstrip("\ufeff\u200b").strip()
    parsed = _structured(candidate)
    if parsed is not candidate:
        return _failed(parsed, echoes, depth + 1)
    if candidate[:1] == '"' and candidate[-1:] == '"' and len(candidate) > 1:
        try:
            inner = json.loads(candidate)  # JSON text quoted as a JSON string
        except (ValueError, RecursionError):
            inner = None
        if isinstance(inner, str) and inner != candidate:
            return _failed(inner, echoes, depth + 1)
    lowered = candidate.lower().strip(_LEAD)
    if lowered in ("", "null", "none", "nil", "undefined", "n/a"):
        return True
    if _FAILED_PREFIX.match(lowered) or _HTTP_ERROR_TEXT.match(lowered) or _FLAGGED_TEXT.search(lowered):
        return True
    for i, sentence in enumerate(s for s in _SENTENCE.split(lowered) if s.strip()):
        if not _FAILED_TEXT.search(sentence):
            continue
        said = f" {_echo_norm(sentence)} "
        if i == 0 or any(f" {echo} " in said for echo in echoes):
            return True
    return False


def _failed(content: Any, echoes: frozenset[str], depth: int = 0) -> bool:
    if depth > _DEPTH:
        return False
    content = _structured(content)
    if content is None:
        return True
    if isinstance(content, str):
        return _text_failed(content, echoes, depth)
    if isinstance(content, Mapping):
        return _mapping_failed(content, echoes, depth)
    if isinstance(content, Sequence) and not isinstance(content, (bytes, bytearray)):
        items = list(content)
        if not items:
            return True
        blocks = _blocks(items)
        if blocks is not None:  # content blocks: the text read as one, and a block that fails fails the result
            texts = [b for b in blocks if isinstance(b, str)]
            if texts and _text_failed("\n".join(texts), echoes, depth + 1):
                return True
            return any(_failed(b, echoes, depth + 1) for b in blocks)
        if any(isinstance(item, Mapping) and _flags_failure({_key(k): v for k, v in item.items()}) for item in items):
            return True  # an item of a batch reports an error: the batch vouches for nothing
        if (all(_scalar(item) for item in items)
                and any(isinstance(item, str) and _text_failed(item, echoes, depth + 1) for item in items)
                and not any(_own_value("", item, echoes, listed=True) for item in items)):  # fmt: skip
            return True  # failure text beside nothing but the echoes ([X, "no such contact"])
        return all(isinstance(item, (Mapping, str, list)) and _failed(item, echoes, depth + 1) for item in items)
    return False


def _messages_failed(keys: Mapping[str, Any], echoes: frozenset[str], depth: int) -> bool:
    """Whether a message field's text reads like a failure (:data:`_MESSAGE_TEXT_KEYS`)."""
    return any(isinstance(keys.get(k), str) and keys[k].strip() and _text_failed(keys[k], echoes, depth + 1)
               for k in _MESSAGE_TEXT_KEYS)  # fmt: skip


_MATCH_COUNTS = frozenset({"match", "matches", "matchcount", "matchescount", "nummatches", "totalmatches"})
"""Fields that, false or ``0``, say a lookup matched nothing as :data:`_MATCH_FLAGS` do (``match: false``,
``match_count: 0``)."""


def _no_match(keys: Mapping[str, Any], depth: int = 0) -> set[str]:
    """The keys of a mapping (keys compared like :func:`_key`) that say it matched nothing: a false
    :data:`_MATCH_FLAGS` or :data:`_MATCH_COUNTS` field, a :data:`_NO_MATCH_STATUS` word under a
    :data:`_NOTHING_STATUS_KEYS` key, or a mapping under one of those keys that says so
    (``result: {matched: false}``)."""
    return {k for k, v in keys.items() if (k in _MATCH_FLAGS | _MATCH_COUNTS and _falsy(v))
            or (k in _NOTHING_STATUS_KEYS and _flag_word(v) in _NO_MATCH_STATUS)
            or (k in _NOTHING_STATUS_KEYS and isinstance(v, Mapping) and depth < _ECHO_DEPTH
                and _no_match({_key(a): b for a, b in v.items()}, depth + 1))}  # fmt: skip


def _mapping_failed(content: Mapping[Any, Any], echoes: frozenset[str], depth: int) -> bool:
    if not content:
        return True
    keys: dict[str, Any] = {}
    for k, v in content.items():
        keys.setdefault(_key(k), v)
    if _flags_failure(keys):
        return True
    wrapped: set[str] = set()
    if _blocks(keys.get("content")) is not None:  # an MCP CallToolResult, a Bedrock toolResult: judged by its content
        structured = keys.get("structuredcontent")
        if (structured is not None and _failed(structured, echoes, depth + 1)) or _failed(keys["content"], echoes,
                                                                                            depth + 1):  # fmt: skip
            return True
        wrapped = {"content", "structuredcontent"}
    if "result" in keys and set(keys) <= {"jsonrpc", "id", "result"}:  # a JSON-RPC response (its error: above)
        return _failed(keys["result"], echoes, depth + 1)
    if any(_flag_word(keys.get(k)) in _NOTHING_STATUS for k in _NOTHING_STATUS_KEYS):
        return True  # "not found" is no record's state, whatever fields stand beside it
    no_match = _no_match(keys)
    failed_status = any(_flag_word(keys.get(k)) in _FAILED_STATUS for k in _STATUS_KEYS)
    found_status = any(_flag_word(keys.get(k)) in _OK_STATUS or (isinstance(keys.get(k), int) and not isinstance(
        keys.get(k), bool)) for k in _STATUS_KEYS)  # fmt: skip
    echoed = False
    payload: dict[str, Any] = {}
    for key, value in keys.items():
        if key in wrapped or key in _ENVELOPE_KEYS or key in _COUNTER_KEYS or key in _MESSAGE_KEYS:
            continue
        if key in _STATUS_KEYS and (failed_status or found_status) and not isinstance(value, (Mapping, list)):
            continue
        if not isinstance(value, (Mapping, list)) and value is not None and _echo_value(value, echoes):
            echoed = True  # the value the lookup was called with, echoed back: it says nothing was found
            continue
        payload[key] = value
    filled = {k: v for k, v in payload.items() if v not in _EMPTY}
    if no_match and len(set(filled) - no_match) < _RECORD_FIELDS:
        return True  # "no match" beside no record of its own
    if failed_status and (set(filled) <= {"data"} or _messages_failed(keys, echoes, depth)):
        return True  # a failure status with nothing but an envelope (JSend's data), or a message that says why
    if not filled:
        if payload or echoed:
            return True  # only empty values ({"order": null}, {"results": [], "total": 0}) or the query echoed back
        if wrapped:
            return False  # content blocks that read fine
        if _messages_failed(keys, echoes, depth):
            return True
        if any(_falsy(keys[k]) for k in ("count", "total", "totalcount", "totalresults", "numresults") if k in keys):
            return True
        return not any(k in _OK_FLAGS or k in _STATUS_KEYS or k in _COUNTER_KEYS for k in keys)  # only a message
    if len(filled) == 1:
        ((key, only),) = filled.items()
        if isinstance(only, (Mapping, list)) or (isinstance(only, str) and key in _WRAPPER_KEYS):
            return _failed(only, echoes, depth + 1)
    return False


def looks_failed(content: Any, arguments: Any = None) -> bool:
    """Whether a tool result reports a failure or found nothing (the message may still carry an ``ok`` status).
    ``arguments`` are the arguments of the call that produced it: a value echoed back is no finding, and failure
    prose counts in a sentence that names one.

    - nothing: ``None``, ``null``, empty text or containers, only message fields (``{"detail": "Not Found"}``), only
      empty values (``{"order": null}``, ``{"results": [], "total": 0}``, ``{"count": 0}``) or only the values the
      lookup was called with (``{"order_id": X, "order": null}``);
    - an error flag (field names compared without case or separators): ``isError``/``is_error``/``failed`` true; an
      ``error``, ``errors``, ``errorMessage``, ``errorType``, ``errorCode``, ``exception`` or ``fault`` value; ``ok``,
      ``success``, ``found``, ``exists`` or ``valid`` false (``false``, ``0`` or their text); an HTTP 4xx/5xx under
      ``status``/``statusCode``/``http_code`` (``code`` as a number);
    - a failure status word (``error``, ``failed``, ``NOT_FOUND``, ``not-found``, …) under ``status``, ``statusCode``,
      ``state`` or ``outcome``, with nothing else but an envelope, JSend's ``data``, the echoed arguments, or a
      message that reads like a failure;
    - text that starts like an error behind any quotes, brackets or bullets ("Error: …", "[ERROR] …", "ERR …", "Not
      executed: …", "No results.", "404 …", "500 Internal Server Error"), carries a serialized ``isError: true``, or
      says in its first sentence, or in a sentence naming an argument, that the lookup failed or found nothing
      ("Order X could not be found.", "There is no order with id X.").

    Envelopes are looked through: content blocks (MCP, Bedrock; one failing block fails the result, as does a failing
    ``structuredContent``), a JSON-RPC response's ``result``, a lone payload beside envelope keys
    (``{"result": {...}}``, ``{"success": true, "data": [...]}``, a ``body`` or ``result`` of text or JSON text),
    JSON text inside JSON text.
    A list fails when every item fails or when any item carries an error flag (a batch with a failed lookup). A
    ``status`` beside the record's own fields (a failed payment) is the record's state and says nothing about the
    lookup."""
    return _failed(content, _echo_texts(arguments) if arguments else frozenset())


_CALL_ECHO_KEYS = _ENVELOPE_KEYS | _COUNTER_KEYS | frozenset({"searchedfor", "searchterm", "searchterms",
                                                               "searchquery", "querystring", "term", "terms",
                                                               "keyword", "keywords", "input", "inputs", "request",
                                                               "args", "arguments", "criteria"})  # fmt: skip
"""Keys under which a result repeats the call it answers (the query, the parameters, the request) or says how it went:
a value there is the caller's, never a finding."""
_ECHO_DEPTH = 64
"""How deep a result is searched for records that confirm an argument (deeper: nothing confirmed)."""


def _scalar(value: Any) -> bool:
    return value is not None and not isinstance(value, (bool, Mapping, list, tuple)) and str(value).strip() != ""


_CALL_STATUS = _OK_STATUS | _FAILED_STATUS | frozenset({"missing", "unknown", "none", "null", "nil", "absent",
                                                       "nonexistent", "unavailable", "notavailable", "nomatch",
                                                       "noresults", "empty"})  # fmt: skip
"""Status words that say how a call went or that nothing is there: no state of a record."""
_PROSE_KEYS = frozenset({"note", "notes", "comment", "comments", "description", "review", "reviews", "text", "body",
                         "content", "summary", "instructions", "remark", "remarks", "memo", "details", "explanation",
                         "feedback", "info", "information", "warning", "warnings", "hint", "notice"})  # fmt: skip
"""Fields of prose (``extract.base.FREE_TEXT_FIELDS`` and a few a failure is reported under): no record data."""


_ECHO_WORDS = frozenset({"input", "inputs", "request", "requested", "searched", "queried", "query", "search",
                         "filter"})  # fmt: skip
"""First words of keys under which a result repeats the call (``input_order_id``, ``requestOrderId``,
``requested_at``, ``searched_order_id``, ``search_email``, ``query_text``, ``filter_email``); not
``requester``/``requestor``, which name a record's person, and not a key whose second word names results
(``search_results``: :data:`_RESULT_WORDS`)."""
_RESULT_WORDS = frozenset({"result", "results", "hit", "hits", "match", "matches", "response", "output", "data",
                           "items", "records", "rows", "found"})  # fmt: skip
_SEARCH_ECHO_KEYS = frozenset({"query", "q", "params", "parameters", "filters", "filter", "sort", "searchedfor",
                               "searchterm", "searchterms", "searchquery", "querystring", "term", "terms", "keyword",
                               "keywords", "input", "inputs", "request", "args", "arguments", "criteria",
                               "parsedquery", "search", "queryparams", "searchparams", "variables",
                               "where"})  # fmt: skip
"""Keys under which a result repeats the call it answers (the query, the parameters, the request): nothing under them
is a finding of the result, whatever it is, and ``Router.check`` grounds nothing on it."""
_TAG_KEYS = frozenset({"object", "type", "kind", "objecttype", "resourcetype"})
"""Keys of a type tag (Stripe's ``"object": "order"``): no data of a record's own."""
_COUNTER_SUFFIXES = ("count", "total", "hits", "matches")
_WRAPPER_SUFFIXES = ("result", "response", "output", "answer")
_FLAG_TEXT = frozenset({"true", "false", "yes", "no", "y", "n", "1", "0", "none", "null", "nil", "on", "off",
                        "enabled", "disabled"})  # fmt: skip
_SCORE_SUFFIXES = ("score", "rank", "ranking", "relevance", "confidence", "similarity", "distance", "probability")
"""Keys of how well a search matched (``score``, ``match_confidence``): the search computed them from the call."""
_MONTH_WORDS = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}(?:[t ]\d{2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?)?\s*(?:z|[+-]\d{2}:?\d{2}|[a-z]{2,5})?"
    rf"|(?:[a-z]{{3,9}},?\s+)?\d{{1,2}}[\s-]+{_MONTH_WORDS}[\s-]+\d{{2,4}}(?:\s+\d{{1,2}}:\d{{2}}(?::\d{{2}})?)?"
    r"(?:\s*(?:z|[+-]\d{2}:?\d{2}|[a-z]{2,5}))?"
    rf"|(?:[a-z]{{3,9}},?\s+)?{_MONTH_WORDS}\s+\d{{1,2}},?\s+\d{{4}}(?:\s+\d{{1,2}}:\d{{2}}(?::\d{{2}})?)?"
    r"(?:\s*(?:z|[+-]\d{2}:?\d{2}|[a-z]{2,5}))?"
)
"""A date or a timestamp: ISO (``2026-12-04``, ``2026-12-04T10:00:00Z``, ``2026-12-04 10:00:00 UTC``) or as RFC
2822/1123 writes it (``Thu, 04 Dec 2026 10:00:00 GMT``, ``Dec 4, 2026``): when a call was made or checked, as often
as when a record was."""
_EPOCHS = ((946_684_800, 4_102_444_800), (946_684_800_000, 4_102_444_800_000))
"""Seconds and milliseconds since 1970 between 2000 and 2100: a number there is read as a timestamp."""
_NEGATED = re.compile(
    r"(?:not|non|no|un)(?:registered|found|known|available|valid|verified|subscribed|active|enrolled|existent|"
    r"existing|exists?|present|recogni[sz]ed|listed|matched|assigned|confirmed|deliverable|reachable|resolved)"
)
"""Words (compared like keys: ``not_registered``, ``NotFound``) that say a record is not there: never data of its
own."""


def _timestamp(value: Any) -> bool:
    """Whether a value reads as a date or a timestamp (:data:`_TIMESTAMP`, epoch seconds or milliseconds)."""
    if isinstance(value, str):
        if _TIMESTAMP.fullmatch(value.strip().lower()):
            return True
        number = _number_key(value.strip())
    else:
        number = _number_key(value)
    if number is None or not number.lstrip("-").isdigit():
        return False
    return any(low <= int(number) < high for low, high in _EPOCHS)


def _call_echo_key(name: Any) -> bool:
    """Whether a field holds the call it answers or says how it went (:data:`_CALL_ECHO_KEYS`,
    :func:`search_echo_key`)."""
    return _key(name) in _CALL_ECHO_KEYS or search_echo_key(name)


def _echo_prefixed(name: Any) -> bool:
    """A field name whose first word is one of :data:`_ECHO_WORDS` (``request_order_id``, ``inputOrderId``,
    ``looked_up_id``); a name of one word when it starts with a past tense (``requestedat``, ``searchedid``). A name
    run together from several words (``requestorderid``) is not read: ``requests`` or ``requestor`` may be data."""
    words = re.findall(r"[a-z0-9]+", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(name)).lower())
    if len(words) > 1:
        return (words[0] in _ECHO_WORDS and words[1] not in _RESULT_WORDS) or words[:2] == ["looked", "up"]
    return bool(words) and words[0].startswith(("requested", "searched", "queried", "lookedup"))


def search_echo_key(name: Any) -> bool:
    """Whether a result's field (any case or separators) repeats the call it answers: ``query``, ``q``, ``params``,
    ``searched_for``, ``terms``, ``request``, ``input_order_id``, … Nothing under it grounds a value."""
    return _key(name) in _SEARCH_ECHO_KEYS or _echo_prefixed(name)


def _own_value(name: Any, value: Any, echoes: frozenset[str], *, listed: bool = False) -> bool:
    """Whether a record's field (or, ``listed``, an item of a list) is a value of the record's own (:func:`_own_data`).
    A list item has no field name, so a status word there (``"unknown"``, ``"missing"``) is none either."""
    key = _key(name)
    if _call_echo_key(name) or key in _MESSAGE_KEYS or key in _PROSE_KEYS or not _scalar(value):
        return False
    if key in _OK_FLAGS or key in _ERROR_FLAGS or key in _TAG_KEYS:  # how the call went ("found": "nope")
        return False
    word = _flag_word(value)
    if (key in _STATUS_KEYS or key.endswith(("status", "state"))) and (
        word in _CALL_STATUS or not isinstance(value, str)
    ):
        return False
    if listed and word in _CALL_STATUS:
        return False
    if key.endswith(_COUNTER_SUFFIXES) or key.endswith(_SCORE_SUFFIXES):
        return False
    if not _numeric_data(value, echoes):
        return False
    if isinstance(value, str) and (
        key in _WRAPPER_KEYS
        or key.endswith(_WRAPPER_SUFFIXES)
        or word in _FLAG_TEXT
        or (word is not None and _NEGATED.fullmatch(word))
        or _text_failed(value, echoes, _DEPTH)
    ):
        return False
    text = _echo_norm(value)
    return not any(_echoed(k, echoes) for k in _echo_keys(value)) and not _as_echoes(echoes).domain(text)


def _numeric_data(value: Any, echoes: frozenset[str]) -> bool:
    """Whether a value is no number 0 and no date or timestamp (:func:`_timestamp`)."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0:
        return False
    return not _timestamp(value)


def _own_data(record: Mapping[Any, Any], echoes: frozenset[str]) -> bool:
    """Whether a record holds a value of its own beside the values the call was made with: a scalar that is no echo
    (nor part of one, nor the domain of an echoed address) and that sits under no envelope, search,
    message, prose or type-tag key, is no call status (``ok``, ``error``, ``404``; also under ``order_status`` or
    ``lookup_state``), no word saying the record is not there (``not_registered``), no counter (``lookup_count``),
    search score (``score``, ``relevance``) or number 0, no flag as text (``"true"``, ``"off"``), no date or
    timestamp (ISO, RFC 2822, epoch seconds or milliseconds), no text under a wrapper key (``result``,
    ``lookup_result``) and no text that reads like a failure (``{"order_id": X, "info": "does not exist"}`` holds
    nothing of its own). It takes :data:`OWN_VALUES` such values, told apart by their normalized text: the echoed id
    beside one stray field that reads as data (``{"order_id": X, "region": "EU"}``) is no record (DECISIONS "Echoed
    lookup arguments: two values of a record's own, base64, decide")."""
    own = {_echo_norm(value) for name, value in record.items() if _own_value(name, value, echoes)}
    return len(own) >= OWN_VALUES


OWN_VALUES = 2
"""How many values of its own (:func:`_own_value`, distinct) a record or a list must hold beside an echo of the call
for the echo to count as confirmed (:func:`_confirmed`)."""


def _confirmed(content: Any, echoes: frozenset[str], depth: int = 0) -> set[str]:
    """The echoes (normalized values the call was made with, or word-bounded parts of them: :func:`_echoed`) that a
    result holds as a record's field, beside data of the record's own (:func:`_own_data`), as a key of a record (a
    profile keyed by ids) or as an item of a list that holds other values too (:data:`OWN_VALUES` of them, as a
    record). Prose never confirms, nor does anything under a call-echo key (:func:`_call_echo_key`)."""
    if depth > _ECHO_DEPTH:
        return set()
    content = _structured(content)
    found: set[str] = set()
    blocks = _blocks(content)
    if blocks is not None:  # content blocks: a text block is prose, a JSON block is judged by its fields
        for part in blocks:
            found |= _confirmed(part, echoes, depth + 1) if part is not _DATA else set()
        return found
    if isinstance(content, Mapping):
        # a record that says it matched nothing (a stray timestamp beside it) confirms none of the values it was
        # asked about; its own fields still count as data
        own = _own_data(content, echoes) and not _no_match({_key(k): v for k, v in content.items()})
        for k, v in content.items():
            key = _key(k)
            if _call_echo_key(k):
                continue
            if isinstance(v, (Mapping, list)):
                found |= _confirmed(v, echoes, depth + 1)
                inner = v if isinstance(v, Mapping) else {}
                if _echoed(name := _echo_norm(k), echoes) and _own_data(inner, echoes):
                    found.add(name)  # a record keyed by the id (a profile's payment methods)
            elif isinstance(v, str) and _structured(v) is not v:
                found |= _confirmed(v, echoes, depth + 1)  # JSON text in a field (an API Gateway body)
            elif own and key not in _MESSAGE_KEYS and key not in _PROSE_KEYS and key not in _OK_FLAGS and _scalar(v):
                found |= {name for name in _echo_keys(v) if _echoed(name, echoes)}
    elif isinstance(content, (list, tuple)):
        # other items count only as data of the list's own: no echo, status word, failure, flag, 0 or timestamp
        mine = {_echo_norm(item) for item in content if _own_value("", item, echoes, listed=True)}
        others = len(mine) >= OWN_VALUES
        for item in content:
            if isinstance(item, (Mapping, list, tuple)) or (isinstance(item, str) and _structured(item) is not item):
                found |= _confirmed(item, echoes, depth + 1)
            elif others and _scalar(item):
                found |= {name for name in _echo_keys(item) if _echoed(name, echoes)}
    return found


def unconfirmed_echoes(content: Any, arguments: Any) -> frozenset[str]:
    """The values a call was made with (normalized like ``router._norm``) that its result does not confirm. A lookup's
    arguments are the caller's (an LLM's) own choice, and a result that repeats one confirms it only by holding it the
    way it holds data: as a field of a record that holds data of its own (``{"order_id": X, "status": "delivered"}``),
    as the key of a record, or among other items of a list. Not confirmed: a value a text result names (a text has no
    fields, and failure prose varies without end: "We have no record of X."), one under a search or call envelope key
    (``{"query": X, "results": [...]}``, ``q``, ``searched_for``, ``params``, …) and one in a record that holds nothing
    else of its own (``{"order_id": X, "info": "does not exist"}``)."""
    echoes = _echo_texts(arguments) if arguments else frozenset()
    if not echoes:
        return frozenset()
    return echoes - _confirmed(content, echoes)


def is_loop(ctx: Context, mode: str = "turn") -> bool:
    """Loop sections are present in loop mode and whenever the context carries observations."""
    return mode == "loop" or bool(ctx.all_observations())


def build_state(
    ctx: Context,
    mode: str = "turn",
    *,
    secret_fields: Collection[str] = (),
    redact: Callable[[str, Mapping[str, Any]], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """The data-only Jev state in normative key order (spec §3.5.1).

    ``request``, ``history`` (always present), ``now``, ``user`` (omitted when empty; never the ``secret_fields``),
    ``system`` (only with ``include_system``), then ``progress`` and ``observations`` in loop mode. Widen/fill/resume
    rounds of a loop step see the same state because loop sections follow the observations, not the mode alone.
    ``redact(tool, arguments)``: the arguments a ``progress`` line shows (``jevtools.redact.Redactor.arguments``: an
    executed call's secrets, which the host's history may carry, never reach Jev).
    """
    state: dict[str, Any] = {
        "request": ctx.request,
        "history": [turn.to_state() for turn in ctx.history],
        "now": render_now(ctx.current_time(), ctx.timezone_name),
    }
    user = ctx.user_state(exclude=secret_fields)
    if user:
        state["user"] = jsonable(user)
    if ctx.include_system and ctx.system:
        state["system"] = ctx.system
    if is_loop(ctx, mode):
        observations = ctx.all_observations()
        state["progress"] = [o.progress_line(redact) for o in observations]
        state["observations"] = [o.to_state() for o in observations]
    return state


__all__ = [
    "HOST_FIELDS",
    "OVERRIDE_FIELDS",
    "SETTING_FIELDS",
    "Clock",
    "Context",
    "Message",
    "Mode",
    "Observation",
    "Role",
    "Turn",
    "build_state",
    "canonical_turn",
    "is_loop",
    "parse_messages",
    "redacted_turn",
    "render_now",
]
