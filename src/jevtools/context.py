"""The host context of a decision and the Jev ``state`` built from it (spec §3.5.1, §6).

``Context`` bundles the conversation (``messages``), the clock, the user profile, registered sources, loop
observations and the entity store. :func:`build_state` renders the *data-only* state that every question of a round
refers to, in the normative key order ``request, history, now, user, system, progress, observations``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, SerializerFunctionWrapHandler, field_validator, model_serializer

from jevtools.canonical import canonical_str, jsonable, sha256_of
from jevtools.preview import PREVIEW_CHARS, text_preview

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
    def _serialize(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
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
        return cls(
            role=role,
            text=_text_of(content),
            name=message.get("name"),
            tool_call_id=message.get("tool_call_id"),
            tool_calls=tuple(message.get("tool_calls") or ()),
            content=content,
            failed=role == "tool" and _flagged_failed(message),
        )

    def to_state(self) -> dict[str, str]:
        """The ``history`` entry: ``{"role", "text"}``."""
        return {"role": self.role, "text": self.text}


def _text_of(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [p.get("text", "") for p in content if isinstance(p, Mapping) and p.get("type", "text") == "text"]
        return "\n".join(part for part in parts if part)
    return canonical_str(content)


def parse_messages(messages: str | Turn | Iterable[Message | Turn]) -> list[Turn]:
    """Accept a bare string (one user turn), a :class:`Turn` or a sequence of OpenAI-style messages/turns."""
    if isinstance(messages, str):
        return [Turn(role="user", text=messages, content=messages)]
    if isinstance(messages, Turn):
        return [messages]
    return [Turn.from_message(m) for m in messages]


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

    @property
    def vouches(self) -> bool:
        """Whether this result can vouch for values when its tool is trusted: an ``ok`` result that holds data,
        not one that reports a failure or found nothing (:func:`looks_failed`). A failed lookup vouches neither for
        its fields nor for the arguments the LLM wrote for it; its text stays ``tool_output``."""
        return self.status == "ok" and not looks_failed(self.content)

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
        calls: dict[str, tuple[str, dict[str, Any]]] = {}
        step = max((o.step for o in observations), default=0)
        request = self.request
        for turn in self.messages:
            calls.update(_tool_calls_by_id([turn]))  # a result pairs with the nearest earlier call with its id
            if turn.role != "tool":
                continue
            step += 1
            name, arguments = calls.get(turn.tool_call_id or "", (turn.name or "tool", {}))
            content = turn.content if turn.content is not None else turn.text
            text = content if isinstance(content, str) else canonical_str(jsonable(content))
            content = _structured(content)  # a JSON result keeps its fields: trust is judged per field (trusted_leaf)
            # an error the message or an MCP result flags is an error observation, as the loop's own (mcp_is_error)
            flagged = turn.failed or (isinstance(content, Mapping) and _error_flag(content))
            observations.append(
                Observation(
                    step=step,
                    tool=turn.name or name,
                    status="error" if flagged else "ok",
                    content=content,
                    preview=text_preview(text, request, PREVIEW_CHARS),
                    arguments=arguments,
                    call_id=turn.tool_call_id,
                )
            )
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


def _tool_calls_by_id(turns: Sequence[Turn]) -> dict[str, tuple[str, dict[str, Any]]]:
    calls: dict[str, tuple[str, dict[str, Any]]] = {}
    for turn in turns:
        for call in turn.tool_calls:
            function = call.get("function") or {}
            raw = function.get("arguments") or "{}"
            try:
                arguments = json.loads(raw) if isinstance(raw, str) else dict(raw)
            except (ValueError, TypeError):
                arguments = {}
            calls[str(call.get("id", ""))] = (str(function.get("name", "tool")), arguments)
    return calls


def _structured(content: Any) -> Any:
    """A tool result sent as JSON text, parsed into its object or array (other content unchanged)."""
    if isinstance(content, str) and content.lstrip()[:1] in ("{", "["):
        try:
            return json.loads(content)
        except ValueError:
            return content
    return content


_FAILED_PREFIXES = ("error", "failed", "failure", "exception", "not found", "no such", "unknown", "not executed",
                    "invalid", "404", "sorry", "unauthorized", "unauthorised", "forbidden", "access denied",
                    "permission denied", "traceback")  # fmt: skip
_HTTP_ERROR_TEXT = re.compile(
    r"(?:http(?:/[\d.]+)?\s+)?[45]\d\d\b[\s:\-]*(?:bad request|unauthori[sz]ed|forbidden|not found|method not allowed|"
    r"conflict|gone|unprocessable|too many requests|internal server error|bad gateway|service unavailable|"
    r"gateway time-?out|error)"
)
"""Text that starts with an HTTP error status and its reason (``500 Internal Server Error``, ``HTTP 403 Forbidden``)."""
_LOOKUP_NOUNS = (r"(?:order|record|user|customer|account|item|entry|entries|result|match|product|reservation|booking|"
                 r"payment|ticket|document|file|page|data|contact|profile|transaction|invoice)")  # fmt: skip
_FAILED_TEXT = re.compile(
    r"\b(?:not found|no such|(?:does|do|did)(?: not|n['’]t) exist|(?:could|can)(?:not|n['’]t| not) (?:be )?"
    r"(?:find|found|locate|located|retrieve|retrieved|resolve|resolved)|unable to (?:find|locate|retrieve|resolve|"
    r"fetch|load|process|complete)|failed to|an? (?:unexpected |internal )?error (?:occurred|has occurred)|"
    rf"(?:internal|unexpected) (?:server )?error|no (?:matching )?{_LOOKUP_NOUNS}s? (?:(?:was|were) )?"
    r"(?:found|match(?:es|ed)?|exists?)\b|timed out)"
)
"""Phrases that say a lookup failed or found nothing, anywhere in the first :data:`_FAILED_TEXT_SPAN` characters
("Order X could not be found.", "No order matches X.", "We were unable to find …")."""
_FAILED_TEXT_SPAN = 200
_MESSAGE_KEYS = frozenset({"message", "detail", "msg", "code", "error_code", "error_message", "error_description"})
_FAILED_STATUS = frozenset({"error", "fail", "failed", "failure", "exception", "not_found", "not found", "notfound"})
"""``status`` words that report the lookup's own failure: they count when nothing but an envelope surrounds them, or
a message says why (a record's own ``status: "failed"`` beside its fields is the record's state)."""
_OK_STATUS = frozenset({"ok", "success", "succeeded", "successful"})
_STATUS_KEYS = ("status", "status_code", "statuscode", "http_status", "httpstatus", "http_status_code")
_MCP_KEYS = frozenset({"content", "structuredcontent", "structured_content", "iserror", "is_error", "_meta", "meta"})
_ENVELOPE_KEYS = _MESSAGE_KEYS | frozenset({"ok", "success", "iserror", "is_error", "jsonrpc", "_meta", "meta",
                                            "request_id", "requestid", "trace_id", "traceid", "timestamp"})  # fmt: skip
"""Keys around a payload that say how the call went, not what it found."""
_EMPTY: tuple[Any, ...] = (None, "", [], {})


def _flag_word(value: Any) -> str | None:
    return value.strip().lower() if isinstance(value, str) else None


def _truthy(value: Any) -> bool:
    """``true``, ``1`` or their text (an error flag)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value == 1
    return _flag_word(value) in ("true", "1", "yes")


