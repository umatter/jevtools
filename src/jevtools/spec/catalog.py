"""The ``Catalog``: compiled tools from any source (spec §3.1, §3.2, §7.1).

Compilation merges the ``x-jev`` layers (inline > MCP ``_meta`` > sidecar/hints > ``Annotated`` markers),
validates them (unknown keys are errors), infers every slot (§3.3.1), the tier (§3.3.2) and the channel
allow-lists (§3.4.2), and assigns sanitized tool ids (§3.5.2).
"""

from __future__ import annotations

import difflib
import inspect
import os
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from jevtools.canonical import sha256_of
from jevtools.errors import CatalogError, ConstraintError, UnknownToolError, unknown_name
from jevtools.policy import Tier
from jevtools.qid import tool_ids
from jevtools.spec.constraints import Constraint, parse
from jevtools.spec.infer import (
    FAIL_SAFE_REASON,
    default_intent,
    explicit_annotations,
    infer_tier,
    record_children,
    with_channels,
)
from jevtools.spec.ingest import (
    RawTool,
    mcp_tools,
    merge_declared,
    raw_from_callable,
    raw_from_mcp,
    raw_from_openai,
    raw_from_pydantic,
)
from jevtools.spec.models import ITEM, SlotSpec, ToolSpec, path_key
from jevtools.spec.schema import InlineBudget, check_nesting, inline_refs, resolve_pointer
from jevtools.spec.sidecar import Sidecar, coerce_sidecar
from jevtools.spec.xjev import PARAM_KEYS, TOOL_KEYS, ParamXJev, ToolXJev
from jevtools.templates import humanize

XJEV = "x-jev"

SidecarLike = Sidecar | Mapping[str, Any] | str | os.PathLike[str] | None
ToolLike = Mapping[str, Any] | Callable[..., Any] | type[BaseModel] | RawTool
"""Anything :meth:`Catalog.from_any` accepts: OpenAI or MCP tool dicts, callables/``@jt.tool`` objects,
pydantic models, or :class:`RawTool`."""


def strip_xjev(schema: Any) -> Any:
    """A deep copy of ``schema`` without any ``x-jev`` key (spec §3.2: call before forwarding to an LLM provider)."""
    if isinstance(schema, Mapping):
        return {k: strip_xjev(v) for k, v in schema.items() if k != XJEV}
    if isinstance(schema, list):
        return [strip_xjev(v) for v in schema]
    return schema


Binds = Literal["root", "param", "definition", "none"]

_UNION_KEYWORDS = ("anyOf", "oneOf", "allOf")
"""Sub-schemas at the same parameter path (a union or intersection of the schema itself)."""
_DETACHED_SCHEMA = ("additionalProperties", "additionalItems", "unevaluatedProperties", "unevaluatedItems", "contains",
                    "propertyNames", "not", "if", "then", "else", "contentSchema")  # fmt: skip
"""Keywords whose value is one sub-schema that no parameter is compiled from."""
_DETACHED_MAPS = ("patternProperties", "dependentSchemas", "dependencies")
"""Keywords whose value maps names to sub-schemas that no parameter is compiled from (``dependencies`` may also map
to a list of names, which is no schema)."""
_DETACHED_LISTS = ("prefixItems",)
"""Keywords whose value is a list of sub-schemas that no parameter is compiled from (so is a tuple ``items``)."""
_DEFINITION_MAPS = ("$defs", "definitions")
"""Definitions: their ``x-jev`` applies wherever a ``$ref`` uses them (refs are inlined before compilation)."""
_DATA_KEYWORDS = ("default", "enum", "const", "examples")
"""Keywords whose value is data: an ``x-jev`` in it is a value, not a site."""
_KNOWN_KEYWORDS = frozenset(
    ("properties", "items", "$ref", XJEV, *_DATA_KEYWORDS, *_UNION_KEYWORDS, *_DETACHED_SCHEMA, *_DETACHED_MAPS,
     *_DETACHED_LISTS, *_DEFINITION_MAPS)
)  # fmt: skip
"""Keywords :func:`xjev_sites` reads as JSON Schema. Under any other key (OpenAPI ``components``, an ``x-*``
extension) every ``x-jev`` is found by a plain scan and binds like a definition's: only through a ``$ref``."""
_MAX_WALK_DEPTH = 256
"""How deep :func:`xjev_sites` follows ``$ref`` chains before it reports the schema as too deep."""


