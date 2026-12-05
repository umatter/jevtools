"""Normalize any tool source into :class:`RawTool` (spec §7.1) before compilation.

Sources: OpenAI function tools, MCP ``tools/list`` entries (plain JSON, no ``mcp`` dependency), Python callables
(signature → JSON Schema through pydantic) and pydantic models.
"""

from __future__ import annotations

import inspect
import re
import typing
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Annotated, Any

from pydantic import BaseModel, Field, create_model
from pydantic.fields import FieldInfo

from jevtools.errors import CatalogError
from jevtools.templates import humanize

XJEV = "x-jev"

SKIPPED_PARAMS = frozenset({"self", "cls", "idempotency_key"})
"""Callable parameters that are never slots (``idempotency_key`` is passed by the executor, §6.5)."""


@dataclass
class RawTool:
    """A tool definition before ``x-jev`` merging and inference.

    ``parameters`` may contain inline ``x-jev`` on its root, properties, items and union branches (anywhere else is
    an error at compilation). ``tool_xjev`` holds inline tool-level keys (``function["x-jev"]`` merged with the
    wrapper's ``tool["x-jev"]``, or ``@jt.tool(**keys)``); compilation merges the parameters root's ``x-jev`` into the
    same layer, and a key declared there with a different value is an error. ``tool_xjev_where`` names where each of
    those keys was declared, for that error. ``meta_xjev`` is the MCP ``_meta["x-jev"]`` (tool keys plus
    ``properties``). ``markers_are_inline`` marks property ``x-jev`` that came from ``Annotated`` markers, which rank
    below sidecars (§3.2 precedence).
    """

    name: str
    description: str = ""
    parameters: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})
    title: str | None = None
    output_schema: dict[str, Any] | None = None
    annotations: dict[str, Any] = field(default_factory=dict)
    tool_xjev: dict[str, Any] = field(default_factory=dict)
    meta_xjev: dict[str, Any] = field(default_factory=dict)
    tool_xjev_where: dict[str, str] = field(default_factory=dict)
    """Where each ``tool_xjev`` key was declared (``function['x-jev']``…); a key not listed reads as ``the tool's
    x-jev``."""
    markers_are_inline: bool = False
    origin: str = "openai"
    """``openai`` | ``mcp`` | ``callable`` | ``pydantic``."""
    definition: Any = None
    """The original object (dict, callable or model) for adapters and re-compilation."""


def _object_schema(schema: Any, where: str) -> dict[str, Any]:
    if schema is None:
        return {"type": "object", "properties": {}}
    if not isinstance(schema, Mapping):
        raise CatalogError(f"{where}: parameters must be a JSON Schema object")
    return dict(schema)


def _text(value: Any, name: str, where: str) -> str | None:
    """A tool's ``description`` or ``title``: a string, or ``None`` when absent or ``null``; anything else is a
    :class:`CatalogError` (it used to crash compilation with ``AttributeError`` or pydantic's ``ValidationError``)."""
    if value is None or isinstance(value, str):
        return value
    raise CatalogError(f"{name}: {where} must be a string, not {type(value).__name__}: {value!r:.80}")


def _mentions_xjev(value: Any) -> bool:
    """Whether ``x-jev`` appears anywhere in ``value``: as a key, in a key or in a string (iterative)."""
    stack = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            if XJEV in node:
                return True
        elif isinstance(node, Mapping):
            if any(isinstance(key, str) and XJEV in key for key in node):
                return True
            stack.extend(node.values())
        elif isinstance(node, (list, tuple)):
            stack.extend(node)
    return False


def _xjev_object(holder: Mapping[str, Any], name: str, where: str) -> dict[str, Any]:
    """``holder["x-jev"]`` as a dict (``{}`` when absent); anything but an object with string keys is a
    :class:`CatalogError`."""
    if XJEV not in holder:
        return {}
    value = holder[XJEV]
    if not isinstance(value, Mapping):
        kind = type(value).__name__
        raise CatalogError(f"{name}: {where} must be an object of x-jev keys, not {kind}: {value!r:.80}")
    odd = [k for k in value if not isinstance(k, str)]
    if odd:
        raise CatalogError(f"{name}: {where} has non-string key(s) {odd!r:.80}")
    return dict(value)


