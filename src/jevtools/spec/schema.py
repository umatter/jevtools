"""A small, dependency-free JSON Schema validator for the keywords jevtools relies on (spec §9 ``schema.py``).

Supported: ``type``, ``enum``, ``const``, ``format`` (asserted), ``pattern``, ``minimum``/``maximum``/
``exclusiveMinimum``/``exclusiveMaximum``/``multipleOf``, ``minLength``/``maxLength``, ``items``/``prefixItems``/
``minItems``/``maxItems``/``uniqueItems``, ``required``/``properties``/``patternProperties``/
``additionalProperties``/``minProperties``/``maxProperties``, ``oneOf``/``anyOf``/``allOf``/``not``,
``if``/``then``/``else``, ``dependentRequired`` and local ``$ref`` (``#/...``). ``x-jev`` and unknown keywords
are ignored. Formats are asserted because an emitted argument must be usable, not merely annotated.
"""

from __future__ import annotations

import copy
import ipaddress
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

Path = tuple[str | int, ...]


@dataclass(frozen=True)
class SchemaError:
    """One validation failure at ``path`` (argument path) for ``keyword``."""

    path: Path
    keyword: str
    message: str

    def __str__(self) -> str:
        where = ".".join(str(p) for p in self.path) or "<root>"
        return f"{where}: {self.keyword}: {self.message}"


# --------------------------------------------------------------------------------------------------------------------
# Formats
# --------------------------------------------------------------------------------------------------------------------

_EMAIL = re.compile(r"[^@\s]+@[^@\s.]+(\.[^@\s.]+)+")
_URI = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*:[^\s]*")
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_HOSTNAME = re.compile(
    r"(?=.{1,253}$)([A-Za-z0-9]([A-Za-z0-9\-]{0,61}[A-Za-z0-9])?)(\.[A-Za-z0-9]([A-Za-z0-9\-]{0,61}[A-Za-z0-9])?)*"
)
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TIME = re.compile(r"\d{2}:\d{2}(:\d{2}(\.\d+)?)?([Zz]|[+\-]\d{2}:\d{2})?")
_DATETIME = re.compile(r"\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?([Zz]|[+\-]\d{2}:\d{2})")
_DURATION = re.compile(r"P(?!$)(\d+Y)?(\d+M)?(\d+W)?(\d+D)?(T(?=\d)(\d+H)?(\d+M)?(\d+(\.\d+)?S)?)?")
_DECIMAL = re.compile(r"-?\d+(\.\d+)?")


def _is_ip(text: str, version: int) -> bool:
    try:
        return ipaddress.ip_address(text).version == version
    except ValueError:
        return False


def _is_date(text: str) -> bool:
    if not _DATE.fullmatch(text):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _is_datetime(text: str) -> bool:
    if not _DATETIME.fullmatch(text):
        return False
    try:
        datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return False
    return True


FORMAT_CHECKS: dict[str, Callable[[str], bool]] = {
    "email": lambda s: _EMAIL.fullmatch(s) is not None,
    "uri": lambda s: _URI.fullmatch(s) is not None,
    "uuid": lambda s: _UUID.fullmatch(s) is not None,
    "ipv4": lambda s: _is_ip(s, 4),
    "ipv6": lambda s: _is_ip(s, 6),
    "hostname": lambda s: _HOSTNAME.fullmatch(s) is not None,
    "date": _is_date,
    "time": lambda s: _TIME.fullmatch(s) is not None,
    "date-time": _is_datetime,
    "duration": lambda s: _DURATION.fullmatch(s) is not None,
    "decimal": lambda s: _DECIMAL.fullmatch(s) is not None,
}
"""Asserted string formats; unknown formats are ignored."""


# --------------------------------------------------------------------------------------------------------------------
# JSON value semantics
# --------------------------------------------------------------------------------------------------------------------


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)