@dataclass(frozen=True)
class XJevSite:
    """One ``x-jev`` in a parameters schema: the JSON pointer of the schema that carries it, the parameter path it
    applies to, what it binds and the declared value (not necessarily an object)."""

    pointer: str
    path: tuple[str, ...]
    binds: Binds
    """``root`` (tool-level keys), ``param`` (the parameter at ``path``), ``definition`` (a ``$defs`` entry, applied
    through ``$ref``) or ``none`` (a sub-schema no parameter is compiled from)."""
    value: Any


def _pointer_token(name: str) -> str:
    return str(name).replace("~", "~0").replace("/", "~1")


def xjev_sites(
    schema: Any,
    path: tuple[str, ...] = (),
    *,
    pointer: str = "",
    binds: Binds | None = None,
    follow_refs: bool = False,
) -> Iterator[XJevSite]:
    """Every ``x-jev`` of a parameters schema, in every sub-schema location JSON Schema has.

    The parameters root's own ``x-jev`` binds tool-level keys. ``properties`` add a path segment, a schema-valued
    ``items`` adds ``[]``, ``anyOf``/``oneOf``/``allOf`` branches keep the path: those bind parameters (a branch of
    the root's own union binds nothing itself, but properties below it do). ``$defs``/``definitions`` are
    definitions. Every other sub-schema (``additionalProperties``, ``patternProperties``, ``prefixItems``, a tuple
    ``items``, ``not``, ``if``/``then``/``else``, ``dependentSchemas``, ``contains``, ``propertyNames``,
    ``unevaluated*``, …) binds none, and nor does anything below it. ``x-jev`` in data (``default``, ``enum``,
    ``const``, ``examples``) is not a site. Under a key that is no JSON Schema keyword (OpenAPI ``components``, an
    ``x-*`` extension), every ``x-jev`` at any depth is a site and binds like a definition's.

    With ``follow_refs``, a local ``$ref`` at a location that binds is followed: its target is walked as if it sat
    there (its sites carry the target's pointer), definitions are reached only that way, and each target is walked
    once per kind of location, so a recursive schema ends. This is what :func:`xjev_problems` uses to find definitions
    whose ``x-jev`` no ``$ref`` applies where ``x-jev`` binds.
    """
    at_root = not path and not pointer and binds in (None, "param")
    seen: set[tuple[str, str]] | None = set() if follow_refs else None
    root_doc = schema if isinstance(schema, Mapping) else {}
    yield from _sites(schema, path, pointer, binds or "param", at_root, root_doc, seen, 0)


def _sites(
    schema: Any,
    path: tuple[str, ...],
    pointer: str,
    mode: Binds,
    at_root: bool,
    root_doc: Mapping[str, Any],
    seen: set[tuple[str, str]] | None,
    depth: int,
) -> Iterator[XJevSite]:
    if not isinstance(schema, Mapping):
        return
    if depth > _MAX_WALK_DEPTH:
        raise ValueError(f"schema nested too deep (more than {_MAX_WALK_DEPTH} levels through $ref)")
    here: Binds = mode
    if mode == "param" and not path:
        here = "root" if at_root else "none"  # a branch of the root's own union binds no parameter
    if XJEV in schema:
        yield XJevSite(pointer, path, here, schema[XJEV])
    ref = schema.get("$ref")
    if seen is not None and mode != "none" and isinstance(ref, str) and ref.startswith("#"):
        if (ref, here) not in seen:
            seen.add((ref, here))
            try:
                target = resolve_pointer(root_doc, ref)
            except KeyError:  # reported when the refs are inlined
                target = None
            yield from _sites(target, path, ref[1:], mode, at_root, root_doc, seen, depth + 1)

    def walk(sub: Any, sub_path: tuple[str, ...], sub_pointer: str, sub_mode: Binds) -> Iterator[XJevSite]:
        return _sites(sub, sub_path, sub_pointer, sub_mode, False, root_doc, seen, depth + 1)

    detached: Binds = "none"
    properties = schema.get("properties")
    if isinstance(properties, Mapping):
        for name, sub in properties.items():
            yield from walk(sub, (*path, str(name)), f"{pointer}/properties/{_pointer_token(name)}", mode)
    items = schema.get("items")
    if isinstance(items, Mapping):
        yield from walk(items, (*path, ITEM), f"{pointer}/items", mode)
    elif isinstance(items, list):
        for i, sub in enumerate(items):
            yield from walk(sub, path, f"{pointer}/items/{i}", detached)
    for keyword in _UNION_KEYWORDS:
        branches = schema.get(keyword)
        for i, sub in enumerate(branches if isinstance(branches, list) else ()):
            yield from walk(sub, path, f"{pointer}/{keyword}/{i}", mode)
    for keyword in _DETACHED_SCHEMA:
        yield from walk(schema.get(keyword), path, f"{pointer}/{keyword}", detached)
    for keyword in (*_DETACHED_MAPS, *_DEFINITION_MAPS):
        if seen is not None and keyword in _DEFINITION_MAPS:
            continue  # reached through $ref
        entries = schema.get(keyword)
        inner: Binds = "definition" if keyword in _DEFINITION_MAPS and mode != "none" else detached
        for name, sub in entries.items() if isinstance(entries, Mapping) else ():
            yield from walk(sub, path, f"{pointer}/{keyword}/{_pointer_token(name)}", inner)
    for keyword in _DETACHED_LISTS:
        entries = schema.get(keyword)
        for i, sub in enumerate(entries if isinstance(entries, list) else ()):
            yield from walk(sub, path, f"{pointer}/{keyword}/{i}", detached)
    if seen is None:  # with follow_refs, reached through $ref like a definition
        unknown: Binds = "definition" if mode != "none" else detached
        for keyword, value in schema.items():
            if keyword not in _KNOWN_KEYWORDS:
                yield from _scan(value, path, f"{pointer}/{_pointer_token(keyword)}", unknown)


