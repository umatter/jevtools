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

Beyond the secret slots, a **profile secret** (:func:`profile_secrets`: a value under a secret name at any depth of
the profile, one a secret slot reads, or one the host declares in ``Context.secret_fields``) is hidden in every
outward-bound text, consistently (DECISIONS "§3.5.1 / §14 secrets in every outward text"): :class:`Redactor` builds
one outward view in which every whole-token occurrence of it is the marker, in the conversation it sends (user and
assistant turns, tool results, the history's calls), the Jev state and questions, the records, cards and menus, and
the context hash. A marker beside a clear copy would tell the reader which honest value is the secret, so no clear
copy stays anywhere; a secret the catalog itself writes (an enum member) is therefore left alone everywhere.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import re
import secrets
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from jevtools.context import Context
    from jevtools.decision import Prompt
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
    if head != "user":
        return False
    parts = [p for p in rest.split(".") if p]
    return not parts or secret_field(parts[0], frozenset(fields)) or _secret_path(parts)


def _secret_path(parts: Sequence[str]) -> bool:
    """Whether a key along a profile path names a secret (:func:`jevtools.kinds.base.secret_key`): ``bank.pin``,
    ``billing.card.number``."""
    from jevtools.kinds.base import secret_key

    return any(secret_key(part, parts[i - 1] if i else None) for i, part in enumerate(parts))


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


MIN_SECRET_TEXT = 3
"""The shortest profile secret hidden in outward-bound text (:meth:`Redactor.scrub`) and looked for by ``jt.verify``'s
profile scan. Three characters is a payment card's security code (CVV/CVC); a secret of one or two characters is not
looked for anywhere: hiding it would replace every such token (page numbers, counts, initials), and with at most a
few hundred values no hiding protects it (DECISIONS "§3.5.1 / §14 secrets in every outward text")."""


def profile_secrets(
    user: Mapping[str, Any] | None, catalog: Iterable[ToolSpec] | None, declared: Iterable[str] = ()
) -> frozenset[str]:
    """The text of every secret value of profile ``user`` (numbers as text):

    - the leaves a secret slot of ``catalog`` reads (``default_from: user.<field>.<path>``);
    - under a key with a secret name at any depth (:func:`jevtools.kinds.base.secret_key`: ``password``,
      ``bank.pin``, ``billing.card.number``), the leaves under a key with a secret name inside it
      (``credentials.password``, not ``credentials.username``), or every leaf when none has one;
    - every leaf under a path the host ``declared`` secret (``Context.secret_fields``: ``ssn_last4``,
      ``office.door``).

    A field that only a secret slot makes secret (``vault`` for ``vault.token``) gives the leaves that slot reads,
    never its other parts (``vault.region``)."""
    tools = list(catalog or ())
    fields = secret_slot_fields(tools)
    read: dict[str, list[Path]] = {}
    for tool in tools:
        for slot in tool.walk():
            head, _, rest = (slot.default_from or "").partition(".")
            parts = tuple(p for p in rest.split(".") if p)
            if head == "user" and parts and head not in tool.slot_names and is_secret_slot(tool, slot, fields):
                read.setdefault(parts[0], []).append(parts[1:])
    paths = {tuple(p for p in path.split(".") if p) for path in declared}
    out: set[str] = set()
    for key, value in (user or {}).items():
        found = {text for path in read.get(str(key), ()) for text in _texts(_at(value, path))}
        out |= found | _secret_texts(value, str(key), (str(key),), paths, None, bool(found))
    return frozenset(text for text in out if text and text != SECRET_MARKER)


def _secret_texts(value: Any, key: str, path: Path, declared: set[Path], parent: str | None,
                  read: bool = False) -> set[str]:  # fmt: skip
    """The secret texts of ``value``, which sits at ``key`` (under ``parent``) and profile ``path``."""
    from jevtools.kinds.base import secret_key

    if path in declared:
        return set(_texts(value))
    if secret_key(key, parent):
        named = set(_named_texts(value, parent=key)) if isinstance(value, (Mapping, list, tuple)) else set()
        return named or (set() if read else set(_texts(value)))
    out: set[str] = set()
    if isinstance(value, Mapping):
        for k, v in value.items():
            out |= _secret_texts(v, str(k), (*path, str(k)), declared, key)
    elif isinstance(value, (list, tuple)):
        for v in value:
            out |= _secret_texts(v, key, path, declared, parent)
    return out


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
        yield _number_text(value) if not isinstance(value, str) else value
    elif isinstance(value, Mapping):
        for v in value.values():
            yield from _texts(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _texts(v)


def _number_text(value: int | float) -> str:
    """A number as text: an integral float as its integer (``4321.0`` → ``4321``)."""
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e16:
        return str(int(value))
    return str(value)


def _named_texts(value: Any, named: bool = False, parent: str | None = None) -> Iterable[str]:
    """The leaves of a record that sit under a key with a secret name (:func:`jevtools.kinds.base.secret_key`)."""
    from jevtools.kinds.base import secret_key

    if isinstance(value, Mapping):
        for k, v in value.items():
            yield from _named_texts(v, named or secret_key(str(k), parent), str(k))
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _named_texts(v, named, parent)
    elif named:
        yield from _texts(value)


def secret_pattern(text: str) -> re.Pattern[str]:
    """``text`` as a whole token: not inside a longer word or number. An all-digit secret (a PIN) is also not part of
    a date, a time, a dotted or a digit-grouped number (``2026-09-24``, ``12:00``, ``1.2026``, ``12,2026``), whose
    digits it would otherwise match. What it matches is the secret itself, so a marker that stands for it can be
    restored to exactly what was written (:meth:`Redactor.restore`); its copies in jevtools' own texts are
    :func:`copy_patterns`."""
    if text.isdigit():
        return re.compile(rf"(?<![0-9A-Za-z])(?<![0-9][-:./,]){re.escape(text)}(?![0-9A-Za-z])(?![-:./,][0-9])")
    return re.compile(rf"(?<![0-9A-Za-z]){re.escape(text)}(?![0-9A-Za-z])")


CUT_MARK = "\u2026"
"""The ellipsis jevtools ends a cut text with (a label, an option's text, a progress line)."""


def formatted_pattern(text: str) -> re.Pattern[str] | None:
    """A formatted reading of an all-digit secret, the label a number or money slot renders for it: with a zero
    fraction (``737.00`` for ``737``), as a whole token. ``None`` for a text that is not all digits."""
    if not text.isdigit():
        return None
    return re.compile(rf"(?<![0-9A-Za-z])(?<![0-9][-:./,]){re.escape(text)}\.0+(?![0-9A-Za-z])(?![-:./,][0-9])")


def _prefixes(text: str, shortest: int) -> str:
    """The prefixes of ``text`` from ``shortest`` characters to all but its last one, as one regex that tries the
    longest first, factored as nested optional groups (``abc(?:d(?:e)?)?``): a plain alternation of every prefix costs
    a pass per prefix at every position the first characters match."""
    tail = ""
    for c in reversed(text[shortest:-1]):
        tail = f"(?:{re.escape(c)}{tail})?"
    return re.escape(text[:shortest]) + tail


def cut_pattern(text: str) -> re.Pattern[str] | None:
    """A cut copy of ``text``: a prefix of it of at least :data:`MIN_SECRET_TEXT` characters (and shorter than it)
    that starts a token and ends where jevtools' own cut ends it, directly before :data:`CUT_MARK` (a cut text is the
    prefix, right-stripped, then the mark). A label or an option's text is cut from the real value before the scrub,
    so a secret the cut splits leaves no whole token for :func:`secret_pattern` to find, and its prefix would stay in
    clear beside the marker of the same value's other copies (DECISIONS "§3.5.1 / §14 secrets in every outward
    text"). ``None`` for a text too short to have one. Never applied to a text a requester or a tool wrote
    (:meth:`Redactor.outward`, :meth:`Redactor.requester`): a marker there for ``<prefix>…`` would tell the writer
    which prefix they wrote starts the secret (DECISIONS "Review of the 0.4 integration")."""
    if len(text) <= MIN_SECRET_TEXT:
        return None
    guard = r"(?<![0-9][-:./,])" if text.isdigit() else ""
    return re.compile(rf"(?<![0-9A-Za-z]){guard}{_prefixes(text, MIN_SECRET_TEXT)}(?={CUT_MARK})")


def copy_patterns(text: str) -> list[re.Pattern[str]]:
    """The copies of secret ``text`` that jevtools' own texts make and :func:`secret_pattern` misses: its formatted
    reading (:func:`formatted_pattern`) and its cut prefixes (:func:`cut_pattern`)."""
    return [p for p in (formatted_pattern(text), cut_pattern(text)) if p is not None]


@dataclass(frozen=True)
class SecretPatterns:
    """The patterns :func:`scrub` replaces for a set of secrets: ``exact``, each one's whole token (longer first);
    ``formatted`` and ``cut``, their copies in jevtools' own texts (:func:`copy_patterns`; empty for a scrub of a text
    someone else wrote). A cut pattern runs only on a string holding :data:`CUT_MARK`."""

    exact: tuple[re.Pattern[str], ...]
    formatted: tuple[re.Pattern[str], ...] = ()
    cut: tuple[re.Pattern[str], ...] = ()

    def sub(self, text: str) -> str:
        """``text`` with every match the marker."""
        for pattern in self.exact + self.formatted:
            text = pattern.sub(SECRET_MARKER, text)
        if self.cut and CUT_MARK in text:
            for pattern in self.cut:
                text = pattern.sub(SECRET_MARKER, text)
        return text


def secret_patterns(texts: Iterable[str], *, copies: bool = True) -> SecretPatterns:
    """The patterns :func:`scrub` replaces for secret ``texts``: each one's whole-token pattern (longer texts
    first), then, with ``copies``, each one's formatted and cut copies (:func:`copy_patterns`)."""
    ordered = sorted(texts, key=lambda t: (-len(t), t))
    exact = tuple(secret_pattern(t) for t in ordered)
    if not copies:
        return SecretPatterns(exact)
    formatted = tuple(p for p in map(formatted_pattern, ordered) if p is not None)
    cut = tuple(p for p in map(cut_pattern, ordered) if p is not None)
    return SecretPatterns(exact, formatted, cut)


VALUE_KEYS = frozenset({"value", "values", "arguments", "content", "user", "entities", "late", "default"})
"""The keys under which a document holds values (a binding's or an option's value, a call's arguments, a message's
or a tool result's content, the profile and the entity store): under one of these every number is a value, whatever
the keys below it are called."""

STRUCTURAL_KEYS = frozenset({
    "span", "step", "round", "index", "anchor", "latency_ms", "usage", "p", "confidence", "probabilities", "noul",
    "factor", "factors", "gates", "C", "W", "PI", "L", "J", "top", "tools", "alternatives", "answers", "sentinels",
    "card_rounds", "gate_rounds",
})  # fmt: skip
"""The keys under which a document the router writes holds its own structure: a mention's ``span``, an observation's
``step``, a round number, ``usage`` and ``latency_ms``, probabilities. :func:`scrub` with ``doc`` leaves the numbers
under one of these alone (but under a :data:`VALUE_KEYS` key below it, such as a runner-up's ``value``): hiding
them would corrupt the document, and the marker in a span would put the secret's offset beside the clear end of the
span (DECISIONS "§3.5.1 / §14 secrets in every outward text"). ``jt.verify``'s profile scan skips the same numbers."""

_VALUE, _DOC, _META = 0, 1, 2
"""How :func:`_scrub` treats the numbers of a part of a value: all of them (a value), all but under a
:data:`STRUCTURAL_KEYS` key (a document), none but under a :data:`VALUE_KEYS` key (structure)."""


DOCUMENT = _DOC
"""The mode of a whole document the router writes (:func:`number_mode`)."""


def scrubs_numbers(mode: int) -> bool:
    """Whether the numbers of a part of mode ``mode`` are hidden (:func:`number_mode`)."""
    return mode != _META


def number_mode(mode: int, key: str) -> int:
    """The mode of the numbers under ``key`` in a part of mode ``mode`` (:data:`_VALUE`, :data:`_DOC`,
    :data:`_META`)."""
    if mode == _VALUE or key in VALUE_KEYS:
        return _VALUE
    return _META if mode == _META or key in STRUCTURAL_KEYS else _DOC


def scrub(value: Any, texts: Iterable[str], *, doc: bool = False, copies: bool = True) -> Any:
    """``value`` with every whole-token occurrence (:func:`secret_pattern`) of one of ``texts`` of at least
    :data:`MIN_SECRET_TEXT` characters replaced by :data:`SECRET_MARKER`, in every string and mapping key, and every
    number whose text is one of them replaced by it (a copy). Longer texts are replaced first. ``doc``: ``value`` is
    a document the router writes, whose numbers under a :data:`STRUCTURAL_KEYS` key are left alone. ``copies``: the
    formatted and cut copies jevtools' own texts make are replaced too (:func:`copy_patterns`); never for a text a
    requester or a tool wrote."""
    exact = frozenset(t for t in texts if len(t) >= MIN_SECRET_TEXT)
    if not exact:
        return value
    return _scrub(value, exact, secret_patterns(exact, copies=copies), _DOC if doc else _VALUE)


def _scrub(value: Any, exact: frozenset[str], patterns: SecretPatterns, mode: int = _VALUE) -> Any:
    if isinstance(value, str):
        return patterns.sub(value)
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return SECRET_MARKER if mode != _META and _number_text(value) in exact else value
    if isinstance(value, Mapping):
        return {(_scrub(k, exact, patterns) if isinstance(k, str) else k):
                _scrub(v, exact, patterns, number_mode(mode, str(k)))
                for k, v in value.items()}  # fmt: skip
    if isinstance(value, (list, tuple)):
        return [_scrub(v, exact, patterns, mode) for v in value]
    return value


def holds_marker(value: Any) -> bool:
    """Whether any string (or key) of ``value`` holds :data:`SECRET_MARKER`."""
    if isinstance(value, str):
        return SECRET_MARKER in value
    if isinstance(value, Mapping):
        return any(holds_marker(k) or holds_marker(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(holds_marker(v) for v in value)
    return False


_NUMERIC_TEXT = re.compile(r"[0-9\s.,:/+\-]+")
"""Text made of digits and the separators of numbers, dates and times (``4321``, ``12.50``, ``2026-01-15``)."""


def strong_secret(text: str) -> bool:
    """Whether a value is distinctive enough to count as a typed secret among a slot's pool values
    (``router._told_apart``): at least four characters, not made of digits and number separators only (a PIN, a
    date, an amount), and either at least eight characters long or not letters only (``hunter22``, ``pdf-export``,
    an API key; not ``email``)."""
    return len(text) >= 4 and not _NUMERIC_TEXT.fullmatch(text) and (len(text) >= 8 or not text.isalpha())


UNGUESSABLE_BITS = 64
"""The guess space, in bits, from which a profile secret counts as beyond guessing (:func:`unguessable`)."""

UNGUESSABLE_MIN = 12
"""The fewest characters of a secret beyond guessing (:func:`unguessable`)."""


def unguessable(text: str) -> bool:
    """Whether a secret is beyond guessing, so that an outcome the writer of an input sees may depend on whether the
    input holds it: at least :data:`UNGUESSABLE_MIN` characters, and at least :data:`UNGUESSABLE_BITS` bits of
    guess space counted from its character classes (digits, lower case, upper case, anything else): an API key, a
    long random token; not a PIN, a card's number or a password of a few words' length.

    Any such outcome is an equality test: a refusal (``C5.check.secret``), a card (cap ``secret_value``) or a text
    that shows the marker in place of a value the requester wrote tells them that the value is the secret, and a
    requester that can try hundreds of values per request finds a PIN, a security code or a dictionary password in a
    few dozen requests (DECISIONS "§3.5.1 / §14 the requester sees no hidden value"). Records and the texts sent out
    hide every profile secret (:attr:`Redactor.secrets`); only what the requester sees is limited to these."""
    if len(text) < UNGUESSABLE_MIN:
        return False
    classes = (
        (10, any(c.isdigit() for c in text)),
        (26, any(c.islower() for c in text)),
        (26, any(c.isupper() for c in text)),
        (33, any(not c.isalnum() for c in text)),
    )
    alphabet = sum(size for size, present in classes if present)
    return alphabet > 1 and len(text) * math.log2(alphabet) >= UNGUESSABLE_BITS


# --------------------------------------------------------------------------------------------------------------------
# Public text: what a secret may not equal to be hidden
# --------------------------------------------------------------------------------------------------------------------

_TOOL_TEXT: dict[int, tuple[Any, str]] = {}
"""``id(tool) → (tool, its text)``: the text of a catalog tool (:func:`_tool_text`), kept with the tool so an id is
never reused while cached."""
_TOOL_TEXT_MAX = 4096


def _string_leaves(value: Any) -> Iterator[str]:
    """Every string, number and mapping key of a JSON value."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        yield _number_text(value)
    elif isinstance(value, Mapping):
        for k, v in value.items():
            yield str(k)
            yield from _string_leaves(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _string_leaves(v)


def _tool_text(tool: ToolSpec) -> str:
    """Every text a catalog tool writes: its name, descriptions, enum members, defaults, examples and ``x-jev``."""
    hit = _TOOL_TEXT.get(id(tool))
    if hit is not None and hit[0] is tool:
        return hit[1]
    text = "\n".join(_string_leaves(tool.model_dump(mode="json")))
    if len(_TOOL_TEXT) >= _TOOL_TEXT_MAX:
        _TOOL_TEXT.pop(next(iter(_TOOL_TEXT)))
    _TOOL_TEXT[id(tool)] = (tool, text)
    return text


_FIXED_TEXT: list[str] = []


def _fixed_text() -> str:
    """The texts jevtools itself writes into questions, cards and menus (the constants of :mod:`jevtools.templates` and
    :mod:`jevtools.prompts`), and the marker."""
    if not _FIXED_TEXT:
        from jevtools import prompts, templates
        from jevtools.kinds.derived import SECRET_DISPLAY

        texts = [SECRET_MARKER, SECRET_DISPLAY]
        for module in (templates, prompts):
            for name, value in vars(module).items():
                if name.isupper() and isinstance(value, (str, Mapping, list, tuple)):
                    texts += list(_string_leaves(value))
        _FIXED_TEXT.append("\n".join(texts))
    return _FIXED_TEXT[0]


def hidden_secrets(found: Iterable[str], catalog: Iterable[ToolSpec] | None) -> frozenset[str]:
    """The profile secrets ``found`` that every outward-bound text hides (:meth:`Redactor.scrub`): those of at least
    :data:`MIN_SECRET_TEXT` characters that no catalog tool and no fixed template writes as a whole token. Hiding a
    value the catalog shows (an enum member ``2025``, a word of a description) would name it among the catalog's own
    values, so such a secret is left alone everywhere, as consistently as the others are hidden."""
    candidates = [t for t in found if len(t) >= MIN_SECRET_TEXT and t != SECRET_MARKER]
    if not candidates:
        return frozenset()
    public = "\n".join([_fixed_text(), *(_tool_text(tool) for tool in catalog or ())])
    return frozenset(t for t in candidates if not secret_pattern(t).search(public))


# --------------------------------------------------------------------------------------------------------------------
# The redactor
# --------------------------------------------------------------------------------------------------------------------


def _foreign(value: Any) -> Any:
    """The arguments of a call to a tool the catalog lacks (:meth:`Redactor.arguments`): the value under a key with a
    secret name replaced by the marker whatever it is (no schema names its secret paths)."""
    from jevtools.kinds.base import secret_named

    if isinstance(value, Mapping):
        return {k: (SECRET_MARKER if v is not None and secret_named(str(k)) else _foreign(v)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_foreign(v) for v in value]
    return value


def _unmark(value: Any, secret: str) -> Any:
    """``value`` with every marker in a string or key replaced by ``secret`` (a copy)."""
    if isinstance(value, str):
        return value.replace(SECRET_MARKER, secret)
    if isinstance(value, Mapping):
        return {(_unmark(k, secret) if isinstance(k, str) else k): _unmark(v, secret) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_unmark(v, secret) for v in value]
    return value


class Redactor:
    """The secret paths of a catalog's tools, and the outward view of everything a decision sends or records
    (module docstring; DECISIONS "§3.5.1 / §14 secrets in every outward text").

    ``secrets``: the profile secret texts every outward-bound text hides (:func:`hidden_secrets` of
    :func:`profile_secrets`; ``None``: no profile is known). :meth:`scrub` replaces each whole-token occurrence of one
    by the marker, wherever it stands: the conversation (:meth:`outward`), the Jev state and Ballots, the records
    (:meth:`value`, :meth:`arguments`), the context hash (:meth:`outward_doc`). Hiding every copy is what keeps the
    marker from being an oracle for whoever reads those: no clear copy stays beside it to tell which honest value it
    was.

    What the requester sees (cards, menus, the handoff texts, ``x_jev``, ``Router.check``'s outcome) is another
    reader, one who may have written the hidden value: a marker there, or an outcome that depends on it, would tell
    them which value they wrote is the secret. So that side depends only on ``unguessable``, the profile secrets
    beyond guessing (:func:`unguessable`; every one, a catalog text too), and an LLM's reply that copied the marker
    gets the value back (:meth:`restore`; DECISIONS "§3.5.1 / §14 the requester sees no hidden value").
    ``declared``: the host's ``Context.secret_fields``."""

    def __init__(self, catalog: Iterable[ToolSpec] | None, secrets: Iterable[str] | None = None, *,
                 declared: Iterable[str] = (), unguessable: Iterable[str] = ()) -> None:  # fmt: skip
        self._tools = {tool.name: tool for tool in catalog or ()}
        self.fields = secret_slot_fields(self._tools.values())
        self._paths: dict[str, tuple[Path, ...]] = {}
        self.profile = secrets is not None
        """A profile's secrets were given (:meth:`of`): calls to tools the catalog lacks are redacted too."""
        self.secrets = frozenset(t for t in secrets or () if len(t) >= MIN_SECRET_TEXT and t != SECRET_MARKER)
        self.unguessable = frozenset(t for t in unguessable if t != SECRET_MARKER)
        """The profile secrets beyond guessing (:func:`unguessable`), catalog texts included: the only ones an
        outcome or a text the requester sees may depend on."""
        self.declared = tuple(declared)
        self._patterns = secret_patterns(self.secrets)
        self._exact = secret_patterns(self.secrets, copies=False)

    @classmethod
    def of(cls, catalog: Iterable[ToolSpec] | None, user: Context | Mapping[str, Any] | None,
           declared: Iterable[str] = ()) -> Redactor:  # fmt: skip
        """The redactor of ``catalog`` that also hides the secret values of profile ``user`` (a :class:`Context`
        brings its ``secret_fields`` too)."""
        from jevtools.context import Context

        if isinstance(user, Context):
            declared, user = (*declared, *user.secret_fields), user.user
        tools = list(catalog or ())
        found = profile_secrets(user, tools, declared)
        return cls(tools, hidden_secrets(found, tools), declared=declared,
                   unguessable=[t for t in found if unguessable(t)])  # fmt: skip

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

    # -- the outward view of values ---------------------------------------------------------------------------

    def scrub(self, value: Any) -> Any:
        """``value`` with every whole-token occurrence of a profile secret (:attr:`secrets`) the marker, in every
        string and mapping key, and every number whose text is one (a copy; ``value`` itself without secrets)."""
        if not self.secrets:
            return value
        return _scrub(value, self.secrets, self._patterns)

    def scrub_doc(self, doc: Any, *, copies: bool = True) -> Any:
        """A document the router writes (a stored question, a binding, a message) scrubbed as :meth:`scrub` does,
        but for its numbers under a :data:`STRUCTURAL_KEYS` key (a span, a step, a probability), its structure.
        ``copies`` false: a text someone else wrote (a message, a tool result), whose secrets are hidden as whole
        tokens only (:func:`copy_patterns`), so an LLM's reply that copies a marker is restored to exactly what was
        written (:meth:`restore`)."""
        if not self.secrets:
            return doc
        return _scrub(doc, self.secrets, self._patterns if copies else self._exact, _DOC)

    def copies_in(self, text: str) -> list[str]:
        """The copies of a profile secret (:func:`copy_patterns`) that ``text`` holds once its whole tokens are hidden:
        each formatted reading as written, each cut prefix with the :data:`CUT_MARK` after it."""
        if not self.secrets:
            return []
        rest = text
        for pattern in self._exact.exact:
            rest = pattern.sub(SECRET_MARKER, rest)
        found = [m.group(0) for p in self._patterns.formatted for m in p.finditer(rest)]
        if CUT_MARK in rest:
            found += [m.group(0) + CUT_MARK for p in self._patterns.cut for m in p.finditer(rest)]
        return found

    def outward_text(self, doc: Any) -> Any:
        """A text someone else wrote (a message, a tool result) as an LLM reads it: :meth:`scrub_doc` with whole tokens
        only (``copies`` false)."""
        return self.scrub_doc(doc, copies=False)

    def hides(self, value: Any) -> bool:
        """Whether :meth:`scrub` changes ``value`` (it holds a profile secret)."""
        return bool(self.secrets) and self.scrub(value) != value

    def requester(self, value: Any) -> Any:
        """``value`` as the requester sees it: the profile secrets beyond guessing (:attr:`unguessable`) the marker,
        every other value as it is. A guessable one shown as the marker would tell whoever wrote it that it is the
        secret (DECISIONS "§3.5.1 / §14 the requester sees no hidden value")."""
        return scrub(value, self.unguessable, copies=False) if self.unguessable else value

    def holds_unguessable(self, value: Any) -> bool:
        """Whether ``value`` holds a profile secret beyond guessing (:attr:`unguessable`) as a whole token (never a
        prefix before :data:`CUT_MARK`: a refusal for ``sk-live-Q8…`` would let the requester extend a guessed prefix
        one character per request)."""
        return bool(self.unguessable) and self.requester(value) != value

    def occurring(self, source: Any) -> frozenset[str]:
        """The hidden profile secrets (:attr:`secrets`) that occur in ``source`` (a JSON value: messages, a
        context's document) as a whole token or a number, so the outward view of it shows them as the marker."""
        if not self.secrets:
            return frozenset()
        from jevtools.context import parse_arguments

        texts = list(_string_leaves(source))
        # a call's JSON-text arguments read as the outward view reads them (a number as _scrub reads it: 7351.0 is
        # 7351), so a marker shown for one is restored, as a number that is no secret comes back as itself
        texts += [t for text in texts if text.lstrip().startswith("{") and (parsed := parse_arguments(text))
                  for t in _string_leaves(parsed)]  # fmt: skip
        return frozenset(t for t in self.secrets
                         if any(secret_pattern(t).search(text) for text in texts))  # fmt: skip

    def restore(self, value: Any, source: Any, *, marked: bool = False) -> tuple[Any, bool]:
        """``value`` (an LLM's reply or draft that read the outward view of ``source``) with the marker back as the
        one hidden secret ``source`` holds, and whether that was possible. With no hidden secret in ``source``, a
        marker in ``value`` is literal (``source`` itself writes it, or the LLM made it up) and stays; with two or
        more, nobody can tell which one a marker stands for and ``value`` is returned with ``False``, as it is when
        ``marked`` says ``source`` shows the marker for another reason too (a secret slot of a call it carries)."""
        if not holds_marker(value):
            return value, True
        hit = self.occurring(source)
        if not hit:
            return value, not marked
        if len(hit) > 1 or marked:
            return value, False
        (secret,) = hit
        return _unmark(value, secret), True

    def arguments(self, tool: ToolSpec | str | None, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """``arguments`` of a call of ``tool`` as records and outward texts show them: a catalog tool's secret paths
        the marker, a tool the catalog lacks with the value under any key with a secret name the marker (with a
        profile, :attr:`profile`), and every profile secret anywhere the marker (:meth:`scrub`)."""
        return self._arguments(tool, arguments, self._patterns)

    def outward_arguments(self, tool: ToolSpec | str | None, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """:meth:`arguments` of a call someone else wrote (the history's calls: the requester's or an LLM's), whose
        profile secrets are hidden as whole tokens only, as :meth:`outward_text` hides them: a ``<prefix>…`` or a
        ``<pin>.00`` hidden there would tell the requester which prefix starts the secret."""
        return self._arguments(tool, arguments, self._exact)

    def _arguments(self, tool: ToolSpec | str | None, arguments: Mapping[str, Any],
                   patterns: SecretPatterns) -> dict[str, Any]:  # fmt: skip
        spec = self.tool(tool)
        shown = dict(redact_value(dict(arguments), self.paths(spec)))
        if spec is None and self.profile:
            shown = dict(_foreign(shown))
        return dict(_scrub(shown, self.secrets, patterns)) if self.secrets else shown

    def value(self, tool: ToolSpec | str | None, name: str, value: Any) -> Any:
        """The value of top-level slot ``name`` with its secrets, and every profile secret in it, the marker."""
        return self.scrub(redact_value(value, self.slot_paths(tool, name)))

    def part(self, tool: ToolSpec | str | None, name: str, part: str | None, value: Any) -> Any:
        """A runner-up of slot ``name``: the whole value (``part`` ``None``) redacted like the slot's, or the value of
        one of its parts (a list mention, a record leaf), the marker whenever the slot holds a secret."""
        if part is None:
            return self.value(tool, name, value)
        return SECRET_MARKER if value is not None and self.holds(tool, name) else self.scrub(value)

    def restore_in(self, value: Any, ctx: Context) -> tuple[Any, bool]:
        """:meth:`restore` against the conversation of ``ctx`` (its messages and declared observations), ``marked``
        when their outward view shows the marker for another reason than a profile secret (a secret slot of a call
        the history carries, a marker the conversation writes as text)."""
        if not holds_marker(value):
            return value, True
        source = [t.model_dump(mode="json") for t in ctx.messages] + [o.model_dump(mode="json")
                                                                       for o in ctx.observations]  # fmt: skip
        view = Redactor(self.tools, (), declared=self.declared).outward(ctx)
        shown = [t.model_dump(mode="json") for t in view.messages] + [o.model_dump(mode="json")
                                                                       for o in view.observations]  # fmt: skip
        return self.restore(value, source, marked=holds_marker(shown))

    def prompt(self, prompt: Prompt | None, *, requester: bool = True) -> Prompt | None:
        """A card or menu with its text and options' texts scrubbed: as the requester sees it (:meth:`requester`:
        the secrets beyond guessing the marker), or, with ``requester`` false, as a record keeps it (every hidden
        secret the marker, :meth:`scrub`)."""
        if prompt is None:
            return prompt
        hide = self.requester if requester else self.scrub
        options = [o.model_copy(update={"text": hide(o.text)}) for o in prompt.options]
        shown = prompt.model_copy(update={"text": hide(prompt.text), "options": options})
        return prompt if shown == prompt else shown

    # -- the outward view of a context -------------------------------------------------------------------------

    def outward_user(self, user: Mapping[str, Any]) -> dict[str, Any]:
        """The profile as outward texts may show it: every top-level field a secret slot reads or the host
        declared, every top-level key with a secret value's name (:func:`jevtools.kinds.base.secret_key`), every
        deeper key with any secret word in its name (:func:`jevtools.kinds.base.secret_nested`, as a top-level
        field with one is left out of Jev's state) and everything under a declared path, the marker; every profile
        secret elsewhere the marker (:meth:`scrub`)."""
        from jevtools.canonical import jsonable

        declared = {tuple(p for p in path.split(".") if p) for path in self.declared}

        def hide(value: Any, key: str, path: Path, parent: str | None) -> Any:
            from jevtools.kinds.base import secret_key, secret_nested

            if value is None:
                return None
            nested = secret_nested(key, parent) if len(path) > 1 else secret_key(key)
            if path in declared or nested or (len(path) == 1 and key in self.fields):
                return SECRET_MARKER
            if isinstance(value, Mapping):
                return {k: hide(v, str(k), (*path, str(k)), key) for k, v in value.items()}
            if isinstance(value, (list, tuple)):
                return [hide(v, key, path, parent) for v in value]
            return value

        shown = {k: hide(v, str(k), (str(k),), None) for k, v in jsonable(dict(user)).items()}
        return dict(self.scrub(shown))

    def outward(self, ctx: Context) -> Context:
        """The outward view of ``ctx``: what Jev's state, the Escalator, the text LLM and the Filler read, and what
        the context hash covers. Every message's text and content, and the arguments of the tool calls the history
        carries (redacted as :meth:`arguments` does: a catalog tool's secret paths, a foreign tool's secret-named
        keys), every declared observation, and the profile (:meth:`outward_user`), with every profile secret the
        marker. A context with nothing to hide is returned as it is. Never used to extract or execute: the real
        values stay in ``ctx``."""
        from jevtools.context import Observation, Turn, _redacted_observation, redacted_turn

        messages: list[Turn] = []
        changed = False
        for turn in ctx.messages:
            doc = turn.model_dump(mode="json")
            shown = self.scrub_doc(redacted_turn(doc, self.outward_arguments), copies=False)
            if shown == doc:
                messages.append(turn)
            else:
                messages.append(Turn.model_validate(shown))
                changed = True
        observations: list[Observation] = []
        for observation in ctx.observations:
            doc = observation.model_dump(mode="json")
            shown = self.scrub_doc(_redacted_observation(doc, self.outward_arguments), copies=False)
            if shown == doc:
                observations.append(observation)
            else:
                # rebuilt as its own type (a loop's LoopObservation dumps its items, handle and error too, which a
                # plain Observation forbids), and copied so its private state stays (which call it answers)
                cls = type(observation)
                rebuilt = cls.model_validate(shown)
                observations.append(observation.model_copy(update={k: getattr(rebuilt, k) for k in cls.model_fields}))
                changed = True
        user = self.outward_user(ctx.user) if ctx.user else {}
        from jevtools.canonical import jsonable

        if user != jsonable(ctx.user):
            changed = True
        if not changed:
            return ctx
        return ctx.model_copy(update={"messages": messages, "observations": observations, "user": user})

    def outward_doc(self, ctx: Context, secret_fields: Iterable[str] = (), *,
                    doc: Mapping[str, Any] | None = None) -> dict[str, Any]:  # fmt: skip
        """The context document the context hash covers: the :meth:`outward` view's (with ``secret_fields``, the
        top-level secret fields, the marker as :meth:`Context.redacted_doc` puts it, and the entity store
        scrubbed). ``doc``: ``ctx.to_doc()`` computed already."""
        view = self.outward(ctx)
        if view is ctx:
            return ctx.redacted_doc(tuple(secret_fields), doc=doc)
        out = view.redacted_doc(tuple(secret_fields))
        out["entities"] = self.scrub(out.get("entities"))
        return out


__all__ = [
    "DOCUMENT",
    "ID_KEY",
    "ITEM",
    "MIN_SECRET_TEXT",
    "SECRET_MARKER",
    "UNGUESSABLE_BITS",
    "UNGUESSABLE_MIN",
    "STRUCTURAL_KEYS",
    "VALUE_KEYS",
    "Path",
    "Redactor",
    "hidden_secrets",
    "holds_marker",
    "is_secret_slot",
    "marker_paths",
    "number_mode",
    "scrubs_numbers",
    "profile_secrets",
    "redact_value",
    "scrub",
    "secret_field",
    "secret_paths",
    "secret_pattern",
    "secret_patterns",
    "SecretPatterns",
    "copy_patterns",
    "cut_pattern",
    "formatted_pattern",
    "secret_slot_fields",
    "secret_tag",
    "strong_secret",
    "under",
    "unguessable",
]