def merge_declared(name: str, layers: Sequence[tuple[str, Mapping[str, Any]]]) -> tuple[dict[str, Any], dict[str, str]]:
    """One ``x-jev`` layer declared in several places, as ``(merged keys, where each key was declared)``.

    A key declared in two places with different values is a :class:`CatalogError` naming the key and both places;
    the same value declared twice is accepted (DECISIONS "§3.2 x-jev locations").
    """
    merged: dict[str, Any] = {}
    where: dict[str, str] = {}
    for place, layer in layers:
        for key, value in layer.items():
            if key in merged and merged[key] != value:
                first, second = f"{where[key]} ({merged[key]!r:.60})", f"{place} ({value!r:.60})"
                raise CatalogError(f"{name}: x-jev key {key!r} declared with different values in {first} and "
                                   f"{second}: declare each key once")  # fmt: skip
            merged.setdefault(key, value)
            where.setdefault(key, place)
    return merged, where


def raw_from_openai(tool: Mapping[str, Any]) -> RawTool:
    """An OpenAI function tool ``{"type": "function", "function": {name, description, parameters, …}}``.

    The bare ``function`` object is accepted too; ``strict`` is ignored. Tool-level ``x-jev`` may sit on the function
    (``function["x-jev"]``) or on the wrapper (``tool["x-jev"]``): both are the inline layer and are merged, and a key
    declared in both with different values is a :class:`CatalogError` (DECISIONS "§3.2 x-jev locations").
    """
    function = tool.get("function", tool) if isinstance(tool, Mapping) else None
    if not isinstance(function, Mapping) or not isinstance(function.get("name"), str):
        raise CatalogError(f"not an OpenAI function tool: {tool!r:.200}")
    name = function["name"]
    own = _xjev_object(function, name, "function['x-jev']")
    wrapper = _xjev_object(tool, name, "tool['x-jev']") if function is not tool else {}
    tool_xjev, where = merge_declared(name, [("function['x-jev']", own), ("tool['x-jev']", wrapper)])
    return RawTool(
        name=name,
        description=_text(function.get("description"), name, "description") or "",
        parameters=_object_schema(function.get("parameters"), name),
        tool_xjev=tool_xjev,
        tool_xjev_where=where,
        origin="openai",
        definition=tool,
    )


def _dump(obj: Any) -> Any:
    dump = getattr(obj, "model_dump", None)
    return dump(by_alias=True, exclude_none=True) if callable(dump) else obj


def raw_from_mcp(tool: Any) -> RawTool:
    """An MCP ``Tool`` (dict or pydantic object): ``name, title, description, inputSchema, outputSchema,
    annotations, _meta``. Only explicitly present annotation hints are kept (§3.3.2)."""
    data = _dump(tool)
    if not isinstance(data, Mapping) or not isinstance(data.get("name"), str):
        raise CatalogError(f"not an MCP tool: {tool!r:.200}")
    name = data["name"]
    if XJEV in data:
        raise CatalogError(f"{name}: an MCP tool declares x-jev in _meta['x-jev'], not beside its name")
    declared = data.get("annotations")
    if declared is not None and not isinstance(declared, Mapping):
        raise CatalogError(f"{name}: annotations must be an object, not {type(declared).__name__}: {declared!r:.80}")
    annotations = {k: v for k, v in (declared or {}).items() if v is not None}
    title = _text(data.get("title"), name, "title") or _text(annotations.get("title"), name, "annotations.title")
    return RawTool(
        name=data["name"],
        description=_text(data.get("description"), name, "description") or "",
        parameters=_object_schema(data.get("inputSchema"), data["name"]),
        title=title,
        output_schema=data.get("outputSchema"),
        annotations=annotations,
        meta_xjev=_mcp_meta_xjev(data, name),
        origin="mcp",
        definition=tool,
    )