def _falsy(value: Any) -> bool:
    """``false``, ``0`` or their text (a success flag that reports a failure)."""
    if isinstance(value, bool):
        return not value
    if isinstance(value, int):
        return value == 0
    return _flag_word(value) in ("false", "0", "no")


def _http_error(value: Any) -> bool:
    """An HTTP error status, as a number or digits (``404``, ``"500"``)."""
    if isinstance(value, bool):
        return False
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    return isinstance(value, int) and 400 <= value <= 599


def _error_flag(content: Mapping[str, Any]) -> bool:
    """``isError``/``is_error`` true (an MCP ``CallToolResult``, :func:`jevtools.loop.mcp_is_error`)."""
    return any(_truthy(v) for k, v in content.items() if str(k).lower() in ("iserror", "is_error"))


def _flagged_failed(message: Message) -> bool:
    """Whether a ``tool`` message itself flags its result as an error: ``is_error``/``isError`` true or
    ``status: "error"`` (a LangChain ``ToolMessage``), or a dumped :class:`Turn`'s ``failed``."""
    return _error_flag(message) or _flag_word(message.get("status")) == "error" or message.get("failed") is True


def _status_failed(keys: Mapping[str, Any]) -> bool:
    """A ``status`` that reports the lookup's own failure: an HTTP error code under any status key, or a failure word
    when the rest is only an envelope (``data`` included: JSend) or a message says why."""
    if any(_http_error(keys.get(k)) for k in _STATUS_KEYS):
        return True
    if _flag_word(keys.get("status")) not in _FAILED_STATUS:
        return False
    rest = set(keys) - {"status", "data"}
    return rest <= _ENVELOPE_KEYS or any(keys.get(k) not in _EMPTY for k in _MESSAGE_KEYS)


