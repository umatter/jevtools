"""The host context of a decision and the Jev ``state`` built from it (spec §3.5.1, §6).

``Context`` bundles the conversation (``messages``), the clock, the user profile, registered sources, loop
observations and the entity store. :func:`build_state` renders the *data-only* state that every question of a round
refers to, in the normative key order ``request, history, now, user, system, progress, observations``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from typing import TYPE_CHECKING, Any, Literal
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

SETTING_FIELDS: tuple[str, ...] = ("now", "tz", "locale", "user", "shareable", "include_system")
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
    """A tool call whose arguments were handed over parsed and nest deeper than :data:`MAX_NESTING`, with its
    arguments as the words they hold (``Observation._call_echoes`` reads them); any other call unchanged."""
    function = call.get("function") if isinstance(call, Mapping) else None
    if not isinstance(function, Mapping):
        return call
    arguments = function.get("arguments")
    if arguments is None or isinstance(arguments, str) or not _nested_deeper(arguments, MAX_NESTING):
        return call
    return {**call, "function": {**function, "arguments": " ".join(sorted(_echo_texts(arguments)))}}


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


_MEMO = "_jevtools_memo"
"""Where an :class:`Observation` keeps what it computed from its content (``vouches``, ``unconfirmed``)."""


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
    host may still have run the call with them, so its result repeating them confirms nothing either."""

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
        found: frozenset[str] = self._memoized("echoes", lambda: _echo_texts(self.arguments) | self._call_echoes)
        return found

    @property
    def vouches(self) -> bool:
        """Whether this result can vouch for values when its tool is trusted: an ``ok`` result that holds data,
        not one that reports a failure or found nothing (:func:`looks_failed`, given the call's arguments: a value
        only echoed back is no finding). A failed lookup vouches neither for its fields nor for the arguments the LLM
        wrote for it; its text stays ``tool_output``."""
        return bool(self._memoized("vouches", lambda: self.status == "ok" and not _failed(self.content, self.echoes)))

    @property
    def confirmed(self) -> frozenset[str]:
        """The call's values (or word-bounded parts of them) that the result holds the way it holds data
        (:func:`_confirmed`): as a field of a record that holds data of its own, a record's key, or among other items
        of a list."""
        found: frozenset[str] = self._memoized("confirmed", lambda: frozenset(_confirmed(self.content, self.echoes)))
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
        and vouches for nothing (``Router.check``)."""
        text = _echo_norm(value)
        return bool(text) and text not in self.confirmed and _echoed(text, self.echoes)

    def preview_text(self) -> str:
        """The preview shown to Jev."""
        if self.preview is not None:
            return self.preview
        text = self.content if isinstance(self.content, str) else canonical_str(jsonable(self.content))
        return text_preview(text, "", PREVIEW_CHARS)

    def to_state(self) -> dict[str, Any]:
        """The ``observations`` entry: ``{"step", "tool", "status", "preview"}``."""
        return {"step": self.step, "tool": self.tool, "status": self.status, "preview": self.preview_text()}

    def progress_line(self) -> str:
        """``Step k: tool(arg="…") → status, summary``."""
        args = ", ".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in self.arguments.items())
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
            name, arguments, unread = calls.get(turn.tool_call_id or "", (turn.name or "tool", {}, frozenset()))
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
            observations.append(observation)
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
        }

    @property
    def sha256(self) -> str:
        """``context_sha256``: digest of :meth:`to_doc`."""
        return sha256_of(self.to_doc())

    @property
    def requester_sha256(self) -> str:
        """Who a decision is for: the user profile, what of it is shareable, ``include_system`` and the names of the
        registered sources. The clock, the messages, time zone and source *contents* are left out, so a resume after
        a registry change (the TOCTOU case, §3.8.5) still belongs to the same requester."""
        return sha256_of({"user": jsonable(self.user), "include_system": self.include_system,
                          "shareable": list(self.shareable) if self.shareable is not None else None,
                          "sources": sorted(self.sources)})  # fmt: skip


def _tool_calls_by_id(turns: Sequence[Turn]) -> dict[str, tuple[str, dict[str, Any], frozenset[str]]]:
    """``{id: (name, arguments, unread words)}`` of the tool calls in ``turns``. Arguments that do not read as a JSON
    object (JSON that does not parse, ``"[1]"``, ``"null"``, nesting deeper than :data:`MAX_NESTING`) are none, as
    an ``Observation``'s arguments are a dict that the recursive walks over a result read; their words (normalized
    like ``router._norm``) are kept apart, since a host may still have run the call with them
    (``Observation._call_echoes``)."""
    calls: dict[str, tuple[str, dict[str, Any], frozenset[str]]] = {}
    for turn in turns:
        for call in turn.tool_calls:
            function = call.get("function") or {}
            raw = function.get("arguments") or "{}"
            try:
                parsed = json.loads(raw) if isinstance(raw, str) else raw
            except (ValueError, RecursionError):
                parsed = None
            arguments: dict[str, Any] = {}
            unread: frozenset[str] = frozenset()
            if isinstance(parsed, Mapping) and not _nested_deeper(parsed, MAX_NESTING):
                arguments = dict(parsed)
            elif isinstance(raw, str):
                unread = frozenset({_echo_norm(raw)} - {""})
            else:
                unread = _echo_texts(parsed)  # iterative: safe at any depth
            calls[str(call.get("id", ""))] = (str(function.get("name", "tool")), arguments, unread)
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
    """Whether ``value`` nests objects and arrays more than ``limit`` levels deep (iterative)."""
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, Mapping):
            children: Iterable[Any] = item.values()
        elif isinstance(item, list):
            children = item
        else:
            continue
        if depth > limit:
            return True
        stack.extend((child, depth + 1) for child in children if isinstance(child, (Mapping, list)))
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


def _echo_texts(arguments: Any) -> frozenset[str]:
    """The strings and numbers a lookup was called with (normalized like ``router._norm``; iterative)."""
    found: set[str] = set()
    stack = [arguments]
    while stack:
        value = stack.pop()
        if isinstance(value, Mapping):
            stack.extend(value.values())
        elif isinstance(value, (list, tuple)):
            stack.extend(value)
        elif value is not None and not isinstance(value, bool) and (text := _echo_norm(value)):
            found.add(text)
    return frozenset(found)


def _echoed(text: str, echoes: frozenset[str]) -> bool:
    """Whether a normalized text is one of the call's values (``echoes``) or a word-bounded part of one: the LLM
    shapes a lookup's arguments as it likes ("order for X", "to:X", "id=X"), and a result that repeats X repeats the
    call."""
    if not text:
        return False
    if text in echoes:
        return True
    padded = f" {text} "
    return any(padded in f" {echo} " for echo in echoes if len(echo) > len(text))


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
        said = f" {_echo_norm(sentence)} "
        if (i == 0 or any(f" {echo} " in said for echo in echoes)) and _FAILED_TEXT.search(sentence):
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
        return all(isinstance(item, (Mapping, str, list)) and _failed(item, echoes, depth + 1) for item in items)
    return False


def _messages_failed(keys: Mapping[str, Any], echoes: frozenset[str], depth: int) -> bool:
    """Whether a message field's text reads like a failure (:data:`_MESSAGE_TEXT_KEYS`)."""
    return any(isinstance(keys.get(k), str) and keys[k].strip() and _text_failed(keys[k], echoes, depth + 1)
               for k in _MESSAGE_TEXT_KEYS)  # fmt: skip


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
        if not isinstance(value, (Mapping, list)) and value is not None and _echo_norm(value) in echoes:
            echoed = True  # the value the lookup was called with, echoed back: it says nothing was found
            continue
        payload[key] = value
    filled = {k: v for k, v in payload.items() if v not in _EMPTY}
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