def _meta_layer(
    data: Mapping[str, Any], name: str, key: str
) -> tuple[dict[str, Any], dict[str, dict[str, Any]] | None]:
    """``(tool keys, {parameter: keys} or None when undeclared)`` of ``data[key]["x-jev"]``. A ``null`` ``_meta`` is
    MCP's "absent"; any other value that is not an object is a :class:`CatalogError`, falsy ones included, and so is
    an ``x-jev`` in it, or a ``properties`` entry, that is not an object. ``meta`` is no MCP field: one that is not an
    object is ignored, unless ``x-jev`` appears anywhere in it (a key, or a string such as serialized JSON), which is
    a :class:`CatalogError` too: a declaration is never dropped silently (DECISIONS "§3.2 x-jev locations")."""
    meta = data.get(key)
    if meta is None:
        return {}, None
    if key == "meta" and not isinstance(meta, Mapping):
        if _mentions_xjev(meta):
            raise CatalogError(f"{name}: meta mentions x-jev but is not an object ({type(meta).__name__}: "
                               f"{meta!r:.80}): declare x-jev in an object, _meta['x-jev']")  # fmt: skip
        return {}, None
    if not isinstance(meta, Mapping):
        raise CatalogError(f"{name}: {key} must be an object, not {type(meta).__name__}: {meta!r:.80}")
    xjev = _xjev_object(meta, name, f"{key}['x-jev']")
    if "properties" not in xjev:
        return xjev, None
    properties = xjev.pop("properties")
    if not isinstance(properties, Mapping):
        raise CatalogError(f"{name}: {key}['x-jev']['properties'] must be an object keyed by parameter, not "
                           f"{type(properties).__name__}")  # fmt: skip
    params = {str(p): _xjev_object({XJEV: v}, name, f"{key}['x-jev']['properties'][{str(p)!r}]")
              for p, v in properties.items()}  # fmt: skip
    return xjev, params


def _mcp_meta_xjev(data: Mapping[str, Any], name: str) -> dict[str, Any]:
    """The MCP ``_meta["x-jev"]`` layer. ``_meta`` and ``meta`` (what a client that dumps without the alias sends) are
    one layer: both are read and merged key by key (per parameter for ``properties``), and a key declared in both with
    different values is a :class:`CatalogError` (DECISIONS "§3.2 x-jev locations")."""
    layers = {key: _meta_layer(data, name, key) for key in ("_meta", "meta")}
    merged, _ = merge_declared(name, [(f"{key}['x-jev']", tool_keys) for key, (tool_keys, _) in layers.items()])
    declared = {key: params for key, (_, params) in layers.items() if params is not None}
    if not declared:
        return merged
    properties: dict[str, Any] = {}
    for param in dict.fromkeys(p for params in declared.values() for p in params):
        places = [(f"{key}['x-jev']['properties'][{param!r}]", params[param]) for key, params in declared.items()
                  if param in params]  # fmt: skip
        properties[param] = merge_declared(name, places)[0]
    return {**merged, "properties": properties}


def mcp_tools(list_tools_result: Any) -> list[Any]:
    """The tool entries of a ``tools/list`` result (dict, pydantic object or plain list)."""
    data = _dump(list_tools_result)
    if isinstance(data, Mapping):
        data = data.get("tools", [])
    if not isinstance(data, list):
        raise CatalogError("expected a tools/list result or a list of MCP tools")
    return data


# --------------------------------------------------------------------------------------------------------------------
# Python callables and pydantic models
# --------------------------------------------------------------------------------------------------------------------

_SECTION = re.compile(r"^\s*(Args|Arguments|Parameters|Params)\s*:\s*$")
_GOOGLE_PARAM = re.compile(r"^(\s+)(\*{0,2}\w+)\s*(\([^)]*\))?\s*:\s*(.*)$")
_SPHINX_PARAM = re.compile(r"^\s*:param\s+(?:[\w\[\], ]+\s+)?(\w+)\s*:\s*(.*)$")


def parse_docstring(doc: str) -> tuple[str, dict[str, str]]:
    """``(first line, {param: description})`` from a Google- or Sphinx-style docstring."""
    lines = doc.splitlines()
    summary = next((line.strip() for line in lines if line.strip()), "")
    params: dict[str, str] = {}
    in_args, indent, current = False, None, None
    for line in lines:
        sphinx = _SPHINX_PARAM.match(line)
        if sphinx:
            params[sphinx.group(1)] = sphinx.group(2).strip()
            continue
        if _SECTION.match(line):
            in_args, indent, current = True, None, None
            continue
        if not in_args:
            continue
        if line.strip() and not line[:1].isspace():
            in_args = False
            continue
        match = _GOOGLE_PARAM.match(line)
        if match and (indent is None or len(match.group(1)) <= indent):
            indent, current = len(match.group(1)), match.group(2).lstrip("*")
            params[current] = match.group(4).strip()
        elif current and line.strip():
            params[current] = (params[current] + " " + line.strip()).strip()
    return summary, params


