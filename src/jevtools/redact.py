"""Secret redaction (DECISIONS "§3.5.1 / §14 secrets never leave the host"): what a record holds in place of a secret.

A slot is **secret** when its value is one the host keeps from Jev:

- its kind is ``secret`` (a ``default_from`` context path, or a schema default);
- its ``default_from`` reads a secret profile field, ``user.<field>…`` with a field whose name is or holds a secret
  word (:func:`jevtools.kinds.base.secret_named`) or that a ``secret`` slot of the catalog reads, whatever its kind
  (a ``derived`` copy of ``user.password``, a span slot that defaults to it);
- its ``default_from`` names a path through or into a secret sibling slot (``creds.key`` where ``creds`` is secret
  or its leaf ``key`` is; ``creds`` where any leaf of it is).

A secret slot may sit at any depth (a record leaf, a list item). Every record of a decision (the trace's bindings and
call, ``Decision.slots``, feedback rows, the loop's steps and observations, notes) holds :data:`SECRET_MARKER` at its
paths instead of the value, whatever the value's origin. Only the executable call (``Decision.call``,
``Decision.tool_calls``) and the pending handle that resumes a card hold the real value. The paths are a property of
the catalog alone, so :func:`jevtools.trace.verify` finds the same ones a trace was redacted at.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from jevtools.spec.models import SlotSpec, ToolSpec

SECRET_MARKER = "‹secret›"
"""What a record holds in place of a secret value (U+2039 and U+203A around ``secret``)."""

ITEM = "[]"
"""A list item's path segment (:data:`jevtools.spec.models.ITEM`)."""

Path = tuple[str, ...]

ID_KEY: bytes = secrets.token_bytes(32)
"""The process's key for :func:`secret_tag` (a ``Router`` without ``id_key``): random, never recorded or sent."""


def secret_tag(key: bytes, *parts: str) -> str:
    """HMAC-SHA256 of ``parts`` under ``key``: what the decision ids mix in for the secrets a record shows as the
    marker (``Router._ids``). Two decisions that differ only in a secret get different ids, and a record's id is
    no hash a secret's guess can be checked against without ``key``."""
    return hmac.new(key, "\x1f".join(parts).encode("utf-8"), hashlib.sha256).hexdigest()


def secret_slot_fields(catalog: Iterable[ToolSpec] | None) -> frozenset[str]:
    """The top-level profile fields a ``secret`` slot of ``catalog`` reads (``default_from: user.<field>…``)."""
    fields: set[str] = set()
    for tool in catalog or ():
        for slot in tool.walk():
            head, _, rest = (slot.default_from or "").partition(".")
            if slot.kind == "secret" and head == "user" and rest:
                fields.add(rest.split(".", 1)[0])
    return frozenset(fields)


def secret_field(name: str, fields: Iterable[str] = ()) -> bool:
    """Whether profile field ``name`` holds a secret: a secret name, or one of ``fields`` (a secret slot reads it)."""
    from jevtools.kinds.base import secret_named

    return name in fields or secret_named(name)


def is_secret_slot(tool: ToolSpec, slot: SlotSpec, fields: Iterable[str] = (), *, _seen: frozenset[str] = frozenset()
                   ) -> bool:  # fmt: skip
    """Whether ``slot`` of ``tool`` is secret (module docstring); ``fields``: :func:`secret_slot_fields` of the
    catalog."""
    if slot.kind == "secret":
        return True
    head, _, rest = (slot.default_from or "").partition(".")
    if not head:
        return False
    if head in tool.slot_names:
        # A copy of a sibling's path is secret when a secret slot lies on that path or under it: ``creds.key`` where
        # ``creds`` is secret or its leaf ``key`` is; ``creds`` where any leaf of it is.
        target = (head, *(p for p in rest.split(".") if p))
        seen = _seen | {".".join(slot.path)}
        for other in tool.walk():
            path = tuple(seg for seg in other.path if seg != ITEM)
            n = min(len(path), len(target))
            key = ".".join(other.path)
            if path[:n] != target[:n] or key in seen:
                continue
            if is_secret_slot(tool, other, fields, _seen=seen | {key}):
                return True
        return False
    return head == "user" and (not rest or secret_field(rest.split(".", 1)[0], frozenset(fields)))