def _scan(node: Any, path: tuple[str, ...], pointer: str, binds: Binds) -> Iterator[XJevSite]:
    """Every ``x-jev`` below a key that is no JSON Schema keyword, whatever the nesting means."""
    if isinstance(node, Mapping):
        if XJEV in node:
            yield XJevSite(pointer, path, binds, node[XJEV])
        for key, value in node.items():
            if key != XJEV:
                yield from _scan(value, path, f"{pointer}/{_pointer_token(key)}", binds)
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _scan(value, path, f"{pointer}/{i}", binds)


BINDING_LOCATIONS = ("jevtools reads tool-level keys on the parameters root, and parameter keys on properties, a "
                     "schema-valued items and the anyOf/oneOf/allOf branches of a property")  # fmt: skip
"""Where ``x-jev`` binds (SPEC §3.2), quoted by the errors for an ``x-jev`` anywhere else."""


def xjev_problems(schema: Any, *, prefix: str = "parameters") -> list[str]:
    """What is wrong with the ``x-jev`` of a parameters schema, one message per site, in schema order: an ``x-jev``
    that is not an object or has a key that is not a string; unknown keys in a definition or a sub-schema that binds
    nothing; any ``x-jev`` in such a sub-schema, and any definition's ``x-jev`` that no ``$ref`` applies where
    ``x-jev`` binds, which would otherwise be stripped without effect (SPEC §3.2). Unknown keys at the root and on
    parameters are left to validation, which names the parameter."""
    problems: list[str] = []
    bound = {site.pointer for site in xjev_sites(schema, follow_refs=True) if site.binds in ("root", "param")}
    for site in xjev_sites(schema):
        where = prefix + site.pointer
        if not isinstance(site.value, Mapping):
            problems.append(f"x-jev at {where} must be an object of x-jev keys, not {_type_name(site.value)}")
            continue
        odd = [key for key in site.value if not isinstance(key, str)]
        if odd:
            problems.append(f"x-jev at {where} has non-string key(s) {odd!r:.80}")
            continue
        if site.binds in ("root", "param"):
            continue
        bad = sorted(set(site.value) - PARAM_KEYS - TOOL_KEYS)
        unknown = f": unknown key(s) {bad}, and it" if bad else ""
        if site.binds == "none":
            problems.append(f"x-jev at {where}{unknown} binds nothing ({BINDING_LOCATIONS})")
        elif site.pointer not in bound:
            problems.append(f"x-jev at {where}{unknown} binds nothing: no $ref uses this definition where x-jev "
                            f"binds ({BINDING_LOCATIONS})")  # fmt: skip
        elif bad:
            problems.append(f"x-jev at {where}: unknown key(s) {bad}")
    return problems


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    return {bool: "a boolean", str: "a string", list: "an array", int: "a number", float: "a number"}.get(
        type(value), type(value).__name__
    )