_ECHO_WORDS = frozenset({"input", "inputs", "request", "requested", "searched", "queried"})
"""First words of keys under which a result repeats the call (``input_order_id``, ``requestOrderId``,
``requested_at``, ``searched_order_id``); not ``requester``/``requestor``, which name a record's person."""
_SEARCH_ECHO_KEYS = frozenset({"query", "q", "params", "parameters", "filters", "sort", "searchedfor", "searchterm",
                               "searchterms", "searchquery", "querystring", "term", "terms", "keyword", "keywords",
                               "input", "inputs", "request", "args", "arguments", "criteria",
                               "parsedquery"})  # fmt: skip
"""Keys under which a result repeats the call it answers (the query, the parameters, the request): nothing under them
is a finding of the result, whatever it is, and ``Router.check`` grounds nothing on it."""
_TAG_KEYS = frozenset({"object", "type", "kind", "objecttype", "resourcetype"})
"""Keys of a type tag (Stripe's ``"object": "order"``): no data of a record's own."""
_COUNTER_SUFFIXES = ("count", "total", "hits", "matches")
_WRAPPER_SUFFIXES = ("result", "response", "output", "answer")
_FLAG_TEXT = frozenset({"true", "false", "yes", "no", "y", "n", "1", "0", "none", "null", "nil"})
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}(?:[t ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?(?:z|[+-]\d{2}:?\d{2})?")
"""A date or a timestamp (``2026-12-04``, ``2026-12-04T10:00:00Z``): when a call was made or checked, as often as
when a record was."""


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
        return words[0] in _ECHO_WORDS or words[:2] == ["looked", "up"]
    return bool(words) and words[0].startswith(("requested", "searched", "queried", "lookedup"))


def search_echo_key(name: Any) -> bool:
    """Whether a result's field (any case or separators) repeats the call it answers: ``query``, ``q``, ``params``,
    ``searched_for``, ``terms``, ``request``, ``input_order_id``, … Nothing under it grounds a value."""
    return _key(name) in _SEARCH_ECHO_KEYS or _echo_prefixed(name)


def _own_data(record: Mapping[Any, Any], echoes: frozenset[str]) -> bool:
    """Whether a record holds a value of its own beside the values the call was made with: a scalar that is no echo
    (nor part of one) and that sits under no envelope, search, message, prose or type-tag key, is no call status
    (``ok``, ``error``, ``404``; also under ``order_status`` or ``lookup_state``), no counter (``lookup_count``) or
    number 0, no flag as text (``"true"``), no date or timestamp, no text under a wrapper key (``result``,
    ``lookup_result``) and no text that reads like a failure (``{"order_id": X, "info": "does not exist"}`` holds
    nothing of its own)."""
    for name, value in record.items():
        key = _key(name)
        if _call_echo_key(name) or key in _MESSAGE_KEYS or key in _PROSE_KEYS or not _scalar(value):
            continue
        if key in _OK_FLAGS or key in _ERROR_FLAGS or key in _TAG_KEYS:  # how the call went ("found": "nope")
            continue
        if (key in _STATUS_KEYS or key.endswith(("status", "state"))) and (
            _flag_word(value) in _CALL_STATUS or not isinstance(value, str)
        ):
            continue
        if key.endswith(_COUNTER_SUFFIXES) or (isinstance(value, (int, float)) and value == 0):
            continue
        if isinstance(value, str) and (
            key in _WRAPPER_KEYS
            or key.endswith(_WRAPPER_SUFFIXES)
            or _flag_word(value) in _FLAG_TEXT
            or _TIMESTAMP.fullmatch(value.strip().lower())
            or _text_failed(value, echoes, _DEPTH)
        ):
            continue
        if _echoed(_echo_norm(value), echoes):
            continue
        return True
    return False


def _confirmed(content: Any, echoes: frozenset[str], depth: int = 0) -> set[str]:
    """The echoes (normalized values the call was made with, or word-bounded parts of them: :func:`_echoed`) that a
    result holds as a record's field, beside data of the record's own (:func:`_own_data`), as a key of a record (a
    profile keyed by ids) or as an item of a list that holds other values too. Prose never confirms, nor does anything
    under a call-echo key (:func:`_call_echo_key`)."""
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
        own = _own_data(content, echoes)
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
            elif (own and key not in _MESSAGE_KEYS and key not in _PROSE_KEYS and key not in _OK_FLAGS
                  and _scalar(v) and _echoed(name := _echo_norm(v), echoes)):  # fmt: skip
                found.add(name)
    elif isinstance(content, (list, tuple)):
        scalars = [_echo_norm(item) for item in content if _scalar(item)]
        others = any(not _echoed(text, echoes) for text in scalars)
        for item in content:
            if isinstance(item, (Mapping, list, tuple)) or (isinstance(item, str) and _structured(item) is not item):
                found |= _confirmed(item, echoes, depth + 1)
            elif others and _scalar(item) and _echoed(name := _echo_norm(item), echoes):
                found.add(name)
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


def build_state(ctx: Context, mode: str = "turn", *, secret_fields: Collection[str] = ()) -> dict[str, Any]:
    """The data-only Jev state in normative key order (spec §3.5.1).

    ``request``, ``history`` (always present), ``now``, ``user`` (omitted when empty; never the ``secret_fields``),
    ``system`` (only with ``include_system``), then ``progress`` and ``observations`` in loop mode. Widen/fill/resume
    rounds of a loop step see the same state because loop sections follow the observations, not the mode alone.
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
        state["progress"] = [o.progress_line() for o in observations]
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
    "is_loop",
    "parse_messages",
    "render_now",
]
