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


class Redactor:
    """The secret paths of a catalog's tools, and the redaction of their values (module docstring)."""

    def __init__(self, catalog: Iterable[ToolSpec] | None) -> None:
        self._tools = {tool.name: tool for tool in catalog or ()}
        self.fields = secret_slot_fields(self._tools.values())
        self._paths: dict[str, tuple[Path, ...]] = {}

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
        """``arguments`` of a call of ``tool`` with every secret replaced by the marker."""
        return dict(redact_value(dict(arguments), self.paths(tool)))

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
    "SECRET_MARKER",
    "Path",
    "Redactor",
    "is_secret_slot",
    "marker_paths",
    "redact_value",
    "secret_field",
    "secret_paths",
    "secret_slot_fields",
    "secret_tag",
    "under",
]