def collect_inline(schema: Any, path: tuple[str, ...] = (), *, prefix: str = "parameters") -> dict[str, dict[str, Any]]:
    """Inline ``x-jev`` of every property, keyed by path key (``to``, ``attendees[]``, ``payment.iban``).

    Union branches do not add a path segment; list items add ``[]``. Every site of one parameter (the property and
    its union branches, or the same property under several branches of a root union) is one layer: a key declared at
    two of them with different values is a :class:`CatalogError` naming both pointers. The root's own ``x-jev`` is not
    included, and neither are definitions or sub-schemas that bind no parameter (see :func:`xjev_problems`, which
    reports them); an ``x-jev`` that is not an object is a :class:`CatalogError`.
    """
    found: dict[str, dict[str, Any]] = {}
    origin: dict[tuple[str, str], str] = {}
    for site in xjev_sites(schema, path):
        if site.binds != "param":
            continue
        if not isinstance(site.value, Mapping):
            raise CatalogError(f"x-jev at {prefix}{site.pointer} must be an object of x-jev keys, not "
                               f"{_type_name(site.value)}")  # fmt: skip
        key = path_key(site.path)
        layer = found.setdefault(key, {})
        for name, value in site.value.items():
            if name in layer and layer[name] != value:
                raise CatalogError(f"x-jev key {name!r} of {key!r} declared with different values at "
                                   f"{prefix}{origin[key, name]} ({layer[name]!r:.60}) and {prefix}{site.pointer} "
                                   f"({value!r:.60}): declare each key once")  # fmt: skip
            layer.setdefault(name, value)
            origin.setdefault((key, name), site.pointer)
    return found


def _merge_layers(*layers: Mapping[str, Any] | None) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for layer in layers:
        merged.update(layer or {})
    return merged