def _is_integer(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return value.is_integer()
    if isinstance(value, Decimal):
        return value.is_finite() and value == value.to_integral_value()
    return False


_TYPE_CHECKS: dict[str, Callable[[Any], bool]] = {
    "null": lambda v: v is None,
    "boolean": lambda v: isinstance(v, bool),
    "integer": _is_integer,
    "number": _is_number,
    "string": lambda v: isinstance(v, str),
    "array": lambda v: isinstance(v, (list, tuple)),
    "object": lambda v: isinstance(v, Mapping),
}


def json_equal(a: Any, b: Any) -> bool:
    """JSON equality: ``1 == 1.0`` but ``true != 1``; arrays by position, objects by key set."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if _is_number(a) and _is_number(b):
        return Decimal(str(a)) == Decimal(str(b))
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(json_equal(x, y) for x, y in zip(a, b, strict=True))
    if isinstance(a, Mapping) and isinstance(b, Mapping):
        return a.keys() == b.keys() and all(json_equal(a[k], b[k]) for k in a)
    return type(a) is type(b) and a == b


def _decimal(value: Any) -> Decimal:
    return Decimal(str(value))


# --------------------------------------------------------------------------------------------------------------------
# $ref resolution
# --------------------------------------------------------------------------------------------------------------------


def resolve_pointer(root: Mapping[str, Any], ref: str) -> Any:
    """Resolve a local JSON pointer ``#/a/b`` against ``root``; raises ``KeyError`` for anything else."""
    if not ref.startswith("#"):
        raise KeyError(f"only local $ref is supported: {ref!r}")
    node: Any = root
    for raw in ref[1:].split("/")[1:] if ref != "#" else ():
        part = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(node, Mapping) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            raise KeyError(f"unresolvable $ref {ref!r}")
    return node


MAX_SCHEMA_DEPTH = 64
"""How deeply a tool's schema may nest objects and arrays (:func:`check_nesting`); :func:`inline_refs` stops at 32
levels anyway, so this only keeps the walkers that run before it from overflowing the stack."""
MAX_INLINED_NODES = 20_000
"""How many objects and arrays :func:`inline_refs` may build: each ``$ref`` copies its target, so a schema of a few
hundred bytes whose definitions refer to each other several times per level expands exponentially."""

_XJEV = "x-jev"
_SCHEMA_MAPS = frozenset(
    {"properties", "patternProperties", "dependentSchemas", "dependencies", "$defs", "definitions"}
)
"""Keywords whose value maps names (any string, ``$ref`` included) to sub-schemas."""
_DATA_KEYWORDS = frozenset({"default", "enum", "const", "examples"})
"""Keywords whose value is data, never a schema: a ``$ref`` or an ``x-jev`` in it is a value like any other."""


def check_nesting(schema: Any, limit: int = MAX_SCHEMA_DEPTH) -> None:
    """Raise ``ValueError`` when ``schema`` nests objects and arrays more than ``limit`` levels deep. Iterative, so a
    schema too deep for the recursive walkers is reported instead of overflowing the stack."""
    stack: list[tuple[Any, int]] = [(schema, 0)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, Mapping):
            children: Any = node.values()
        elif isinstance(node, list):
            children = node
        else:
            continue
        if depth >= limit:
            raise ValueError(f"schema nested too deep (more than {limit} levels of objects and arrays)")
        stack.extend((child, depth + 1) for child in children)


def _merge_ref_xjev(target: Any, sibling: Any, ref: str) -> Any:
    if not isinstance(target, Mapping) or not isinstance(sibling, Mapping):
        if json_equal(target, sibling):
            return sibling
        raise ValueError(f"x-jev beside $ref {ref!r} and the x-jev of {ref!r} differ and are not both objects: "
                         "declare it once")  # fmt: skip
    conflicts = sorted((k for k in sibling.keys() & target.keys() if sibling[k] != target[k]), key=str)
    if conflicts:
        raise ValueError(f"x-jev key(s) {conflicts} beside $ref {ref!r} differ from the x-jev of {ref!r}: declare each "
                         "key once")  # fmt: skip
    return {**target, **sibling}


def _carries_xjev(schema: Any) -> bool:
    """Whether an (inlined) schema declares ``x-jev`` anywhere, data keywords aside."""
    if isinstance(schema, list):
        return any(_carries_xjev(sub) for sub in schema)
    if not isinstance(schema, Mapping):
        return False
    if _XJEV in schema:
        return True
    for key, value in schema.items():
        if key in _DATA_KEYWORDS:
            continue
        if key in _SCHEMA_MAPS and isinstance(value, Mapping):
            if any(_carries_xjev(sub) for sub in value.values()):
                return True
        elif _carries_xjev(value):
            return True
    return False


def _merge_ref_sibling(key: str, target: Any, sibling: Any, ref: str) -> Any:
    """The value of ``key`` when the target of ``$ref`` and a sibling of the ``$ref`` both declare it. Both apply
    (JSON Schema 2019-09), so sub-schemas merge recursively and ``required`` is the union; for any other keyword the
    sibling wins, unless that would drop an ``x-jev`` the target declares (``ValueError``)."""
    if key == _XJEV:
        return _merge_ref_xjev(target, sibling, ref)
    if key in _DATA_KEYWORDS:
        return sibling
    if key == "required" and isinstance(target, list) and isinstance(sibling, list):
        return [*target, *(name for name in sibling if name not in target)]
    if key in _SCHEMA_MAPS and isinstance(target, Mapping) and isinstance(sibling, Mapping):
        merged = dict(target)
        for name, sub in sibling.items():
            merged[name] = _merge_ref_schemas(target[name], sub, ref, f"{key}/{name}") if name in target else sub
        return merged
    if isinstance(target, Mapping) and isinstance(sibling, Mapping):
        return _merge_ref_schemas(target, sibling, ref, key)
    if not json_equal(target, sibling) and _carries_xjev(target):
        raise ValueError(f"{key!r} beside $ref {ref!r} replaces the {key!r} of {ref!r}, which declares x-jev: declare "
                         "the x-jev beside the $ref, or merge the two")  # fmt: skip
    return sibling


def _merge_ref_schemas(target: Any, sibling: Any, ref: str, where: str) -> Any:
    if not isinstance(target, Mapping) or not isinstance(sibling, Mapping):
        return _merge_ref_sibling(where, target, sibling, ref)
    merged = dict(target)
    for key, value in sibling.items():
        merged[key] = _merge_ref_sibling(key, merged[key], value, ref) if key in merged else value
    return merged


def inline_refs(schema: Any, root: Mapping[str, Any] | None = None, *, _depth: int = 0) -> Any:
    """Return a copy of ``schema`` with local ``$ref`` replaced by their targets.

    A sibling of a ``$ref`` applies together with the target (DECISIONS "§3.2 x-jev locations"): a keyword only one of
    them declares is kept, sub-schemas both declare (``properties`` entries, ``items``…) merge recursively,
    ``required`` is the union, ``x-jev`` merges key by key, and otherwise the sibling wins. A key both declare with
    different values in an ``x-jev``, or a sibling that would replace a target sub-schema carrying ``x-jev`` (a
    union, a tuple ``items``), raises ``ValueError``. The names in ``properties`` and the other name maps are never
    keywords, data keywords (``default``, ``enum``, ``const``, ``examples``) are copied as they are, and a ``$ref``
    that is not a string raises ``ValueError``. ``$defs``/``definitions`` are dropped from the result. Recursion
    deeper than 32 levels, or a result of more than :data:`MAX_INLINED_NODES` objects and arrays, raises
    ``ValueError``.
    """
    if root is None:
        root = schema if isinstance(schema, Mapping) else {}
    budget = [MAX_INLINED_NODES]

    def count() -> None:
        budget[0] -= 1
        if budget[0] < 0:
            raise ValueError(f"schema expands to more than {MAX_INLINED_NODES} objects and arrays once its $ref are "
                             "inlined")  # fmt: skip

    def names(entries: Any, depth: int) -> Any:
        if not isinstance(entries, Mapping):
            return inline(entries, depth)
        count()
        return {name: inline(sub, depth + 1) for name, sub in entries.items()}

    def inline(node: Any, depth: int) -> Any:
        if depth > 32:
            raise ValueError("schema $ref nesting too deep (recursive schema?)")
        if isinstance(node, list):
            count()
            return [inline(sub, depth + 1) for sub in node]
        if not isinstance(node, Mapping):
            return node
        count()
        if "$ref" in node:
            ref = node["$ref"]
            if not isinstance(ref, str):
                raise ValueError(f"$ref must be a string, not {type(ref).__name__}: {ref!r:.60}")
            target = inline(resolve_pointer(root, ref), depth + 1)
            merged: dict[str, Any] = dict(target) if isinstance(target, Mapping) else {}
            for key, value in node.items():
                if key == "$ref":
                    continue
                value = keyword(key, value, depth)
                merged[key] = _merge_ref_sibling(key, merged[key], value, ref) if key in merged else value
            return merged
        return {k: keyword(k, v, depth) for k, v in node.items() if k not in ("$defs", "definitions")}

    def keyword(key: Any, value: Any, depth: int) -> Any:
        if key in _DATA_KEYWORDS or key == _XJEV:
            return copy.deepcopy(value)
        if key in _SCHEMA_MAPS:
            return names(value, depth + 1)
        return inline(value, depth + 1)

    return inline(schema, _depth)


# --------------------------------------------------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------------------------------------------------


class _Validator:
    def __init__(self, root: Mapping[str, Any] | bool) -> None:
        self.root = root if isinstance(root, Mapping) else {}

    def run(self, value: Any, schema: Any, path: Path) -> list[SchemaError]:
        if schema is True or schema is None:
            return []
        if schema is False:
            return [SchemaError(path, "false", "no value is allowed")]
        if not isinstance(schema, Mapping):
            return []
        errors: list[SchemaError] = []
        if "$ref" in schema:
            errors += self.run(value, resolve_pointer(self.root, schema["$ref"]), path)
        for check in (self._type, self._enum, self._const, self._string, self._number, self._array, self._object):
            errors += check(value, schema, path)
        errors += self._combinators(value, schema, path)
        return errors

    def _type(self, value: Any, schema: Mapping[str, Any], path: Path) -> list[SchemaError]:
        types = schema.get("type")
        if types is None:
            return []
        names = [types] if isinstance(types, str) else list(types)
        if any(name in _TYPE_CHECKS and _TYPE_CHECKS[name](value) for name in names):
            return []
        return [SchemaError(path, "type", f"expected {' or '.join(names)}")]

    def _enum(self, value: Any, schema: Mapping[str, Any], path: Path) -> list[SchemaError]:
        if "enum" in schema and not any(json_equal(value, member) for member in schema["enum"]):
            return [SchemaError(path, "enum", f"{value!r} is not one of {schema['enum']!r}")]
        return []

    def _const(self, value: Any, schema: Mapping[str, Any], path: Path) -> list[SchemaError]:
        if "const" in schema and not json_equal(value, schema["const"]):
            return [SchemaError(path, "const", f"expected {schema['const']!r}")]
        return []

    def _string(self, value: Any, schema: Mapping[str, Any], path: Path) -> list[SchemaError]:
        if not isinstance(value, str):
            return []
        errors: list[SchemaError] = []
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(SchemaError(path, "minLength", f"shorter than {schema['minLength']}"))
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(SchemaError(path, "maxLength", f"longer than {schema['maxLength']}"))
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            errors.append(SchemaError(path, "pattern", f"does not match {schema['pattern']!r}"))
        check = FORMAT_CHECKS.get(schema.get("format", ""))
        if check is not None and not check(value):
            errors.append(SchemaError(path, "format", f"not a valid {schema['format']}"))
        return errors

    def _number(self, value: Any, schema: Mapping[str, Any], path: Path) -> list[SchemaError]:
        if not _is_number(value):
            return []
        try:
            number = _decimal(value)
        except InvalidOperation:
            return [SchemaError(path, "type", "not a finite number")]
        errors: list[SchemaError] = []
        bounds: tuple[tuple[str, Callable[[Decimal], bool], str], ...] = (
            ("minimum", lambda b: number < b, "less than"),
            ("maximum", lambda b: number > b, "greater than"),
            ("exclusiveMinimum", lambda b: number <= b, "not greater than"),
            ("exclusiveMaximum", lambda b: number >= b, "not less than"),
        )
        for keyword, violated, words in bounds:
            bound = schema.get(keyword)
            if _is_number(bound) and violated(_decimal(bound)):
                errors.append(SchemaError(path, keyword, f"{words} {bound}"))
        step = schema.get("multipleOf")
        if _is_number(step) and _decimal(step) > 0 and number % _decimal(step) != 0:
            errors.append(SchemaError(path, "multipleOf", f"not a multiple of {step}"))
        return errors

    def _array(self, value: Any, schema: Mapping[str, Any], path: Path) -> list[SchemaError]:
        if not isinstance(value, (list, tuple)):
            return []
        errors: list[SchemaError] = []
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(SchemaError(path, "minItems", f"fewer than {schema['minItems']} items"))
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(SchemaError(path, "maxItems", f"more than {schema['maxItems']} items"))
        if schema.get("uniqueItems"):
            for i, item in enumerate(value):
                if any(json_equal(item, other) for other in value[:i]):
                    errors.append(SchemaError((*path, i), "uniqueItems", "duplicate item"))
        prefix = schema.get("prefixItems")
        items = schema.get("items")
        if isinstance(items, list):  # draft-07 tuple form
            prefix, items = items, schema.get("additionalItems", True)
        prefix = prefix or []
        for i, item in enumerate(value):
            sub = prefix[i] if i < len(prefix) else items
            if sub is not None:
                errors += self.run(item, sub, (*path, i))
        return errors

    def _object(self, value: Any, schema: Mapping[str, Any], path: Path) -> list[SchemaError]:
        if not isinstance(value, Mapping):
            return []
        errors: list[SchemaError] = []
        for name in schema.get("required", ()):
            if name not in value:
                errors.append(SchemaError((*path, name), "required", "missing required property"))
        for keyword, words in (("minProperties", "fewer"), ("maxProperties", "more")):
            if keyword in schema:
                bad = len(value) < schema[keyword] if words == "fewer" else len(value) > schema[keyword]
                if bad:
                    errors.append(SchemaError(path, keyword, f"{words} than {schema[keyword]} properties"))
        for name, needed in (schema.get("dependentRequired") or {}).items():
            if name in value:
                for other in needed:
                    if other not in value:
                        errors.append(SchemaError((*path, other), "dependentRequired", f"required when {name} is set"))
        properties = schema.get("properties") or {}
        patterns = schema.get("patternProperties") or {}
        extra = schema.get("additionalProperties", True)
        for name, item in value.items():
            matched = False
            if name in properties:
                matched = True
                errors += self.run(item, properties[name], (*path, name))
            for pattern, sub in patterns.items():
                if re.search(pattern, str(name)):
                    matched = True
                    errors += self.run(item, sub, (*path, name))
            if not matched:
                if extra is False:
                    errors.append(SchemaError((*path, name), "additionalProperties", "unexpected property"))
                elif isinstance(extra, Mapping):
                    errors += self.run(item, extra, (*path, name))
        return errors

    def _combinators(self, value: Any, schema: Mapping[str, Any], path: Path) -> list[SchemaError]:
        errors: list[SchemaError] = []
        for sub in schema.get("allOf", ()):
            errors += self.run(value, sub, path)
        if "anyOf" in schema and not any(not self.run(value, sub, path) for sub in schema["anyOf"]):
            errors.append(SchemaError(path, "anyOf", "matches no alternative"))
        if "oneOf" in schema:
            matches = sum(1 for sub in schema["oneOf"] if not self.run(value, sub, path))
            if matches != 1:
                errors.append(SchemaError(path, "oneOf", f"matches {matches} alternatives, expected exactly 1"))
        if "not" in schema and not self.run(value, schema["not"], path):
            errors.append(SchemaError(path, "not", "matches a forbidden schema"))
        if "if" in schema:
            branch = "then" if not self.run(value, schema["if"], path) else "else"
            if branch in schema:
                errors += self.run(value, schema[branch], path)
        return errors


def validate(
    value: Any, schema: Mapping[str, Any] | bool, *, root: Mapping[str, Any] | None = None
) -> list[SchemaError]:
    """Validate ``value`` against ``schema``; an empty list means valid.

    ``root`` is the document that local ``$ref`` pointers resolve against (default: ``schema``).
    """
    validator = _Validator(root if root is not None else schema)
    return validator.run(value, schema, ())


def fit_schema(value: Any, schema: Mapping[str, Any]) -> Any:
    """``value`` if it is valid under ``schema``; else the exact coercion of a numeric or boolean string to the
    schema's scalar type (``"2"`` → ``2``) when that is valid; else ``None`` (a drafted value the slot cannot take)."""
    if is_valid(value, schema):
        return value
    kind = schema.get("type")
    if isinstance(value, str) and kind in ("integer", "number", "boolean"):
        text = value.strip()
        coerced: Any = None
        if kind == "boolean" and text.lower() in ("true", "false"):
            coerced = text.lower() == "true"
        elif kind == "integer" and re.fullmatch(r"[+-]?\d+", text):
            coerced = int(text)
        elif kind == "number" and re.fullmatch(r"[+-]?(\d+\.?\d*|\.\d+)", text):
            coerced = float(text) if "." in text else int(text)
        if coerced is not None and is_valid(coerced, schema):
            return coerced
    return None


def is_valid(value: Any, schema: Mapping[str, Any] | bool, *, root: Mapping[str, Any] | None = None) -> bool:
    """``True`` when :func:`validate` reports no error."""
    return not validate(value, schema, root=root)


__all__ = [
    "FORMAT_CHECKS",
    "MAX_INLINED_NODES",
    "MAX_SCHEMA_DEPTH",
    "SchemaError",
    "check_nesting",
    "inline_refs",
    "is_valid",
    "json_equal",
    "resolve_pointer",
    "validate",
]