def _has_description(annotation: Any) -> bool:
    if typing.get_origin(annotation) is not Annotated:
        return False
    return any(isinstance(m, FieldInfo) and m.description for m in typing.get_args(annotation)[1:])


def _auto_title(name: str) -> str:
    return name.replace("_", " ").title()


def _drop_auto_titles(schema: dict[str, Any], aliases: Mapping[str, str] | None = None) -> dict[str, Any]:
    schema.pop("title", None)
    for name, prop in (schema.get("properties") or {}).items():
        if isinstance(prop, dict):
            internal = (aliases or {}).get(name, name)
            if prop.get("title") in (_auto_title(name), _auto_title(internal)):
                prop.pop("title")
    return schema


def callable_schema(fn: Callable[..., Any]) -> tuple[dict[str, Any], str]:
    """JSON Schema of a callable's parameters (``Annotated`` markers included) and its docstring summary."""
    signature = inspect.signature(fn)
    try:
        hints = typing.get_type_hints(fn, include_extras=True)
    except Exception as exc:  # unresolved forward references
        raise CatalogError(f"{getattr(fn, '__name__', fn)}: cannot resolve type hints: {exc}") from exc
    summary, docs = parse_docstring(inspect.getdoc(fn) or "")
    fields: dict[str, Any] = {}
    aliases: dict[str, str] = {}
    for i, param in enumerate(signature.parameters.values()):
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD) or param.name in SKIPPED_PARAMS:
            continue
        annotation = hints.get(param.name, Any)
        if param.name in docs and not _has_description(annotation):
            annotation = Annotated[annotation, Field(description=docs[param.name])]
        internal = f"p{i}"
        aliases[param.name] = internal
        default = ... if param.default is param.empty else param.default
        fields[internal] = (Annotated[annotation, Field(alias=param.name)], default)
    model = create_model(f"{getattr(fn, '__name__', 'tool')}_parameters", **fields)
    return _drop_auto_titles(model.model_json_schema(by_alias=True), aliases), summary


def raw_from_callable(
    fn: Callable[..., Any],
    *,
    name: str | None = None,
    description: str | None = None,
    xjev: Mapping[str, Any] | None = None,
) -> RawTool:
    """A Python function (or a ``@jt.tool`` object, which provides its own ``raw_tool()``)."""
    to_raw = getattr(fn, "raw_tool", None)
    if callable(to_raw) and name is None and description is None and xjev is None:
        return to_raw()  # type: ignore[no-any-return]
    parameters, summary = callable_schema(fn)
    return RawTool(
        name=name or str(getattr(fn, "__name__", "tool")),
        description=description if description is not None else summary,
        parameters=parameters,
        tool_xjev=dict(xjev or {}),
        markers_are_inline=True,
        origin="callable",
        definition=fn,
    )


def _snake(name: str) -> str:
    return "_".join(humanize(name).split())


def raw_from_pydantic(model: type[BaseModel], *, name: str | None = None, description: str | None = None) -> RawTool:
    """A pydantic model as a tool's arguments: ``model_json_schema()``; ``json_schema_extra={"x-jev": …}`` is honoured
    (model-level keys are tool-level)."""
    schema = model.model_json_schema()
    doc = inspect.getdoc(model) or ""
    if doc == inspect.getdoc(BaseModel):
        doc = ""
    summary = parse_docstring(doc)[0]
    root_xjev = _xjev_object(schema, name or model.__name__, "the model's x-jev (json_schema_extra)")
    schema.pop(XJEV, None)
    schema.pop("description", None)
    return RawTool(
        name=name or _snake(model.__name__),
        description=description if description is not None else summary,
        parameters=_drop_auto_titles(schema),
        tool_xjev=dict(root_xjev),
        origin="pydantic",
        definition=model,
    )


__all__ = [
    "SKIPPED_PARAMS",
    "RawTool",
    "callable_schema",
    "mcp_tools",
    "merge_declared",
    "parse_docstring",
    "raw_from_callable",
    "raw_from_mcp",
    "raw_from_openai",
    "raw_from_pydantic",
]
