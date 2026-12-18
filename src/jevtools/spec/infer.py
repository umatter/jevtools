"""Auto-inference from plain JSON Schema: slot kinds (§3.3.1) and risk tiers (§3.3.2).

``infer_slot`` applies the ordered kind table (first match wins; ``x-jev.kind`` overrides) and fills every other
slot default (stakes, tags, sources, extractors, unit, noun, template packs). ``infer_tier`` applies the ordered tier
rules including the MCP explicit-annotations-only rule and the invitee rule.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from jevtools.candidates import Channel, default_allow_list
from jevtools.policy import Tier
from jevtools.qid import dedupe, sanitize_segment
from jevtools.spec.models import ITEM, Member, SlotSpec, path_key
from jevtools.spec.xjev import ParamXJev
from jevtools.templates import first_sentence, humanize

# --------------------------------------------------------------------------------------------------------------------
# Sources as seen by inference
# --------------------------------------------------------------------------------------------------------------------


@runtime_checkable
class SourceInfo(Protocol):
    """What inference needs from a registered source: its name and the tags it ``provides``."""

    name: str
    provides: Collection[str]


def _source_parts(source: Any) -> tuple[str, frozenset[str]]:
    if isinstance(source, Mapping):
        return str(source["name"]), frozenset(source.get("provides", ()))
    return str(source.name), frozenset(source.provides)


def match_sources(tags: Iterable[str], sources: Iterable[Any], *, name: str = "") -> list[str]:
    """Names of sources whose ``provides`` intersects ``tags``.

    A ``*_id`` name also matches a source named by its prefix (``user_id`` → ``users``).
    """
    wanted = set(tags)
    prefix = name.lower()[:-3] if name.lower().endswith("_id") and len(name) > 3 else None
    matched: list[str] = []
    for source in sources:
        source_name, provides = _source_parts(source)
        by_prefix = prefix is not None and source_name.lower() in (prefix, prefix + "s")
        if (provides & wanted or by_prefix) and source_name not in matched:
            matched.append(source_name)
    return matched


# --------------------------------------------------------------------------------------------------------------------
# Name and schema helpers
# --------------------------------------------------------------------------------------------------------------------

SECRET_NAMES = frozenset({"password", "token", "api_key", "apikey", "secret", "credential"})
TEMPORAL_FORMATS = frozenset({"date-time", "date", "time", "duration"})
TEMPORAL_NAMES = frozenset({"start", "end", "due", "when", "date", "time", "deadline"})
TEMPORAL_SUFFIXES = ("_at", "_date", "_time")
MONEY_WORDS = frozenset({"amount", "price", "cost", "total", "fee", "balance"})
ORDINAL_NAMES = frozenset({"priority", "rating", "severity", "urgency", "importance", "level"})
REF_FORMATS = frozenset({"email", "uri", "uuid", "ipv4", "ipv6", "hostname"})
QUERY_NAMES = frozenset({"query", "q", "search", "keywords", "search_query"})
TITLE_NAMES = frozenset({"subject", "title", "label", "heading", "name"})
BODY_NAMES = frozenset({"body", "message", "content", "text", "description", "note", "comment"})
PLACE_NAMES = frozenset({"city", "place", "location", "country", "address", "destination"})
COSMETIC_STAKES_NAMES = frozenset({"subject", "title", "query", "label"})
CONTENT_STAKES_NAMES = frozenset(
    {
        "body",
        "message",
        "content",
        "text",
        "summary",
        "description",
        "note",
        "notes",
        "comment",
        "comments",
        "explanation",
    }
)
UNIT_SUFFIXES = {
    "_minutes": "minute", "_mins": "minute", "_hours": "hour", "_seconds": "second", "_secs": "second",
    "_days": "day", "_ms": "millisecond", "_pct": "percent", "_percent": "percent", "_bytes": "byte",
    "_weeks": "week", "_months": "month", "_years": "year",
}  # fmt: skip
UNIT_WORDS = {
    "minutes": "minute", "minute": "minute", "hours": "hour", "hour": "hour", "seconds": "second",
    "second": "second", "days": "day", "day": "day", "milliseconds": "millisecond", "percent": "percent",
    "percentage": "percent", "bytes": "byte", "weeks": "week", "week": "week", "months": "month", "month": "month",
    "years": "year", "year": "year",
}  # fmt: skip
CATALOG_PATTERNS = (
    ("^[A-Z]{3}$", "currency", "iso4217"),
    ("^[A-Z]{2}$", "country", "iso3166"),
    ("^[a-z]{2}$", "language", "iso639"),
)
IPV6_RE = r"(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}"
HOSTNAME_RE = r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,}"
FORMAT_EXTRACTORS = {
    "email": ("email",), "uri": ("url",), "uuid": ("uuid",), "ipv4": ("ipv4",),
    "ipv6": (f"regex:{IPV6_RE}",), "hostname": (f"regex:{HOSTNAME_RE}",),
}  # fmt: skip
QUALIFIERS = ("new_", "old_", "current_", "original_", "target_", "selected_")
"""Prefixes a slot name may add to the name of what it holds: ``new_item_ids`` holds item ids, like ``item_ids``."""


def qualified_base(name: str, names: Iterable[str]) -> str | None:
    """The sibling a qualified slot name refines (``new_item_ids`` → ``item_ids`` when the tool has both)."""
    names = set(names)
    return next((name[len(q) :] for q in QUALIFIERS if name.startswith(q) and name[len(q) :] in names), None)


NAME_PATTERN_EXTRACTORS: dict[str, tuple[str, ...]] = {
    "email": ("email",), "url": ("url",), "link": ("url",), "website": ("url",), "uuid": ("uuid",), "guid": ("uuid",),
}  # fmt: skip
"""Pattern extractors a generic string slot gets from a word of its name, when its schema has no ``format``
(``email``, ``customer_email``: an address the user typed)."""
EMAIL_PACK_CUES = ("email", "mail", "message")
EVENT_PACK_CUES = ("event", "meeting", "calendar")
MAX_RECORD_DEPTH = 3
MAX_ENUM_OPTIONS = 252

_WORD = re.compile(r"[a-z0-9]+")
_NUMERIC_SAMPLES = ("250", "250.00", "12.5", "0")


def name_tokens(name: str) -> list[str]:
    """Lowercase tokens of an identifier split on ``_``, ``-``, ``.``, spaces and camelCase."""
    return humanize(name).split()


def _words(text: str | None) -> set[str]:
    return set(_WORD.findall((text or "").lower()))


def _soft_lower(text: str) -> str:
    """Lowercase the first letter unless the first word is an acronym (``URL``)."""
    first = text.split(" ", 1)[0]
    if len(first) > 1 and first.isupper():
        return text
    return text[:1].lower() + text[1:]


def description_phrase(description: str | None) -> str | None:
    """First sentence of a description, first letter lowercased, trailing period removed."""
    if not description or not description.strip():
        return None
    return _soft_lower(first_sentence(description, 400).rstrip(" .")) or None


def default_noun(name: str, description: str | None) -> str:
    """``the`` + description phrase (no doubled article), else ``the`` + humanized name."""
    phrase = description_phrase(description)
    if phrase is None:
        return "the " + humanize(name)
    if phrase.split(" ", 1)[0].lower() in ("the", "a", "an", "your", "this"):
        return phrase
    return "the " + phrase


_KEY_WORD = r"(?:e-?mail(?: address)?|id|identifier|key|path|name)"
_KEY_WORDS = rf"{_KEY_WORD}(?: or {_KEY_WORD})?"
_ARTICLE = r"(?:the|your|a|an|this)"
_NAME_ADJECTIVE = r"(?:first|last|full|given|family|middle|display|new|old|short|long|legal|preferred|original)"
_REF_NOUN_RULES = (
    # the recipient's email address → the recipient
    (re.compile(rf"^{_ARTICLE} (.+?)'s {_KEY_WORDS}$", re.IGNORECASE), r"the \1"),
    # the email address of the person to share with / the workspace path of the file → the person … / the file
    (re.compile(rf"^{_ARTICLE} (?:[\w-]+ )?{_KEY_WORDS} of ({_ARTICLE} .+)$", re.IGNORECASE), r"\1"),
    (re.compile(rf"^{_ARTICLE} (?:[\w-]+ )?{_KEY_WORDS} of (.+)$", re.IGNORECASE), r"the \1"),
    # the recipient email address / the ticket id → the recipient / the ticket; not "the customer's first name" or
    # "the display name", where the word before "name" qualifies the name and names no entity
    (re.compile(rf"^{_ARTICLE} (?!(?:.* )?{_NAME_ADJECTIVE} name$)(.+?) {_KEY_WORDS}$", re.IGNORECASE), r"the \1"),
)


def ref_noun(noun: str) -> str:
    """A ref slot's noun names the entity, not the key's format: ``the recipient's email address`` → ``the
    recipient``. A ref's options are rows labelled by the entity, and "which option is the recipient's email
    address?" reads to Jev as "did the user type an address?", so "Email Tom" drew NOT_STATED (DECISIONS). Likewise
    ``the name of the column containing the values`` → ``the column containing the values``: "Fit an ARIMA to sales"
    drew NOT_STATED for "the name of the column"."""
    for pattern, repl in _REF_NOUN_RULES:
        if pattern.match(noun):
            return pattern.sub(repl, noun)
    return noun


_CLOSED_LIST = re.compile(r"\b(?:either|one of|must be|should be|allowed values?|valid values?|can only be)\b", re.I)
_QUOTED = re.compile(r"'([^']{1,60})'|\"([^\"]{1,60})\"")


_DATE_ONLY_EXAMPLE = re.compile(r"\bYYYY-MM-DD\b(?![T ]?\s*hh)|['\"]\d{4}-\d{2}-\d{2}['\"]", re.I)


def date_format(name: str, description: str | None) -> str | None:
    """``date`` for a temporal string without a ``format`` that names a day: a name ``date`` or ``*_date`` with no
    ``time`` in it, or a description showing a date-only example (``'YYYY-MM-DD'``, ``'2024-05-01'``)."""
    words = name.lower().split("_")
    if "time" in words or "datetime" in words:
        return None
    if words[-1] == "date" or _DATE_ONLY_EXAMPLE.search(description or ""):
        return "date"
    return None


_EXAMPLE_CUE = re.compile(
    r"(?:\bexamples?|\be\.g\.?|\bfor example|\bfor instance|\bsuch as|\blike|\btypical \w+)\s*$", re.I
)
_COLON_LIST = re.compile(r":\s*((?:['\"][^'\"]{1,40}['\"](?:\s*\([^)]{0,40}\))?(?:\s*(?:,|\bor\b|\band\b))*\s*){2,})")


def described_values(description: str | None) -> list[str] | None:
    """Values a description states as the only ones allowed ("should be either 'no longer needed' or 'ordered by
    mistake'"): the quoted values after a closed-list cue, at least two. Examples ("such as 'X'") are not."""
    if not description:
        return None
    listed = _COLON_LIST.search(description)
    if listed is not None and _EXAMPLE_CUE.search(description[: listed.start()]):
        listed = None  # "Examples: '%Y-%m-%d', '%d/%m/%Y', …" lists some values, not the allowed ones
    if listed is not None:  # "Comparison operator: 'eq', 'ne', 'gt', …", "Method: 'a' or 'b'": a list after a colon
        values = [a or b for a, b in _QUOTED.findall(listed.group(1))]
        if len(set(values)) >= 3 or (len(set(values)) == 2 and re.search(r"\bor\b", listed.group(1))):
            return list(dict.fromkeys(values))
    cue = _CLOSED_LIST.search(description)
    if cue is None:
        return None
    rest = description[cue.end() :].split(".", 1)[0] if "such as" not in description[cue.end() :][:40] else ""
    values = [a or b for a, b in _QUOTED.findall(rest)]
    return list(dict.fromkeys(values)) if len(set(values)) >= 2 else None


def with_described_values(schema: Mapping[str, Any]) -> Mapping[str, Any]:
    """A string schema whose description states its allowed values gets them as an ``enum`` (so the slot is a
    closed Choice, and the value is one the tool accepts, not the user's paraphrase)."""
    if schema.get("type") != "string" or "enum" in schema or "const" in schema:
        return schema
    values = described_values(schema.get("description"))
    return {**schema, "enum": values} if values else schema


def default_intent(name: str, description: str | None) -> str:
    """The tool's ``intent``: description phrase, else the humanized tool name."""
    return description_phrase(description) or humanize(name)


def schema_type(schema: Mapping[str, Any]) -> str | None:
    """The primary JSON type (first non-null of a type list)."""
    types = schema.get("type")
    if isinstance(types, str):
        return types
    if isinstance(types, list):
        for t in types:
            if t != "null":
                return str(t)
    return None


def unwrap_nullable(schema: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    """``anyOf/oneOf [T, {"type": "null"}]`` (or ``type: [T, "null"]``) → ``(T merged with outer keys, True)``."""
    for key in ("anyOf", "oneOf"):
        branches = schema.get(key)
        if isinstance(branches, list) and len(branches) == 2:
            real = [b for b in branches if not (isinstance(b, Mapping) and b.get("type") == "null")]
            if len(real) == 1 and isinstance(real[0], Mapping):
                merged = {**real[0], **{k: v for k, v in schema.items() if k != key}}
                return merged, True
    types = schema.get("type")
    if isinstance(types, list) and "null" in types:
        rest = [t for t in types if t != "null"]
        return {**schema, "type": rest[0] if len(rest) == 1 else rest}, True
    return dict(schema), False


def typed_branch(schema: Mapping[str, Any]) -> dict[str, Any]:
    """``anyOf/oneOf [<object with properties>, <free-form object>]`` (a typed model or any dict, as pydantic writes
    ``Model | dict``) → the typed object merged with outer keys: a value built from the typed branch fits both."""
    for key in ("anyOf", "oneOf"):
        branches = schema.get(key)
        if not isinstance(branches, list) or len(branches) != 2 or not all(isinstance(b, Mapping) for b in branches):
            continue
        typed = [b for b in branches if b.get("type") == "object" and b.get("properties")]
        free = [b for b in branches if b.get("type") == "object" and not b.get("properties")]
        if len(typed) == 1 and len(free) == 1:
            return {**typed[0], **{k: v for k, v in schema.items() if k != key}}
    return dict(schema)


def _numeric_pattern(pattern: str | None) -> bool:
    if not pattern:
        return False
    try:
        regex = re.compile(pattern)
    except re.error:
        return False
    return any(regex.search(s) for s in _NUMERIC_SAMPLES) and not regex.search("abc")


def _is_const_union(schema: Mapping[str, Any]) -> list[Mapping[str, Any]] | None:
    for key in ("oneOf", "anyOf"):
        branches = schema.get(key)
        if isinstance(branches, list) and branches and all(isinstance(b, Mapping) and "const" in b for b in branches):
            return branches
    return None


def _object_branches(schema: Mapping[str, Any]) -> list[Mapping[str, Any]] | None:
    for key in ("oneOf", "anyOf"):
        branches = schema.get(key)
        if (
            isinstance(branches, list)
            and branches
            and all(isinstance(b, Mapping) and (schema_type(b) == "object" or "properties" in b) for b in branches)
        ):
            return branches
    return None


def infer_tags(name: str, schema: Mapping[str, Any]) -> tuple[str, ...]:
    """Tags matched against sources' ``provides``: the format, the name and name-derived tags (§3.3.1 row 11)."""
    lname = name.lower()
    tags: list[str] = []
    fmt = schema.get("format")
    if isinstance(fmt, str):
        tags.append(fmt)
        if fmt == "uri":
            tags.append("url")
    tags.append(lname)
    if lname == "account" or lname.endswith("_account") or lname == "account_id":
        tags += ["account_id", "account"]
    if lname.endswith("_id") and len(lname) > 3:
        tags += [lname[:-3]]
    if lname in ("path", "file", "filename", "filepath") or lname.endswith(("_path", "_file")):
        tags += ["path", "file"]
    return tuple(dedupe_keep(tags))


def dedupe_keep(items: Iterable[str]) -> list[str]:
    """Drop repeated items, keeping the first occurrence."""
    seen: set[str] = set()
    return [i for i in items if not (i in seen or seen.add(i))]  # type: ignore[func-returns-value]


def _unit_of(name: str, description: str | None) -> str | None:
    lname = name.lower()
    for suffix, unit in UNIT_SUFFIXES.items():
        if lname.endswith(suffix):
            return unit
    if lname in UNIT_WORDS:  # a slot named ``years`` or ``days``
        return UNIT_WORDS[lname]
    for word in _WORD.findall((description or "").lower()):
        if word in UNIT_WORDS:
            return UNIT_WORDS[word]
    return None


def _catalog_of(schema: Mapping[str, Any], name: str, description: str | None) -> str | None:
    pattern = schema.get("pattern")
    words = set(name_tokens(name)) | _words(description)
    for catalog_pattern, cue, catalog in CATALOG_PATTERNS:
        if pattern == catalog_pattern and cue in words:
            return catalog
    return None


def _members(schema: Mapping[str, Any], declared: Any) -> tuple[Member, ...] | None:
    members: list[Member] | None = None
    if "enum" in schema:
        members = [Member(value=v) for v in schema["enum"]]
    elif (branches := _is_const_union(schema)) is not None:
        members = [Member(value=b["const"], text=b.get("title") or b.get("description")) for b in branches]
    if isinstance(declared, list):
        texts = {repr(d["value"]): d for d in declared if isinstance(d, Mapping) and "value" in d}
        if members is None:
            members = [
                Member(value=d["value"], text=d.get("text") or d.get("description"))
                if isinstance(d, Mapping) and "value" in d
                else Member(value=d)
                for d in declared
            ]
        else:
            members = [
                m.model_copy(
                    update={"text": texts[repr(m.value)].get("text") or texts[repr(m.value)].get("description")}
                )
                if repr(m.value) in texts
                else m
                for m in members
            ]
    return tuple(members) if members is not None else None


# --------------------------------------------------------------------------------------------------------------------
# Slot kind (§3.3.1)
# --------------------------------------------------------------------------------------------------------------------


@dataclass
class _Kind:
    kind: str
    reason: str
    role: str | None = None
    weak: bool = False
    catalog: str | None = None
    source: list[str] = field(default_factory=list)
    extract: tuple[str, ...] = ()
    unit: str | None = None


def infer_kind(
    name: str,
    schema: Mapping[str, Any],
    *,
    siblings: Collection[str] = (),
    sources: Sequence[Any] = (),
    depth: int = 1,
) -> _Kind:
    """Apply rows 1–18 of the §3.3.1 table to one (nullable-unwrapped, ``$ref``-inlined) schema."""
    lname = name.lower()
    tokens = set(name_tokens(name))
    description = schema.get("description")
    words = tokens | _words(description)
    stype = schema_type(schema)
    fmt = schema.get("format")
    structured = "properties" in schema or "items" in schema or _object_branches(schema) is not None
    string_like = stype == "string" or (stype is None and not structured)
    numeric = stype in ("number", "integer")

    if schema.get("readOnly") is True:
        return _Kind("derived", "row 1: readOnly")
    if schema.get("writeOnly") is True or lname in SECRET_NAMES:
        return _Kind("secret", "row 1: writeOnly or secret name")
    if "const" in schema:
        return _Kind("derived", "row 2: const")
    if "enum" in schema or _is_const_union(schema) is not None:
        return _Kind("enum", "row 3: enum")
    if stype == "boolean":
        return _Kind("flag", "row 4: boolean")
    if fmt in TEMPORAL_FORMATS or (string_like and (lname in TEMPORAL_NAMES or lname.endswith(TEMPORAL_SUFFIXES))):
        extract = ("duration",) if fmt == "duration" else ("datetime",)
        return _Kind("temporal", f"row 5: {'format ' + fmt if fmt in TEMPORAL_FORMATS else 'name'}", extract=extract)
    numeric_string = string_like and (fmt == "decimal" or _numeric_pattern(schema.get("pattern")))
    has_currency_sibling = any(s.lower() == "currency" or s.lower().endswith("_currency") for s in siblings)
    if (numeric or numeric_string) and (words & MONEY_WORDS or has_currency_sibling):
        return _Kind("money", "row 6: money", extract=("money",), unit="money")
    if stype == "integer" and tokens & ORDINAL_NAMES and _small_range(schema):
        return _Kind("ordinal", "row 7: bounded ordinal")
    if numeric:
        return _Kind("quantity", "row 8: number", extract=("number",), unit=_unit_of(name, description))
    if fmt in REF_FORMATS:
        tags = [fmt, "url"] if fmt == "uri" else [fmt]
        matched = match_sources(tags, sources)
        if matched:
            return _Kind("ref", f"row 9: format {fmt} + source {', '.join(matched)}", source=matched)
        return _Kind("span", f"row 9: format {fmt}", role=fmt, extract=FORMAT_EXTRACTORS[fmt])
    catalog = _catalog_of(schema, name, description) if string_like else None
    if catalog is not None:
        return _Kind("enum", f"row 10: catalog {catalog}", catalog=catalog)
    if string_like:
        matched = match_sources(infer_tags(name, schema), sources, name=name)
        if matched:
            return _Kind("ref", f"row 11: tag match {', '.join(matched)}", source=matched)
    if stype == "array" or (stype is None and "items" in schema):
        return _Kind("list", "row 12: array")
    if stype == "object" or "properties" in schema or _object_branches(schema) is not None:
        if _object_branches(schema) is not None:
            return _Kind("union", "row 13: oneOf/anyOf of objects")
        if not schema.get("properties") or depth > MAX_RECORD_DEPTH:
            return _Kind("record", "row 13: object without flattenable properties", weak=True)
        return _Kind("record", "row 13: object")
    if lname in QUERY_NAMES:
        return _Kind("text", "row 14: query name", role="query", extract=("clause", "noun_phrase"))
    if lname in TITLE_NAMES:
        return _Kind("text", "row 15: title name", role="title", extract=("clause", "quote"))
    max_length = schema.get("maxLength")
    if lname in BODY_NAMES or (isinstance(max_length, int) and max_length > 200):
        return _Kind("text", "row 16: body name or maxLength > 200", role="body", extract=("clause", "quote"))
    if lname in PLACE_NAMES:
        return _Kind("span", "row 17: place name", role="place", extract=("place",))
    named = tuple(dict.fromkeys(ext for word in lname.split("_") for ext in NAME_PATTERN_EXTRACTORS.get(word, ())))
    return _Kind(
        "span", "row 18: generic string", role="generic", weak=True,
        extract=("clause", "quote", "noun_phrase", *named),
    )  # fmt: skip


def _small_range(schema: Mapping[str, Any]) -> bool:
    low = schema.get("minimum", schema.get("exclusiveMinimum"))
    high = schema.get("maximum", schema.get("exclusiveMaximum"))
    if not isinstance(low, (int, float)) or not isinstance(high, (int, float)):
        return False
    low = low if "minimum" in schema else low + 1
    high = high if "maximum" in schema else high - 1
    return 0 < high - low + 1 <= 11


def default_stakes(kind: str, name: str, role: str | None) -> str:
    """Stakes default (§3.2): cosmetic/content by name (and text role), else identity."""
    lname = name.lower()
    if kind == "text":
        if role in ("query", "title") or lname in COSMETIC_STAKES_NAMES:
            return "cosmetic"
        return "content"
    if lname in COSMETIC_STAKES_NAMES:
        return "cosmetic"
    if lname in CONTENT_STAKES_NAMES:
        return "content"
    return "identity"


def auto_packs(kind: str, role: str | None, name: str, tool_name: str, tool_description: str) -> tuple[str, ...]:
    """Template packs attached by tool name/description (§3.3): email.* for mail tools, event.title for events."""
    if kind != "text":
        return ()
    cues = set(name_tokens(tool_name)) | _words(tool_description)
    lname = name.lower()
    if cues & set(EMAIL_PACK_CUES):
        if lname == "subject":
            return ("email.subject",)
        if role == "body":
            return ("email.body", "email.forward")
    if cues & set(EVENT_PACK_CUES) and lname == "title":
        return ("event.title",)
    return ()


# --------------------------------------------------------------------------------------------------------------------
# infer_slot
# --------------------------------------------------------------------------------------------------------------------


OUTPUT_WORDS = frozenset({"result", "output"})
_OUTPUT_DESCRIPTION = re.compile(r"\bname (?:for|of) the (?:\w+ )?(?:result|output)\b", re.IGNORECASE)


def output_name(name: str, description: str | None) -> bool:
    """Whether a parameter names what the call produces (``result_name``, ``output_name``, "Optional name for the
    pivoted result"). Optional, it takes a value only from a quote or a naming cue ("save it as a table called q3"):
    any other words of the request describe the operation, and offering them as names split Jev's answer between
    "not stated" and a chunk of the request (DECISIONS "optional output names")."""
    tokens = set(name_tokens(name))
    return ("name" in tokens and bool(tokens & OUTPUT_WORDS)) or bool(_OUTPUT_DESCRIPTION.search(description or ""))


def infer_slot(
    name: str,
    schema: Mapping[str, Any],
    *,
    path: tuple[str, ...] | None = None,
    qpath: str | None = None,
    required: bool = False,
    parent: Mapping[str, Any] | None = None,
    xjevs: Mapping[str, ParamXJev] | None = None,
    sources: Sequence[Any] = (),
    tool_name: str = "",
    tool_description: str = "",
    depth: int = 1,
) -> SlotSpec:
    """Compile one parameter into a :class:`SlotSpec` (channels are filled in later by :func:`with_channels`).

    ``schema`` must already be ``$ref``-inlined and ``x-jev``-stripped; ``xjevs`` maps path keys
    (``from_account``, ``attendees[].email``) to their merged declarations; ``parent`` is the enclosing object
    schema (for siblings such as ``currency``).
    """
    path = path or (name,)
    xjevs = xjevs or {}
    x = xjevs.get(path_key(path), ParamXJev())
    schema, nullable = unwrap_nullable(schema)
    schema = typed_branch(schema)
    schema = with_described_values(schema)
    siblings = tuple((parent or {}).get("properties", {}).keys())
    inferred = infer_kind(name, schema, siblings=siblings, sources=sources, depth=depth)
    kind, reason = inferred.kind, inferred.reason
    catalog = inferred.catalog
    if isinstance(x.values, str):
        catalog = x.values
        if x.kind is None:
            kind, reason = "enum", f"x-jev.values catalog {catalog}"
    # an untyped schema is string-like, as in infer_kind; the kinds below exclude structured and numeric values
    declared = x.source is not None and x.kind is None and schema_type(schema) in ("string", None)
    if declared and kind in ("span", "temporal", "text"):
        kind, reason = "ref", "x-jev.source"  # a declared source wins over name heuristics ("time" as a column)
    if x.kind is not None:
        kind, reason = x.kind, "x-jev.kind"
    description = schema.get("description")
    role = inferred.role
    extract = inferred.extract
    if kind == "span" and role == "generic" and not required and x.kind is None and output_name(name, description):
        role, reason, extract = "output_name", f"{reason}; optional output name", ("quote",)
    has_default = "default" in schema or "const" in schema
    qpath = qpath or sanitize_segment(name)
    tags = tuple(x.tags) if x.tags is not None else infer_tags(name, schema)
    source = _slot_source(kind, x, inferred, tags, sources, name)
    if kind == "list" and x.source is not None:
        xjevs = _with_item_source(xjevs, path, x)
    packs = (
        (x.templates,) if isinstance(x.templates, str) else auto_packs(kind, role, name, tool_name, tool_description)
    )
    item, children, branches = _nested(
        kind, name, schema, path, qpath, xjevs, sources, tool_name, tool_description, depth
    )
    probe = x.probe
    return SlotSpec(
        path=path,
        name=name,
        qpath=qpath,
        json_schema=schema,
        description=description,
        title=schema.get("title"),
        format=schema.get("format") or (date_format(name, description) if kind == "temporal" else None),
        kind=kind,
        kind_reason=reason,
        role=role,
        weak=inferred.weak and x.kind is None,
        stakes=x.stakes or default_stakes(kind, name, role),
        required=required,
        nullable=nullable,
        has_default=has_default,
        default=schema.get("default", schema.get("const")),
        default_from=x.default_from,
        source=source,
        tags=tags,
        extract=tuple(x.extract) if x.extract is not None else extract,
        values=_members(schema, x.values),
        catalog=catalog,
        templates=tuple(x.templates) if isinstance(x.templates, list) else (),
        packs=packs,
        derive=tuple(x.derive or ()),
        order_by=dict(x.order_by or {}),
        k=x.k,
        widen=tuple(x.widen) if x.widen is not None else None,
        hierarchy=x.hierarchy,
        unit=x.unit or inferred.unit,
        range=dict(x.range) if x.range else None,
        ask=x.ask,
        noun=x.noun or (ref_noun if kind == "ref" else str)(default_noun(name, description)),
        fallback=x.fallback,
        probe_present=probe.present if probe else None,
        probe_reverse=probe.reverse if probe else None,
        speculate=True if x.speculate is None else x.speculate,
        anchored=x.anchored if x.anchored is not None else bool(item is not None and item.kind == "ref"),
        tolerant=bool(x.tolerant),
        canon=x.canon,
        item=item,
        children=children,
        branches=branches,
        xjev=x,
    )


def _slot_source(
    kind: str, x: ParamXJev, inferred: _Kind, tags: Sequence[str], sources: Sequence[Any], name: str
) -> Any:
    if x.source is not None:
        return x.source
    if kind != "ref":
        return None
    matched = inferred.source or match_sources(tags, sources, name=name)
    if not matched:
        return None
    return matched[0] if len(matched) == 1 else matched


def _with_item_source(xjevs: Mapping[str, ParamXJev], path: tuple[str, ...], x: ParamXJev) -> dict[str, ParamXJev]:
    """A source declared on a list slot applies to its items unless the items declare their own."""
    key = path_key((*path, ITEM))
    item = xjevs.get(key, ParamXJev())
    merged = dict(xjevs)
    if item.source is None:
        merged[key] = item.model_copy(update={"source": x.source})
    return merged


def _nested(
    kind: str,
    name: str,
    schema: Mapping[str, Any],
    path: tuple[str, ...],
    qpath: str,
    xjevs: Mapping[str, ParamXJev],
    sources: Sequence[Any],
    tool_name: str,
    tool_description: str,
    depth: int,
) -> tuple[SlotSpec | None, tuple[SlotSpec, ...], tuple[SlotSpec, ...]]:
    common: dict[str, Any] = {
        "xjevs": xjevs, "sources": sources, "tool_name": tool_name, "tool_description": tool_description,
    }  # fmt: skip
    if kind == "list":
        items = schema.get("items")
        if isinstance(items, Mapping):
            item = infer_slot(name, items, path=(*path, ITEM), qpath=qpath, required=True, depth=depth + 1, **common)
            return item, (), ()
        return None, (), ()
    if kind == "record" and depth <= MAX_RECORD_DEPTH:
        return None, record_children(schema, path, qpath, depth=depth + 1, **common), ()
    if kind == "union":
        branches = []
        for i, branch in enumerate(_object_branches(schema) or []):
            title = branch.get("title") or f"option {i + 1}"
            branch_qpath = f"{qpath}.b{i}"
            children = record_children(branch, path, branch_qpath, depth=depth + 1, **common)
            branches.append(
                SlotSpec(
                    path=path,
                    name=str(title),
                    qpath=branch_qpath,
                    json_schema=dict(branch),
                    description=branch.get("description"),
                    title=branch.get("title"),
                    kind="record",
                    kind_reason="union branch",
                    noun=default_noun(str(title), branch.get("description")),
                    children=children,
                )  # fmt: skip
            )
        return None, (), tuple(branches)
    return None, (), ()


def record_children(
    schema: Mapping[str, Any],
    path: tuple[str, ...],
    qpath: str,
    *,
    depth: int,
    xjevs: Mapping[str, ParamXJev],
    sources: Sequence[Any],
    tool_name: str,
    tool_description: str,
) -> tuple[SlotSpec, ...]:
    """Slot specs of an object's properties (in schema order), with collision-free sanitized qpaths."""
    properties = schema.get("properties") or {}
    required = set(schema.get("required") or ())
    names = list(properties)
    segments = dedupe(sanitize_segment(n) for n in names)
    return tuple(
        infer_slot(
            child,
            properties[child],
            path=(*path, child),
            qpath=f"{qpath}.{segment}" if qpath else segment,
            required=child in required,
            parent=schema,
            xjevs=xjevs,
            sources=sources,
            tool_name=tool_name,
            tool_description=tool_description,
            depth=depth,
        )
        for child, segment in zip(names, segments, strict=True)
    )


# --------------------------------------------------------------------------------------------------------------------
# Channels (§3.4.2)
# --------------------------------------------------------------------------------------------------------------------


def with_channels(slot: SlotSpec, tier: Tier, *, text_tier: Tier | None = None) -> SlotSpec:
    """Fill the allow-list of ``slot`` and its nested specs.

    Declared ``x-jev.channels`` win; otherwise the tier × stakes default of §3.4.2 applies. ``text_tier``, when
    given, replaces ``tier`` for content and cosmetic slots that are not quantities (a tool critical only by the
    fail-safe default keeps the external tier's allow-lists there, §3.3.2 rule 5).
    """
    declared = slot.xjev.channels
    quantity = slot.is_quantity or (slot.item is not None and slot.item.is_quantity)
    own = text_tier if text_tier is not None and slot.stakes != "identity" and not quantity else tier
    channels = (
        tuple(Channel(c) for c in declared)
        if declared is not None
        else default_allow_list(own, slot.stakes, quantity=quantity)
    )
    return slot.model_copy(
        update={
            "channels": channels,
            "item": with_channels(slot.item, tier, text_tier=text_tier) if slot.item is not None else None,
            "children": tuple(with_channels(c, tier, text_tier=text_tier) for c in slot.children),
            "branches": tuple(with_channels(b, tier, text_tier=text_tier) for b in slot.branches),
        }
    )


# --------------------------------------------------------------------------------------------------------------------
# Risk tier (§3.3.2)
# --------------------------------------------------------------------------------------------------------------------

VERB_TIERS: dict[str, Tier] = {
    **dict.fromkeys(
        ("get", "read", "list", "search", "find", "fetch", "lookup", "query", "describe", "show"), Tier.READ
    ),
    **dict.fromkeys(
        ("send", "email", "post", "publish", "share", "forward", "invite", "notify", "reply", "message"), Tier.EXTERNAL
    ),
    **dict.fromkeys(
        ("transfer", "pay", "wire", "refund", "purchase", "buy", "delete", "remove", "drop", "destroy", "revoke"),
        Tier.CRITICAL,
    ),
    **dict.fromkeys(
        ("create", "add", "update", "set", "book", "schedule", "save", "write", "rename", "move"), Tier.WRITE
    ),
}


def plural(word: str) -> str:
    """The regular English plural of ``word`` (``purchase`` → ``purchases``, ``cash`` → ``cashes``, ``company`` →
    ``companies``, ``money`` → ``moneys``). For a verb it is also the third person (``cancels``)."""
    if word.endswith(("s", "x", "z", "ch", "sh")):
        return word + "es"
    if word.endswith("y") and len(word) > 1 and word[-2] not in "aeiou":
        return word[:-1] + "ies"
    return word + "s"


_CRITICAL_WORDS: frozenset[str] = frozenset(v for v, t in VERB_TIERS.items() if t is Tier.CRITICAL) | frozenset(
    {
        # money moving
        "payment", "payout", "charge", "trade", "sell", "withdraw", "withdrawal", "deposit", "checkout", "money",
        "fund",
        # destructive
        "purge", "wipe", "erase", "terminate", "truncate", "cancel",
    }
)  # fmt: skip
CRITICAL_CUES: frozenset[str] = _CRITICAL_WORDS | frozenset(map(plural, _CRITICAL_WORDS)) | {"monies"}
"""Name tokens that make a tool critical wherever they stand, unless a read verb leads (§3.3.2): the critical verbs
of :data:`VERB_TIERS` plus money and destructive words that are not leading verbs of the table, and the plural of
each (:func:`plural`, plus the irregular ``monies``), which for a verb is also its third person (``cancels``).
``order`` and ``invoice`` are not cues: ``update_order_status`` and ``create_invoice`` move no money."""
PEOPLE_TAGS = frozenset({"email", "person"})


def _with_plurals(words: Iterable[str]) -> frozenset[str]:
    return frozenset(words) | frozenset(map(plural, words))


SENSITIVE_OBJECTS: dict[str, frozenset[str]] = {
    # who money goes to (``set_payee``, ``add_beneficiary``)
    "payee": _with_plurals(("payee", "beneficiary")),
    # where it goes (``save_iban``)
    "bank": _with_plurals(("iban", "bic")),
    # what signs in (``update_password``, ``set_mfa``, ``update_passkey``, ``update_2fa``): §3.3.1's SECRET_NAMES and
    # kin
    "credential": _with_plurals(
        (
            "password",
            "passwd",
            "pwd",
            "passcode",
            "passphrase",
            "credential",
            "apikey",
            "passkey",
            "mfa",
            "otp",
            "totp",
            "2fa",
        )
    ),
    # who may do what (``set_permissions``, ``add_privilege``)
    "access": _with_plurals(("permission", "privilege", "acl")),
    # who owns the account (``move_account_ownership``)
    "ownership": _with_plurals(("ownership",)),
    # a sum no plain write names (``add_gratuity``)
    "money": _with_plurals(("gratuity",)),
}
"""Words that, anywhere after the verb of a write-led name, make the tool critical (DECISIONS "§3.3.2 a write verb on
money, payees, credentials or access is critical"): no plain write names them. A word that plain writes also use in
another sense is a :data:`SENSITIVE_HEADS` word instead, read only as the head of the verb's object."""
SENSITIVE_HEADS: dict[str, frozenset[str]] = {
    # the sum itself: §3.3.1's MONEY_WORDS, a tip, and value that moves like money (``set_price``,
    # ``update_balance``, ``add_fee``, ``add_tip``, ``add_credit``, ``create_voucher``, ``send_crypto``; not
    # ``update_cost_center``, ``set_tip_of_the_day`` or ``update_credit_limit``)
    "money": _with_plurals(
        (
            *MONEY_WORDS,
            "tip",
            "crypto",
            "bitcoin",
            "btc",
            "eth",
            "ether",
            "usdc",
            "usdt",
            "stablecoin",
            "voucher",
            "credit",
            "giftcard",
        )
    ),
    # where money goes (``update_bank_details``, ``set_wallet``; not ``update_bank_holiday``)
    "bank": _with_plurals(("bank", "wallet")),
    # what signs in (``rename_secret``, ``create_token``, ``set_pin``; not ``create_secret_santa``,
    # ``update_token_count`` or ``update_pin_location``)
    "credential": _with_plurals(("secret", "token", "pin")),
    # what is billed (``create_subscription``, ``update_billing``; not ``update_billing_contact`` or
    # ``update_billing_address``)
    "subscription": _with_plurals(("subscription", "billing")),
    # who may do what (``update_user_role``, ``add_user_to_admins``, ``add_collaborator``, ``add_administrator``,
    # ``add_superuser``; not ``set_admin_notes``)
    "access": _with_plurals(("role", "admin", "administrator", "superuser", "sudoer", "moderator", "collaborator")),
}
"""Words that make a write critical only as the head of the verb's object: the last word of a phrase after the verb
(phrases split at connectors and prepositions, :data:`PHRASE_BREAKS`), passing over trailing words that name a part of
the same thing (:data:`HEAD_TRAILERS`: ``update_bank_details``, ``set_tip_amount``). A plain write names them as a
modifier of another noun (``update_bank_holiday``, ``set_admin_notes``, ``update_cost_center``)."""
HEAD_TRAILERS: frozenset[str] = frozenset(
    {"id", "ids", "detail", "details", "info", "information", "data", "setting", "settings", "config",
     "configuration", "method", "methods", "source", "sources", "instrument", "instruments", "number", "numbers",
     "value", "values", "amount", "amounts", "token", "tokens", "code", "codes"}
)  # fmt: skip
"""Words after a head that name a part or a form of it (``payment_method``, ``bank_details``, ``pin_number``,
``pin_code``, ``tip_amount``, ``payment_token``): the word before them is a head too."""
PHRASE_BREAKS: frozenset[str] = frozenset(
    {"to", "for", "from", "on", "in", "at", "by", "with", "into", "onto", "via", "per", "as"}
)  # fmt: skip
"""Prepositions that end the verb's object (``set_price_for_product``: ``price``; ``add_user_to_admins``: ``user``
and ``admins``). Not ``of``: ``tip of the day`` is one phrase, and a day is its head."""
CREDENTIAL_PAIRS: tuple[tuple[str, str], ...] = (
    ("api", "key"), ("api", "keys"), ("ssh", "key"), ("ssh", "keys"), ("access", "key"), ("access", "keys"),
    ("deploy", "key"), ("deploy", "keys"), ("public", "key"), ("public", "keys"), ("authorized", "key"),
    ("authorized", "keys"),
    ("private", "key"), ("private", "keys"), ("secret", "key"), ("signing", "key"), ("encryption", "key"),
    ("gpg", "key"), ("pgp", "key"), ("api", "token"), ("auth", "token"), ("access", "token"),
    ("recovery", "email"), ("recovery", "phone"), ("recovery", "code"), ("recovery", "codes"), ("recovery", "key"),
    ("backup", "code"), ("backup", "codes"), ("login", "email"), ("security", "question"),
    ("security", "questions"), ("two", "factor"), ("multi", "factor"),
)  # fmt: skip
"""Two words that name a credential, a key or an account's recovery or login where neither does alone
(``create_api_key``, ``set_recovery_email``, ``update_login_email``, ``add_deploy_key``): an external verb on one is
critical too (``send_api_key``). Adjacent, or for a key with one word between (``add_ssh_public_key``)."""
ACCESS_PAIRS: tuple[tuple[str, str], ...] = (
    ("access", "level"), ("access", "levels"), ("admin", "group"), ("admin", "groups"), ("admins", "group"),
)  # fmt: skip
"""Two adjacent words that name what someone may do (``add_member(access_level)``, GitLab's grant;
``add_user_to_admin_group``): in a write's name or argument, and in an external verb's argument."""
SENSITIVE_PAIRS: tuple[tuple[str, str], ...] = CREDENTIAL_PAIRS + (
    ("account", "owner"), ("account", "holder"), ("authorized", "user"), ("authorized", "users"),
    ("card", "number"), ("account", "number"), ("routing", "number"), ("sort", "code"), ("bank", "account"),
    ("bank", "accounts"), ("wallet", "address"), ("gift", "card"), ("gift", "cards"), *ACCESS_PAIRS,
)  # fmt: skip
""":data:`CREDENTIAL_PAIRS` and the pairs that name bank details or account ownership where neither word does alone
(``set_account_owner``, ``add_authorized_user``, ``card_number``, ``set_wallet_address``, ``update_bank_account``:
not ``routing_key`` or ``routing_rules``, which name a message queue's or a network's)."""
SENSITIVE_ARGUMENTS: frozenset[str] = (
    SENSITIVE_OBJECTS["payee"] | SENSITIVE_OBJECTS["bank"] | SENSITIVE_OBJECTS["ownership"]
    | SENSITIVE_OBJECTS["credential"] | SENSITIVE_OBJECTS["access"]
    | _with_plurals(("cvv", "cvc", "superuser", "sudoer"))
)  # fmt: skip
"""Words that, anywhere in the name of an argument of a write tool (at any depth), make the tool critical: the tool
takes a payee, bank or card details, a credential, permissions or ownership (``create_user(password)``,
``add_member(permissions)``)."""
SENSITIVE_ARGUMENT_HEADS: frozenset[str] = _with_plurals(
    ("payment", "payout", "bank", "billing", "secret", "pin", "wallet")
)  # fmt: skip
"""Words that make a write critical as the head of an argument's name (:data:`HEAD_TRAILERS` passed over:
``book_flight(payment_method)``, ``payout_details``, ``billing_details``, ``secret``; not ``payment_terms``,
``bank_name`` or ``billing_address``). Not the money words: an ``amount`` argument records a sum
(``create_invoice``, ``create_deal``) and the critical cues of the name already cover a tool that moves one. Not
``token`` (page, push and idempotency tokens are no credentials; a slot of kind ``secret`` is, and so are the
:data:`SENSITIVE_PAIRS` ``api_token``, ``access_token``), ``role`` or ``admin`` (an attendee's or a message's role, a
ticket's admin) or ``subscription`` (a pub/sub or webhook subscription), which arguments name in plain writes."""
EXTERNAL_SENSITIVE: frozenset[str] = (
    (SENSITIVE_OBJECTS["credential"] - _with_plurals(("mfa", "otp", "totp", "2fa"))) | _with_plurals(("secret",))
)  # fmt: skip
"""The words an external verb is critical on, anywhere after it: a credential leaves through it (``share_password``,
``send_credentials``, ``forward_secret``; also :data:`CREDENTIAL_PAIRS`: ``send_api_key``). Not a one-time code,
which verification flows send by design (``send_otp``, ``send_mfa_code``), nor ``token`` or ``pin``."""
INVITE_SENSITIVE: frozenset[str] = _with_plurals(
    ("admin", "administrator", "superuser", "sudoer", "moderator", "role", "permission", "privilege", "owner",
     "collaborator")
)  # fmt: skip
"""What ``invite`` is critical on: an invitation that grants access (``invite_admin``, ``invite_owner``); also an
``invite`` (or any external verb) whose tool takes a permissions argument (``invite_user(permissions)``)."""


EXTERNAL_MONEY_HEADS: frozenset[str] = (
    SENSITIVE_HEADS["money"] | SENSITIVE_OBJECTS["money"] | _with_plurals(("certificate",))
)
"""The heads an external verb is critical on: money sent (``send_tip``, ``send_crypto``, ``send_gift_card``, τ²'s
airline ``send_certificate``, a compensation voucher), which no verb of the table but the critical ones names."""
JOINED_WRITES: frozenset[str] = frozenset({
    "grant", "reset", "disable", "enable", "replace", "insert", "upsert", "archive", "clear", "increment",
    "decrement", "lock", "unlock", "approve", "reject", "assign", "unassign", "modify", "merge", "restore", "upload",
    "submit", "execute", "trigger", "rotate", "toggle", "activate", "deactivate", "suspend", "unblock", "ban",
    "enroll", "subscribe", "unsubscribe", "attach", "detach", "unlink", "accept", "decline", "deny", "promote",
    "demote", "install", "uninstall", "deploy", "overwrite", "regenerate", "reopen", "kill", "restart",
    # the second review: ordinary verbs that change state, move value or act as someone
    "close", "freeze", "unfreeze", "block", "void", "disburse", "remit", "settle", "release", "revert", "rollback",
    "push", "authorize", "authorise", "impersonate", "elevate", "escalate", "invalidate", "expire", "kick", "mute",
    "nuke", "mint", "burn", "redeem", "endorse", "award", "sign", "provision", "allocate", "shutdown", "reboot",
    "sudo", "chmod", "chown",
})  # fmt: skip
"""Verbs the table does not know that change something, joined to a read verb (``lookup_and_grant_access``,
``get_user_and_reset_password``): the compound does what jevtools cannot tell, so the fail-safe default holds. A word
right after a read verb's connector is taken as a verb whatever it is (``find_and_replace``, ``fetch_and_lock``),
since the read verb has no object yet, unless it is one of :data:`JOINED_READS`. Words that are nouns as often as
verbs (``tag``, ``label``, ``issue``, ``claim``, ``commit``) are left out: ``list_repos_and_tags`` is a read."""
JOINED_READS: frozenset[str] = frozenset({
    "filter", "rank", "sort", "summarize", "summarise", "parse", "count", "extract", "render", "compare", "aggregate",
    "validate", "translate", "highlight", "analyze", "analyse",
})  # fmt: skip
"""Verbs the table does not know that only read or reshape what was read, joined right after a read verb
(``search_and_filter_products``, ``fetch_and_summarize_page``): the compound stays a read, unless another joined word
is no known verb and none of these (``get_and_validate_then_capture``) or the name has a critical cue
(``fetch_and_render_payment``), which keep the fail-safe default. Not ``format`` (``get_and_format_disk``)."""


def _pair_in(tokens: Sequence[str], pairs: Iterable[tuple[str, str]] = SENSITIVE_PAIRS) -> str | None:
    wanted = set(pairs)
    found = next((f"{a} {b}" for a, b in zip(tokens, tokens[1:], strict=False) if (a, b) in wanted), None)
    if found is not None:
        return found
    # a key named with one word between (ssh public key, deploy signing key)
    return next((f"{a} {b}" for a, b in zip(tokens, tokens[2:], strict=False)
                 if b in ("key", "keys") and (a, b) in wanted), None)  # fmt: skip


def _heads(tokens: Sequence[str]) -> list[str]:
    """The heads of each phrase of ``tokens`` (split at connectors and :data:`PHRASE_BREAKS`; a known verb that opens
    a phrase is its verb, not its object): its last word, and while that is one of the :data:`HEAD_TRAILERS`, the
    word before it too (``bank`` and ``details`` of ``bank_details``; ``invoice`` and ``amount`` of
    ``invoice_amount``). A trailer that is a head word itself keeps counting (``update_push_token``,
    ``set_retry_amount`` are critical: ``update_refresh_token`` and ``update_order_amount`` read the same; THREAT_MODEL
    section 6 lists the friction)."""
    phrases: list[list[str]] = [[]]
    for token in tokens:
        if token in CONNECTORS or token in PHRASE_BREAKS:
            phrases.append([])
        elif phrases[-1] or token not in VERB_TIERS:
            phrases[-1].append(token)
    heads: list[str] = []
    for phrase in phrases:
        kept = list(phrase)
        found = kept[-1:]
        while len(kept) > 1 and kept[-1] in HEAD_TRAILERS:
            kept.pop()
            found.append(kept[-1])
        heads.extend(reversed(found))  # the word before the trailers first: set_tip_amount names a tip
    return heads


def _sensitive_object(body: Sequence[str], *, verb: str, tier: Tier) -> str | None:
    """The word (or pair) after the verb of a name's ``body`` (the name from its verb on) that makes a write or an
    external verb critical: for a write, a :data:`SENSITIVE_PAIRS` pair, a :data:`SENSITIVE_OBJECTS` word anywhere
    or a :data:`SENSITIVE_HEADS` word as the head of the verb's object; for an external verb, a credential
    (:data:`EXTERNAL_SENSITIVE`, :data:`CREDENTIAL_PAIRS`) and, after ``invite``, access
    (:data:`INVITE_SENSITIVE`)."""
    rest = list(body[1:])
    if tier is Tier.WRITE:
        strict = frozenset().union(*SENSITIVE_OBJECTS.values())
        heads = frozenset().union(*SENSITIVE_HEADS.values())
        return (_pair_in(rest) or next((t for t in rest if t in strict), None)
                or next((h for h in _heads(rest) if h in heads), None))  # fmt: skip
    words = EXTERNAL_SENSITIVE | (INVITE_SENSITIVE if verb == "invite" else frozenset())
    return (_pair_in(rest, CREDENTIAL_PAIRS + (("gift", "card"), ("gift", "cards")))
            or next((t for t in rest if t in words), None)
            or next((h for h in _heads(rest) if h in EXTERNAL_MONEY_HEADS), None))  # fmt: skip


def _sensitive_argument(slots: Sequence[SlotSpec], *, tier: Tier) -> tuple[str, str] | None:
    """``(argument path, word)`` of the first argument, at any depth, that makes a write critical: its name holds a
    :data:`SENSITIVE_ARGUMENTS` word or a :data:`SENSITIVE_PAIRS` pair, its head is a
    :data:`SENSITIVE_ARGUMENT_HEADS` word, or it is a secret slot (§3.3.1 row 1: a secret name or ``writeOnly``).
    For an external verb, only an access word (``invite_user(permissions)``, ``share_file(privileges)``): a
    credential argument of a send or a post is most often its own authentication (``post_update(api_key)``,
    ``send_email(smtp_password)``), and a credential the verb sends is named in the tool's name
    (``send_api_key``)."""
    pairs: Sequence[tuple[str, str]]
    if tier is Tier.WRITE:
        words, heads, pairs = SENSITIVE_ARGUMENTS, SENSITIVE_ARGUMENT_HEADS, SENSITIVE_PAIRS
    else:
        words, heads, pairs = SENSITIVE_OBJECTS["access"], frozenset(), ACCESS_PAIRS
    for slot in slots:
        for spec in slot.walk():
            tokens = name_tokens(spec.name)
            word = (_pair_in(tokens, pairs) or next((t for t in tokens if t in words), None)
                    or next((h for h in _heads(tokens) if h in heads), None))  # fmt: skip
            if word is None and spec.kind == "secret" and tier is Tier.WRITE:
                word = "secret"
            if word is not None:
                return spec.key, word
    return None


def tool_verb(name: str) -> str:
    """The first ``_``/``-``/camelCase token of a tool name, lowercased."""
    tokens = name_tokens(name)
    return tokens[0] if tokens else ""


def explicit_annotations(annotations: Mapping[str, Any] | None) -> dict[str, bool]:
    """MCP hint annotations that are explicitly present (``None``/absent values are ignored, §3.3.2)."""
    hints = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
    return {k: bool(annotations[k]) for k in hints if annotations and annotations.get(k) is not None}


def _over_people(slot: SlotSpec, sources: Sequence[Any]) -> bool:
    people_sources = {n for n, provides in map(_source_parts, sources) if provides & PEOPLE_TAGS}
    for spec in slot.walk():
        if spec.kind in ("ref", "span") and (spec.format == "email" or set(spec.source_names) & people_sources):
            return True
    return False


HANDOFF_OBJECTS = frozenset(
    {
        "agent",
        "agents",
        "human",
        "humans",
        "support",
        "operator",
        "operators",
        "representative",
        "representatives",
        "call",
        "chat",
        "conversation",
    }
)
"""A ``transfer`` of one of these hands the conversation to a person (external), not money (critical)."""


CONNECTORS = frozenset({"and", "or", "then"})
"""Words that join verbs in a compound name (``get_or_create_…``, ``fetch_and_delete_…``): the verb after one counts
as well as the leading one (§3.3.2)."""
FAIL_SAFE_REASON = "fail-safe default (declare x-jev.risk)"


def infer_tier(
    name: str,
    *,
    risk: Tier | str | None = None,
    annotations: Mapping[str, Any] | None = None,
    slots: Sequence[SlotSpec] = (),
    sources: Sequence[Any] = (),
) -> tuple[Tier, str]:
    """Risk tier and the reason (§3.3.2): x-jev.risk > destructiveHint > the name (verb, critical cue, a write verb
    on a sensitive object or with a sensitive argument, invitee rule, else critical: fail-safe, confirm-only until
    certified), raised to external by openWorldHint. ``readOnlyHint`` never lowers what the name infers (DECISIONS
    "§3.3.2 readOnlyHint never lowers the name's tier"): it agrees with a read verb and stands in for the fail-safe
    default of a name with no verb jevtools knows anywhere, and is overruled by any other tier the name gives, read
    from the first known verb when a prefix leads (:func:`_prefixed_tier`)."""
    if risk is not None:
        return Tier(risk), "x-jev.risk"
    hints = explicit_annotations(annotations)
    if hints.get("destructiveHint"):
        return Tier.CRITICAL, "annotation destructiveHint"
    tier, reason = _name_tier(name, slots, sources)
    if hints.get("readOnlyHint"):
        if reason == FAIL_SAFE_REASON:
            # a server prefix before the verb (gmail_send_email, bank_update_payee) hides the verb from rule 5, not
            # from the hint: the name from its first known verb on decides, and only a read lets the hint stand
            tier, reason = _prefixed_tier(name, slots, sources) or (Tier.READ, "")
        if tier is Tier.READ:
            return Tier.READ, "annotation readOnlyHint"
        reason = f"{reason} over readOnlyHint"
    if hints.get("openWorldHint") and tier < Tier.EXTERNAL:
        return Tier.EXTERNAL, "annotation openWorldHint"  # a floor: it never lowers what the name says
    return tier, reason


def _prefixed_tier(name: str, slots: Sequence[SlotSpec], sources: Sequence[Any]) -> tuple[Tier, str] | None:
    """The tier of a name read from its first known verb after a leading prefix (``gmail_send_email``: ``send``;
    ``mcp__bank__update_payee``: ``update`` on ``payee``), with the prefix in the reason; ``None`` when no word of the
    name is a known verb. Only ``readOnlyHint`` reads it (:func:`infer_tier`): without the hint such a name is
    critical by rule 5 already."""
    tokens = name_tokens(name)
    at = next((i for i, t in enumerate(tokens) if i and t in VERB_TIERS), None)
    if at is None:
        return None
    tier, reason = _name_tier(name, slots, sources, verb_at=at)
    return tier, f"{reason} after prefix '{' '.join(tokens[:at])}'"


def _name_tier(name: str, slots: Sequence[SlotSpec], sources: Sequence[Any], *, verb_at: int = 0) -> tuple[Tier, str]:
    """Rules 3-5 of §3.3.2: the tier a tool's name gives it, read from its ``verb_at``-th word (the first, unless a
    prefix leads: :func:`_prefixed_tier`)."""
    tokens = name_tokens(name)
    handoff = bool(HANDOFF_OBJECTS & set(tokens[verb_at:]))  # a prefix (chat_transfer_x) names no handoff

    def verb_tier(word: str) -> Tier | None:
        return Tier.EXTERNAL if word == "transfer" and handoff else VERB_TIERS.get(word)

    body = tokens[verb_at:]
    verb = body[0] if body else ""
    tier = verb_tier(verb)
    joined = [body[i + 1] for i in range(len(body) - 1) if body[i] in CONNECTORS]
    if tier is not None:  # a compound name does what its strongest verb does
        for word in joined:
            other = verb_tier(word)
            if other is not None and other > tier:
                verb, tier = word, other
    cues = [t for t in tokens if t in CRITICAL_CUES and not (t == "transfer" and handoff)]
    if tier is Tier.CRITICAL:
        return tier, f"verb '{verb}'"
    if tier is Tier.READ and not set(joined) & set(cues):
        # a word of JOINED_READS right after the read keeps it a read only when every other joined word is a known
        # verb or one of JOINED_READS too, and the name has no cue (get_and_validate_then_capture, fetch_and_render_
        # payment keep the fail-safe default)
        reshaped = not cues and all(w in JOINED_READS or verb_tier(w) is not None for w in joined)

        # and a word that is no known verb and none of JOINED_READS, joined after "then" or after a verb (a known
        # one or one of JOINED_READS), is unknown wherever it stands: a read verb first never hides a later one
        # (get_and_fetch_then_capture); joined after a noun it may be one (list_repos_and_tags)
        def after_verb(i: int) -> bool:
            return body[i] == "then" or verb_tier(body[i - 1]) is not None or body[i - 1] in JOINED_READS

        unknown = [body[i + 1] for i in range(len(body) - 1) if body[i] in CONNECTORS
                   and verb_tier(body[i + 1]) is None
                   and ((i == 1 and not (reshaped and body[i + 1] in JOINED_READS)) or body[i + 1] in JOINED_WRITES
                        or (body[i + 1] not in JOINED_READS and after_verb(i)))]  # fmt: skip
        if unknown:
            return Tier.CRITICAL, FAIL_SAFE_REASON  # a verb jevtools does not know joined to the read
        return tier, f"verb '{verb}'"  # reading a payment moves nothing
    if cues:
        return Tier.CRITICAL, f"name token '{cues[0]}'"
    if verb == "transfer" and handoff:
        return Tier.EXTERNAL, "verb 'transfer' + handoff object"
    writer = next((w for w in (body[:1] + joined) if verb_tier(w) is Tier.WRITE), None)
    sender = next((w for w in (body[:1] + joined) if verb_tier(w) is Tier.EXTERNAL and w != "transfer"), None)
    # a write that changes money, a payee, credentials, a subscription, access or ownership is critical, also when an
    # external verb is joined to it (update_password_and_notify); so is an external verb a credential leaves through
    # (share_password, send_api_key) or an invitation that grants access (invite_admin, invite_user(permissions))
    for actor, kind in ((writer, Tier.WRITE), (sender, Tier.EXTERNAL)):
        if actor is None or tier not in (Tier.WRITE, Tier.EXTERNAL):
            continue
        sensitive = _sensitive_object(body, verb=actor, tier=kind)
        if sensitive is not None:
            return Tier.CRITICAL, f"verb '{actor}' + object '{sensitive}'"
        argument = _sensitive_argument(slots, tier=kind)
        if argument is not None:
            return Tier.CRITICAL, f"verb '{actor}' + argument '{argument[0]}' ({argument[1]})"
    if tier is Tier.WRITE and any(_over_people(slot, sources) for slot in slots):
        return Tier.EXTERNAL, f"verb '{verb}' + invitee rule"
    if tier is not None:
        return tier, f"verb '{verb}'"
    return Tier.CRITICAL, FAIL_SAFE_REASON


__all__ = [
    "SourceInfo",
    "CONNECTORS",
    "CRITICAL_CUES",
    "FAIL_SAFE_REASON",
    "VERB_TIERS",
    "auto_packs",
    "default_intent",
    "default_noun",
    "described_values",
    "output_name",
    "ref_noun",
    "default_stakes",
    "description_phrase",
    "explicit_annotations",
    "infer_kind",
    "infer_slot",
    "infer_tags",
    "infer_tier",
    "match_sources",
    "name_tokens",
    "plural",
    "record_children",
    "schema_type",
    "tool_verb",
    "unwrap_nullable",
    "with_channels",
]