def _merge_param_layers(*layers: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for layer in layers:
        for key, value in layer.items():
            merged[key] = {**merged.get(key, {}), **value}
    return merged


def _validate_xjev(
    raw: RawTool, tool_layer: dict[str, Any], param_layers: dict[str, dict[str, Any]]
) -> tuple[ToolXJev, dict[str, ParamXJev]]:
    try:
        tool_x = ToolXJev.model_validate(tool_layer)
    except ValidationError as exc:
        raise CatalogError(f"{raw.name}: invalid tool-level x-jev: {_first_error(exc)}") from exc
    params: dict[str, ParamXJev] = {}
    for key, value in param_layers.items():
        try:
            params[key] = ParamXJev.model_validate(value)
        except ValidationError as exc:
            raise CatalogError(f"{raw.name}.{key}: invalid x-jev: {_first_error(exc)}") from exc
    return tool_x, params


def _first_error(exc: ValidationError) -> str:
    error = exc.errors()[0]
    loc = ".".join(str(p) for p in error["loc"])
    return f"{loc}: {error['msg']}" if loc else error["msg"]


def _constraints(raw: RawTool, declared: list[str] | None, slot_names: set[str]) -> tuple[Constraint, ...]:
    parsed: list[Constraint] = []
    for expr in declared or ():
        try:
            constraint = parse(expr)
        except ConstraintError as exc:
            raise CatalogError(f"{raw.name}: {exc}") from exc
        unknown = constraint.slots - slot_names
        if unknown:
            raise CatalogError(f"{raw.name}: constraint {expr!r} refers to unknown parameter(s) {sorted(unknown)}")
        parsed.append(constraint)
    return tuple(parsed)


def _groups(
    raw: RawTool, declared: list[list[str]] | None, tier: Tier, slots: Sequence[SlotSpec]
) -> tuple[tuple[str, ...], ...]:
    names = {slot.name for slot in slots}
    if declared is not None:
        for group in declared:
            unknown = set(group) - names
            if unknown:
                raise CatalogError(f"{raw.name}: group {group} refers to unknown parameter(s) {sorted(unknown)}")
        return tuple(tuple(group) for group in declared)
    if tier is Tier.CRITICAL:
        identity = tuple(slot.name for slot in slots if slot.stakes == "identity")
        return (identity,) if identity else ()
    return ()


def compile_tool(
    raw: RawTool,
    *,
    tool_id: str,
    sidecar: Sidecar | None = None,
    sources: Sequence[Any] = (),
    all_names: Sequence[str] = (),
    budget: InlineBudget | None = None,
) -> ToolSpec:
    """Compile one :class:`RawTool` into a :class:`ToolSpec` (see the module docstring for the steps). ``budget``
    bounds what inlining ``$ref`` may copy together with the other compiles that share it (a catalog's tools). A
    malformed definition the steps trip over (a ``properties`` that is a list, a ``description`` that is a number)
    is a :class:`CatalogError` too, never the ``TypeError`` or ``AttributeError`` it raised inside them."""
    try:
        return _compile_tool(raw, tool_id=tool_id, sidecar=sidecar, sources=sources, all_names=all_names,
                             budget=budget)  # fmt: skip
    except CatalogError:
        raise
    except (TypeError, AttributeError, LookupError, ValueError) as exc:
        raise CatalogError(f"{raw.name}: malformed tool definition ({type(exc).__name__}: {exc})") from exc


def _compile_tool(
    raw: RawTool,
    *,
    tool_id: str,
    sidecar: Sidecar | None,
    sources: Sequence[Any],
    all_names: Sequence[str],
    budget: InlineBudget | None,
) -> ToolSpec:
    prefix = "inputSchema" if raw.origin == "mcp" else "parameters"
    try:
        check_nesting(raw.parameters)
        problems = xjev_problems(raw.parameters, prefix=prefix)
    except ValueError as exc:
        raise CatalogError(f"{raw.name}: {exc}") from exc
    if problems:
        raise CatalogError(f"{raw.name}: " + "; ".join(problems))
    try:
        inlined = inline_refs(raw.parameters, budget=budget)
        inline_params = collect_inline(inlined, prefix=prefix)
    except (KeyError, ValueError, CatalogError) as exc:
        raise CatalogError(f"{raw.name}: {exc}") from exc
    side_tool, side_params = sidecar.for_tool(raw.name, all_names=all_names) if sidecar else ({}, {})
    meta_tool = {k: v for k, v in raw.meta_xjev.items() if k != "properties"}
    meta_params = {str(k): dict(v) for k, v in (raw.meta_xjev.get("properties") or {}).items()}
    root_inline = inlined.get(XJEV) if isinstance(inlined.get(XJEV), Mapping) else {}
    # the parameters root, the function and the wrapper are one inline layer (DECISIONS "§3.2 x-jev locations")
    declared = [(raw.tool_xjev_where.get(k, "the tool's x-jev"), {k: v}) for k, v in raw.tool_xjev.items()]
    inline_tool, _ = merge_declared(raw.name, [(f"{prefix}['x-jev']", root_inline), *declared])
    tool_layer = _merge_layers(side_tool, meta_tool, inline_tool)
    if raw.markers_are_inline:
        param_layer = _merge_param_layers(inline_params, side_params, meta_params)
    else:
        param_layer = _merge_param_layers(side_params, meta_params, inline_params)
    tool_x, param_x = _validate_xjev(raw, tool_layer, param_layer)

    stripped = strip_xjev(inlined)
    slots = record_children(
        stripped, (), "", depth=1, xjevs=param_x, sources=sources, tool_name=raw.name,
        tool_description=raw.description,
    )  # fmt: skip
    known = {spec.key for slot in slots for spec in slot.walk()}
    unknown = sorted(set(param_x) - known)
    if unknown:
        raise CatalogError(f"{raw.name}: x-jev annotations for unknown parameter(s) {unknown}")

    tier, tier_reason = infer_tier(
        raw.name, risk=tool_x.risk, annotations=raw.annotations, slots=slots, sources=sources
    )
    # unknown risk is confirm-only, but its text keeps the external allow-lists (§3.3.2 rule 5)
    text_tier = Tier.EXTERNAL if tier_reason == FAIL_SAFE_REASON else None
    slots = tuple(with_channels(slot, tier, text_tier=text_tier) for slot in slots)
    hints = explicit_annotations(raw.annotations)
    idempotent = tool_x.idempotent
    if idempotent is None:
        idempotent = hints["idempotentHint"] if "idempotentHint" in hints else tier is Tier.READ
    return ToolSpec(
        name=raw.name,
        id=tool_id,
        title=raw.title,
        description=raw.description,
        intent=tool_x.intent or default_intent(raw.name, raw.description),
        noun=tool_x.noun or humanize(raw.name),
        render=tool_x.render,
        confirm_template=tool_x.confirm_template,
        confirm=tool_x.confirm or "auto",
        constraints=_constraints(raw, tool_x.constraints, {s.name for s in slots}),
        groups=_groups(raw, tool_x.groups, tier, slots),
        joint_max=tool_x.joint_max,
        idempotent=idempotent,
        speculate=tool_x.speculate or "auto",
        aliases=tuple(tool_x.aliases or ()),
        emits=tool_x.emits.declared() if tool_x.emits else None,
        tier=tier,
        tier_reason=tier_reason,
        slots=tuple(slots),
        parameters=strip_xjev(raw.parameters),
        output_schema=raw.output_schema,
        annotations=dict(raw.annotations),
        xjev=tool_x,
    )


def unregistered_note(source: str, registered: Iterable[str]) -> str:
    """``source 'contact' is not registered (did you mean 'contacts'?)``: the suggestion is the closest registered
    name (:func:`difflib.get_close_matches`), left out when none is close."""
    close = difflib.get_close_matches(source, sorted(registered), n=1)
    return f"source {source!r} is not registered" + (f" (did you mean {close[0]!r}?)" if close else "")


class Catalog:
    """An ordered set of compiled tools. Build with ``from_openai``/``from_mcp``/``from_callables``/
    ``from_pydantic``/``from_langchain``/``from_any``; rebuild against new sources with :meth:`with_sources`."""

    def __init__(
        self,
        raw_tools: Iterable[RawTool] = (),
        *,
        sidecar: SidecarLike = None,
        hints: SidecarLike = None,
        sources: Iterable[Any] = (),
        budget: InlineBudget | None = None,
    ) -> None:
        """``budget`` bounds what inlining ``$ref`` may copy for all the tools together (default: a fresh
        :class:`~jevtools.spec.schema.InlineBudget`); pass one to several catalogs to bound them together."""
        self.raw: tuple[RawTool, ...] = tuple(raw_tools)
        base = coerce_sidecar(sidecar)
        extra = coerce_sidecar(hints)
        self.sidecar: Sidecar | None = base.override(extra) if base is not None else extra
        self.sources: tuple[Any, ...] = tuple(sources)
        names = [raw.name for raw in self.raw]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            raise CatalogError(f"duplicate tool name(s): {duplicates}")
        ids = tool_ids(names)
        shared = budget if budget is not None else InlineBudget()
        self.tools: tuple[ToolSpec, ...] = tuple(
            compile_tool(raw, tool_id=tid, sidecar=self.sidecar, sources=self.sources, all_names=names, budget=shared)
            for raw, tid in zip(self.raw, ids, strict=True)
        )
        self._by_name = {t.name: t for t in self.tools}
        self._by_id = {t.id: t for t in self.tools}

    # -- constructors -------------------------------------------------------------------------------------------

    @classmethod
    def from_openai(
        cls, tools: Iterable[Mapping[str, Any]], *, sidecar: SidecarLike = None, hints: SidecarLike = None,
        sources: Iterable[Any] = (),
    ) -> Catalog:  # fmt: skip
        """From OpenAI function tools; ``strict`` is ignored."""
        return cls([raw_from_openai(t) for t in tools], sidecar=sidecar, hints=hints, sources=sources)

    @classmethod
    def from_mcp(
        cls, list_tools_result: Any, *, sidecar: SidecarLike = None, hints: SidecarLike = None,
        sources: Iterable[Any] = (),
    ) -> Catalog:  # fmt: skip
        """From an MCP ``tools/list`` result (JSON dict or ``mcp`` object) or a list of MCP tools."""
        return cls(
            [raw_from_mcp(t) for t in mcp_tools(list_tools_result)], sidecar=sidecar, hints=hints, sources=sources
        )

    @classmethod
    async def afrom_mcp_session(
        cls, session: Any, *, sidecar: SidecarLike = None, hints: SidecarLike = None, sources: Iterable[Any] = ()
    ) -> Catalog:
        """From a connected MCP client session (``await session.list_tools()``)."""
        result = await session.list_tools()
        return cls.from_mcp(result, sidecar=sidecar, hints=hints, sources=sources)

    @classmethod
    def from_callables(
        cls, fns: Iterable[Callable[..., Any]], *, sidecar: SidecarLike = None, hints: SidecarLike = None,
        sources: Iterable[Any] = (),
    ) -> Catalog:  # fmt: skip
        """From Python functions or ``@jt.tool`` objects (signature → JSON Schema; docstring → description)."""
        return cls([raw_from_callable(fn) for fn in fns], sidecar=sidecar, hints=hints, sources=sources)

    @classmethod
    def from_pydantic(
        cls, model: type[BaseModel], *, name: str | None = None, description: str | None = None,
        sidecar: SidecarLike = None, hints: SidecarLike = None, sources: Iterable[Any] = (),
    ) -> Catalog:  # fmt: skip
        """From one pydantic model describing a tool's arguments."""
        raw = raw_from_pydantic(model, name=name, description=description)
        return cls([raw], sidecar=sidecar, hints=hints, sources=sources)

    @classmethod
    def from_langchain(
        cls, tools: Iterable[Any], *, sidecar: SidecarLike = None, hints: SidecarLike = None,
        sources: Iterable[Any] = (),
    ) -> Catalog:  # fmt: skip
        """From LangChain tools via ``convert_to_openai_tool`` (needs the ``langchain`` extra)."""
        try:
            from langchain_core.utils.function_calling import (  # type: ignore[import-not-found, unused-ignore]
                convert_to_openai_tool,
            )
        except ModuleNotFoundError as exc:
            raise CatalogError(
                "Catalog.from_langchain needs langchain-core: pip install 'jevtools[langchain]'"
            ) from exc
        raws = []
        for t in tools:
            raw = raw_from_openai(convert_to_openai_tool(t))
            raw.definition = t
            raws.append(raw)
        return cls(raws, sidecar=sidecar, hints=hints, sources=sources)

    @classmethod
    def from_any(
        cls, tools: Catalog | Iterable[ToolLike], *, sidecar: SidecarLike = None, hints: SidecarLike = None,
        sources: Iterable[Any] = (),
    ) -> Catalog:  # fmt: skip
        """From a mixed sequence (OpenAI dicts, MCP dicts, callables, ``@jt.tool`` objects, pydantic models) or a
        catalog (rebuilt with the given sidecar/hints/sources when any is given)."""
        if isinstance(tools, Catalog):
            if sidecar is None and hints is None and not sources:
                return tools
            return tools.rebuild(sidecar=sidecar, hints=hints, sources=sources or tools.sources)
        return cls([to_raw(t) for t in tools], sidecar=sidecar, hints=hints, sources=sources)

    def rebuild(
        self, *, sidecar: SidecarLike = None, hints: SidecarLike = None, sources: Iterable[Any] | None = None
    ) -> Catalog:
        """Recompile the same raw tools with an extra sidecar/hints layer and/or other sources."""
        combined = self.sidecar.override(coerce_sidecar(sidecar)) if self.sidecar else coerce_sidecar(sidecar)
        return Catalog(self.raw, sidecar=combined, hints=hints, sources=self.sources if sources is None else sources)

    def with_sources(self, sources: Iterable[Any]) -> Catalog:
        """Recompile against the registered sources of a context (sources drive ref inference and the invitee rule)."""
        return self.rebuild(sources=sources)

    # -- access -------------------------------------------------------------------------------------------------

    def __iter__(self) -> Iterator[ToolSpec]:
        return iter(self.tools)

    def __len__(self) -> int:
        return len(self.tools)

    def __contains__(self, name: object) -> bool:
        return name in self._by_name

    def __getitem__(self, name: str) -> ToolSpec:
        return self.get(name)

    def get(self, name: str) -> ToolSpec:
        """The tool named ``name`` (:class:`~jevtools.errors.UnknownToolError`, a ``KeyError``, if absent: its
        message gives the name's length and the closest catalog name, never the name itself)."""
        try:
            return self._by_name[name]
        except KeyError:
            message, suggestion = unknown_name("unknown tool", name, self._by_name)
            raise UnknownToolError(message, suggestion=suggestion) from None

    def by_id(self, tool_id: str) -> ToolSpec:
        """The tool whose sanitized id is ``tool_id``."""
        return self._by_id[tool_id]

    @property
    def names(self) -> tuple[str, ...]:
        """Tool names in catalog order."""
        return tuple(t.name for t in self.tools)

    def to_openai(self) -> list[dict[str, Any]]:
        """OpenAI function tools with ``x-jev`` stripped (safe to forward to any provider)."""
        return [
            {"type": "function", "function": {"name": t.name, "description": t.description, "parameters": t.parameters}}
            for t in self.tools
        ]

    def to_doc(self) -> list[dict[str, Any]]:
        """The Catalog document hashed into ``catalog_sha256``: declarations plus the compiled tier and slots."""
        return [
            {
                "name": t.name,
                "id": t.id,
                "description": t.description,
                "tier": t.tier.value,
                "xjev": t.xjev.declared(),
                "parameters": t.parameters,
                "slots": [
                    {
                        "key": spec.key,
                        "kind": spec.kind,
                        "stakes": spec.stakes,
                        "source": spec.source,
                        "channels": [c.value for c in spec.channels],
                        "xjev": spec.xjev.declared(),
                    }
                    for spec in t.walk()
                ],
            }
            for t in self.tools
        ]

    def unregistered_sources(self, registered: Iterable[str]) -> list[tuple[str, str, str]]:
        """``(tool, slot key, source name)`` of every source a slot *declares* (``x-jev.source``, inline, in
        ``_meta``, a sidecar or hints) that is not among ``registered``, once per tool and source name (a list
        slot's items inherit its source). Tag-matched sources are left out: they were matched against the sources
        the catalog was compiled with, and a request whose Context lacks one is not checked (custom or stub resolvers
        may supply that slot's candidates without the source)."""
        names = set(registered)
        out: list[tuple[str, str, str]] = []
        for tool in self.tools:
            seen: set[str] = set()
            for slot in tool.walk():
                if slot.xjev.source is None:
                    continue
                for name in slot.source_names:
                    if name not in names and name not in seen:
                        seen.add(name)
                        out.append((tool.name, slot.key, name))
        return out

    def check_sources(self, registered: Iterable[str]) -> None:
        """Raise :class:`~jevtools.errors.CatalogError` when a slot declares a source that is not registered: the
        slot would stay a ``ref`` with an empty pool, and every request would end in a clarify that names no cause.
        The message names each tool, slot and source, with the closest registered name as a suggestion."""
        names = sorted(set(registered))
        missing = self.unregistered_sources(names)
        if not missing:
            return
        parts = [f"{tool}.{key}: x-jev.{unregistered_note(source, names)}" for tool, key, source in missing]
        known = ", ".join(repr(n) for n in names) or "none"
        raise CatalogError("; ".join(parts) + f"; registered sources: {known}")

    @property
    def sha256(self) -> str:
        """``catalog_sha256``."""
        return sha256_of(self.to_doc())

    def __repr__(self) -> str:
        return f"Catalog({list(self.names)!r})"


def to_raw(tool: Any) -> RawTool:
    """Normalize one tool-like object (see :data:`ToolLike`). A parameters schema nested deeper than
    :data:`~jevtools.spec.schema.MAX_SCHEMA_DEPTH` levels is a :class:`CatalogError`, and so is a malformed definition
    that the normalizers trip over (``TypeError``, ``AttributeError``…)."""
    try:
        raw = _to_raw(tool)
    except CatalogError:
        raise
    except (TypeError, AttributeError, LookupError, ValueError) as exc:
        raise CatalogError(f"cannot load {type(tool).__name__} {tool!r:.80} as a tool ({type(exc).__name__}: "
                           f"{exc})") from exc  # fmt: skip
    try:
        check_nesting(raw.parameters)
    except ValueError as exc:
        raise CatalogError(f"{raw.name}: {exc}") from exc
    return raw


def _to_raw(tool: Any) -> RawTool:
    if isinstance(tool, RawTool):
        return tool
    if isinstance(tool, Mapping):
        if "inputSchema" in tool:
            return raw_from_mcp(tool)
        return raw_from_openai(tool)
    if inspect.isclass(tool) and issubclass(tool, BaseModel):
        return raw_from_pydantic(tool)
    if callable(tool):
        return raw_from_callable(tool)
    if hasattr(tool, "inputSchema"):
        return raw_from_mcp(tool)
    raise CatalogError(f"cannot turn {type(tool).__name__} into a tool")


__all__ = [
    "BINDING_LOCATIONS",
    "Catalog",
    "SidecarLike",
    "ToolLike",
    "XJevSite",
    "collect_inline",
    "compile_tool",
    "strip_xjev",
    "to_raw",
    "unregistered_note",
    "xjev_problems",
    "xjev_sites",
]