def _envelope(key: str, value: Any) -> bool:
    """A key that says how the call went (:data:`_ENVELOPE_KEYS`, a success ``status``), not what it found."""
    if key in _ENVELOPE_KEYS:
        return True
    return key in _STATUS_KEYS and (_flag_word(value) in _OK_STATUS or isinstance(value, int)
                                    or (isinstance(value, str) and value.strip().isdigit()))  # fmt: skip


def looks_failed(content: Any) -> bool:
    """Whether a tool result reports a failure or found nothing (the message may still carry an ``ok`` status):

    - nothing: ``None``, ``null``, empty text or containers, only message fields (``{"detail": "Not Found"}``) or only
      empty values (``{"order": null}``);
    - an error flag: ``isError``/``is_error`` true (an MCP ``CallToolResult``), an ``error``/``errors`` value, ``ok`` or
      ``success`` false (``false``, ``0`` or their text);
    - an error status: an HTTP 4xx/5xx under ``status``/``status_code``/``statusCode``, or a ``status`` word such as
      ``error`` or ``failed`` with nothing else but an envelope (JSend's ``data`` included) or with a message;
    - text, or text content parts, that start like an error ("Error: …", "Not executed: …", "404 …", "500 Internal
      Server Error") or say early on that the lookup failed or found nothing ("Order X could not be found.", "No
      order matches X.").

    Envelopes are looked through: an MCP result is judged by its ``structuredContent`` and its content blocks, a
    JSON-RPC response by its ``result``, and a payload wrapped in envelope keys (``{"result": {...}}``,
    ``{"success": true, "data": [...]}``) by the payload; lists whose items all failed fail. A ``status`` beside the
    record's own fields (a failed payment) is the record's state and says nothing about the lookup."""
    content = _structured(content)
    if content is None:
        return True
    if isinstance(content, str):
        text = content.strip().strip("\"'").strip().lower()
        if text in ("", "null", "none") or text.startswith(_FAILED_PREFIXES) or _HTTP_ERROR_TEXT.match(text):
            return True
        return _FAILED_TEXT.search(text[:_FAILED_TEXT_SPAN]) is not None
    if isinstance(content, Mapping):
        if not content:
            return True
        keys = {str(k).lower(): v for k, v in content.items()}
        if _error_flag(keys) or any(keys.get(k) not in (*_EMPTY, False) for k in ("error", "errors")):
            return True
        if any(k in keys and _falsy(keys[k]) for k in ("ok", "success")) or _status_failed(keys):
            return True
        if set(keys) <= _MESSAGE_KEYS or all(v in _EMPTY for v in keys.values()):
            return True
        if isinstance(keys.get("content"), list) and set(keys) <= _MCP_KEYS:  # an MCP CallToolResult
            structured = keys.get("structuredcontent", keys.get("structured_content"))
            blocks = keys["content"]
            if structured is None:
                return looks_failed(blocks)
            return looks_failed(structured) or (bool(blocks) and looks_failed(blocks))
        if "jsonrpc" in keys:  # a JSON-RPC response (its error is handled above)
            return looks_failed(keys.get("result"))
        payload = [v for k, v in keys.items() if not _envelope(k, v)]
        if payload and all(v in _EMPTY for v in payload):
            return True
        (only,) = payload if len(payload) == 1 else (None,)
        return isinstance(only, (Mapping, list)) and looks_failed(only)
    if isinstance(content, Sequence) and not isinstance(content, (bytes, bytearray)):
        if not content:
            return True
        parts = [p for p in content if isinstance(p, Mapping) and p.get("type") == "text"]
        if parts and len(parts) == len(content):
            return looks_failed(" ".join(str(p.get("text", "")) for p in parts))
        return all(isinstance(item, Mapping) and looks_failed(item) for item in content)
    return False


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