def secret_paths(tool: ToolSpec, fields: Iterable[str] = ()) -> tuple[Path, ...]:
    """The argument paths of ``tool``'s secret slots, outermost only (a secret record hides its leaves)."""
    fields = frozenset(fields)
    found: list[Path] = []
    for slot in tool.walk():
        if any(slot.path[: len(p)] == p for p in found):
            continue
        if is_secret_slot(tool, slot, fields):
            found.append(tuple(slot.path))
    return tuple(found)


def redact_value(value: Any, paths: Iterable[Sequence[str]]) -> Any:
    """``value`` with whatever sits at ``paths`` replaced by :data:`SECRET_MARKER` (a copy; ``value`` is unchanged).
    An empty path is the whole value; ``[]`` walks every item of a list; a missing key or a value of another shape
    is left alone. ``None`` stays ``None`` (an absent secret reveals nothing)."""
    out = value
    for path in paths:
        out = _redact_at(out, tuple(path))
    return out


def _redact_at(value: Any, path: Path) -> Any:
    if value is None:
        return None
    if not path:
        return SECRET_MARKER
    head, rest = path[0], path[1:]
    if head == ITEM:
        if isinstance(value, (list, tuple)):
            return [_redact_at(item, rest) for item in value]
        return value
    if isinstance(value, Mapping) and head in value:
        return {k: (_redact_at(v, rest) if k == head else v) for k, v in value.items()}
    return value


def marker_paths(value: Any, path: Path = ()) -> list[Path]:
    """Where ``value`` holds :data:`SECRET_MARKER` (list items as ``[]``)."""
    if value == SECRET_MARKER:
        return [path]
    if isinstance(value, Mapping):
        return [p for k, v in value.items() for p in marker_paths(v, (*path, str(k)))]
    if isinstance(value, (list, tuple)):
        return [p for v in value for p in marker_paths(v, (*path, ITEM))]
    return []


def under(path: Sequence[str], paths: Iterable[Sequence[str]]) -> bool:
    """Whether ``path`` is one of ``paths`` or lies below one."""
    return any(tuple(path[: len(p)]) == tuple(p) for p in paths)


MIN_SECRET_TEXT = 4
"""The shortest profile secret looked for inside a longer string (:func:`scrub`, ``jt.verify``'s profile scan): a
shorter one (a two-digit code) would match ordinary text; it is still replaced where a value equals it."""


def profile_secrets(user: Mapping[str, Any] | None, catalog: Iterable[ToolSpec] | None) -> frozenset[str]:
    """The text of every secret value of profile ``user`` (numbers as text): the leaves a secret slot of ``catalog``
    reads (``default_from: user.<field>.<path>``), and in a field with a secret name (:func:`secret_field`) its
    value, or the leaves under a key with a secret name (``credentials.password``, not ``credentials.username``),
    or every leaf when none has one. A field that only a secret slot makes secret (``vault`` for ``vault.token``)
    gives the leaves that slot reads, never its other parts (``vault.region``)."""
    from jevtools.kinds.base import secret_named

    tools = list(catalog or ())
    fields = secret_slot_fields(tools)
    read: dict[str, list[Path]] = {}
    for tool in tools:
        for slot in tool.walk():
            head, _, rest = (slot.default_from or "").partition(".")
            parts = tuple(p for p in rest.split(".") if p)
            if head == "user" and parts and head not in tool.slot_names and is_secret_slot(tool, slot, fields):
                read.setdefault(parts[0], []).append(parts[1:])
    out: set[str] = set()
    for key, value in (user or {}).items():
        found = {text for path in read.get(str(key), ()) for text in _texts(_at(value, path))}
        if secret_named(str(key)):
            named = set(_named_texts(value)) if isinstance(value, (Mapping, list, tuple)) else set(_texts(value))
            found |= named or (set() if found else set(_texts(value)))
        out |= found
    return frozenset(text for text in out if text and text != SECRET_MARKER)


def _at(value: Any, path: Path) -> Any:
    for part in path:
        if not isinstance(value, Mapping) or part not in value:
            return None
        value = value[part]
    return value


def _texts(value: Any) -> Iterable[str]:
    """The string and number leaves of a value, as text."""
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, (str, int, float)):
        yield str(value)
    elif isinstance(value, Mapping):
        for v in value.values():
            yield from _texts(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _texts(v)


def _named_texts(value: Any, named: bool = False) -> Iterable[str]:
    """The leaves of a record that sit under a key with a secret name."""
    from jevtools.kinds.base import secret_named

    if isinstance(value, Mapping):
        for k, v in value.items():
            yield from _named_texts(v, named or secret_named(str(k)))
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _named_texts(v, named)
    elif named:
        yield from _texts(value)


def secret_pattern(text: str) -> re.Pattern[str]:
    """``text`` as a whole token: not inside a longer word or number. An all-digit secret (a PIN) is also not part of
    a date, a time or a dotted number (``2026-09-24``, ``12:00``), whose digits it would otherwise match."""
    if text.isdigit():
        return re.compile(rf"(?<![0-9A-Za-z])(?<![0-9][-:./]){re.escape(text)}(?![0-9A-Za-z])(?![-:./][0-9])")
    return re.compile(rf"(?<![0-9A-Za-z]){re.escape(text)}(?![0-9A-Za-z])")


def scrub(value: Any, texts: Iterable[str]) -> Any:
    """``value`` with every leaf that equals one of ``texts`` replaced by :data:`SECRET_MARKER`, and every whole-token
    occurrence of one of at least :data:`MIN_SECRET_TEXT` characters inside a string replaced by it (a copy)."""
    exact = frozenset(texts)
    if not exact:
        return value
    patterns = [secret_pattern(t) for t in sorted(exact, key=len, reverse=True) if len(t) >= MIN_SECRET_TEXT]
    return _scrub(value, exact, patterns)


def _scrub(value: Any, exact: frozenset[str], patterns: Sequence[re.Pattern[str]]) -> Any:
    if isinstance(value, str):
        if value in exact:
            return SECRET_MARKER
        for pattern in patterns:
            value = pattern.sub(SECRET_MARKER, value)
        return value
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return SECRET_MARKER if str(value) in exact else value
    if isinstance(value, Mapping):
        return {k: _scrub(v, exact, patterns) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(v, exact, patterns) for v in value]
    return value


_NUMERIC_TEXT = re.compile(r"[0-9\s.,:/+\-]+")
"""Text made of digits and the separators of numbers, dates and times (``4321``, ``12.50``, ``2026-01-15``)."""


def strong_secret(text: str) -> bool:
    """Whether a profile secret value is distinctive enough to be looked for in values the catalog does not mark
    (:meth:`Redactor.arguments` on a tool the catalog lacks): at least :data:`MIN_SECRET_TEXT` characters, not made
    of digits and number separators only (a PIN, a date, an amount), and either at least eight characters long or
    not letters only (``hunter22``, ``pdf-export``, an API key; not ``email``). Replacing a value only because it
    equals a weak secret would tell whoever reads the record that the value is the secret (an honest invoice number
    equal to a PIN), so a weak one is never looked for there."""
    return len(text) >= MIN_SECRET_TEXT and not _NUMERIC_TEXT.fullmatch(text) and (len(text) >= 8 or not text.isalpha())


def _foreign(value: Any, exact: frozenset[str], patterns: Sequence[re.Pattern[str]]) -> Any:
    """The arguments of a call to a tool the catalog lacks (:meth:`Redactor.arguments`): the value under a key with a
    secret name replaced by the marker whatever it is (no record then says which value was a secret), and each
    strong profile secret (``exact``, :func:`strong_secret`) replaced where a string equals it or holds it as a whole
    token. A number is never replaced, nor its type changed."""
    from jevtools.kinds.base import secret_named

    if isinstance(value, str):
        if value in exact:
            return SECRET_MARKER
        for pattern in patterns:
            value = pattern.sub(SECRET_MARKER, value)
        return value
    if isinstance(value, Mapping):
        return {k: (SECRET_MARKER if v is not None and secret_named(str(k)) else _foreign(v, exact, patterns))
                for k, v in value.items()}  # fmt: skip
    if isinstance(value, (list, tuple)):
        return [_foreign(v, exact, patterns) for v in value]
    return value


class Redactor:
    """The secret paths of a catalog's tools, and the redaction of their values (module docstring). ``secrets``: the
    profile's secret values (:func:`profile_secrets`; ``None``: no profile is known). With them, :meth:`arguments`
    also redacts a call to a tool the catalog lacks (a host's history), whose secret paths no schema names: the value
    under any key with a secret name, and each strong secret (:func:`strong_secret`) wherever it stands. A call to a
    catalog tool is redacted at its secret paths only, so no ordinary value of it is replaced because it happens to
    equal a secret (which would show the secret)."""

    def __init__(self, catalog: Iterable[ToolSpec] | None, secrets: Iterable[str] | None = None) -> None:
        self._tools = {tool.name: tool for tool in catalog or ()}
        self.fields = secret_slot_fields(self._tools.values())
        self._paths: dict[str, tuple[Path, ...]] = {}
        self.profile = secrets is not None
        """A profile's secrets were given (:meth:`of`): calls to tools the catalog lacks are redacted too."""
        self.secrets = frozenset(secrets or ())
        strong = sorted((t for t in self.secrets if strong_secret(t)), key=len, reverse=True)
        self._strong = (frozenset(strong), [secret_pattern(t) for t in strong])

    @classmethod
    def of(cls, catalog: Iterable[ToolSpec] | None, user: Mapping[str, Any] | None) -> Redactor:
        """The redactor of ``catalog`` that also replaces the secret values of profile ``user``."""
        tools = list(catalog or ())
        return cls(tools, profile_secrets(user, tools))

    @property
    def tools(self) -> tuple[ToolSpec, ...]:
        """The catalog's tools."""
        return tuple(self._tools.values())

    def tool(self, tool: ToolSpec | str | None) -> ToolSpec | None:
        """The tool spec (a name is looked up in the catalog; ``None`` when it is not there)."""
        if tool is None or not isinstance(tool, str):
            return tool
        return self._tools.get(tool)

    def paths(self, tool: ToolSpec | str | None) -> tuple[Path, ...]:
        """The secret argument paths of ``tool`` (none for a tool the catalog lacks)."""
        spec = self.tool(tool)
        if spec is None:
            return ()
        if spec.name not in self._paths or self._tools.get(spec.name) is not spec:
            self._paths[spec.name] = secret_paths(spec, self.fields)
        return self._paths[spec.name]

    def slot_paths(self, tool: ToolSpec | str | None, name: str) -> tuple[Path, ...]:
        """The secret paths inside top-level slot ``name``, relative to its value (``()``: the whole value)."""
        return tuple(p[1:] for p in self.paths(tool) if p and p[0] == name)

    def whole(self, tool: ToolSpec | str | None, name: str) -> bool:
        """The top-level slot ``name`` is itself secret."""
        return () in self.slot_paths(tool, name)

    def holds(self, tool: ToolSpec | str | None, name: str) -> bool:
        """The top-level slot ``name`` is secret or holds a secret slot."""
        return bool(self.slot_paths(tool, name))

    def arguments(self, tool: ToolSpec | str | None, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """``arguments`` of a call of ``tool`` with every secret replaced by the marker: a catalog tool's at its secret
        paths; with a profile (:attr:`profile`), a tool the catalog lacks as the class docstring says."""
        spec = self.tool(tool)
        shown = dict(redact_value(dict(arguments), self.paths(spec)))
        if spec is not None or not self.profile:
            return shown
        return dict(_foreign(shown, *self._strong))

    def value(self, tool: ToolSpec | str | None, name: str, value: Any) -> Any:
        """The value of top-level slot ``name`` with its secrets replaced by the marker."""
        return redact_value(value, self.slot_paths(tool, name))

    def part(self, tool: ToolSpec | str | None, name: str, part: str | None, value: Any) -> Any:
        """A runner-up of slot ``name``: the whole value (``part`` ``None``) redacted like the slot's, or the value of
        one of its parts (a list mention, a record leaf), the marker whenever the slot holds a secret."""
        if part is None:
            return self.value(tool, name, value)
        return SECRET_MARKER if value is not None and self.holds(tool, name) else value


__all__ = [
    "ID_KEY",
    "ITEM",
    "MIN_SECRET_TEXT",
    "SECRET_MARKER",
    "Path",
    "Redactor",
    "is_secret_slot",
    "marker_paths",
    "profile_secrets",
    "redact_value",
    "scrub",
    "secret_field",
    "secret_paths",
    "secret_pattern",
    "secret_slot_fields",
    "secret_tag",
    "strong_secret",
    "under",
]
