"""Where ``x-jev`` may live, and that no declaration is dropped silently (SPEC §3.2; DECISIONS "§3.2 x-jev locations").

- the wrapper's ``tool["x-jev"]`` and ``function["x-jev"]`` are one layer: merged, a key declared in both with
  different values is an error;
- an ``x-jev`` that is not an object is a ``CatalogError`` naming its location, wherever it sits;
- ``x-jev`` in a sub-schema that binds no parameter (``additionalProperties``, ``patternProperties``, ``prefixItems``,
  tuple ``items``, ``not``, ``if``/``then``/``else``, ``dependentSchemas``, ``contains``, ``propertyNames``,
  ``unevaluated*``, …) is an error, and an unknown key there is named by the catalog and by ``jevtools lint``;
  ``$defs``/``definitions`` apply through ``$ref`` and are validated where they sit.
"""

from __future__ import annotations

from typing import Any

import pytest

import jevtools as jt
from jevtools.errors import CatalogError
from jevtools.policy import Tier
from jevtools.spec.catalog import Catalog, collect_inline, strip_xjev, xjev_sites

_STR = {"type": "string", "description": "A value"}


def _tool(parameters: dict[str, Any] | None = None, *, name: str = "update_note", function_xjev: Any = None,
          wrapper_xjev: Any = None) -> dict[str, Any]:  # fmt: skip
    function: dict[str, Any] = {
        "name": name,
        "description": "Update a note.",
        "parameters": parameters or {"type": "object", "properties": {"p": dict(_STR)}},
    }
    if function_xjev is not None:
        function["x-jev"] = function_xjev
    tool: dict[str, Any] = {"type": "function", "function": function}
    if wrapper_xjev is not None:
        tool["x-jev"] = wrapper_xjev
    return tool


# --------------------------------------------------------------------------------------------------------------------
# The wrapper's x-jev beside the function's
# --------------------------------------------------------------------------------------------------------------------


def test_wrapper_and_function_x_jev_are_merged() -> None:
    tool = _tool(function_xjev={"intent": "edit the note"}, wrapper_xjev={"risk": "critical", "noun": "note"})
    spec = Catalog.from_openai([tool])["update_note"]
    assert spec.tier is Tier.CRITICAL and spec.tier_reason == "x-jev.risk"
    assert spec.intent == "edit the note" and spec.noun == "note"


def test_wrapper_x_jev_alone_is_honoured() -> None:
    spec = Catalog.from_openai([_tool(wrapper_xjev={"risk": "read"})])["update_note"]
    assert spec.tier is Tier.READ and spec.tier_reason == "x-jev.risk"


def test_an_unknown_wrapper_key_beside_function_x_jev_is_an_error() -> None:
    tool = _tool(function_xjev={"intent": "do it"}, wrapper_xjev={"risk": "critical", "bogusx": 1})
    with pytest.raises(CatalogError, match="bogusx"):
        Catalog.from_openai([tool])
    report = jt.lint([tool])
    assert not report.ok and any("bogusx" in f.message for f in report.findings if f.status == "ERROR")


def test_conflicting_wrapper_and_function_values_are_an_error() -> None:
    tool = _tool(function_xjev={"risk": "write"}, wrapper_xjev={"risk": "critical"})
    with pytest.raises(CatalogError, match=r"risk.*tool\['x-jev'\].*function\['x-jev'\]"):
        Catalog.from_openai([tool])
    report = jt.lint([tool])  # lint reports it instead of raising
    assert not report.ok and any("risk" in f.message for f in report.findings if f.status == "ERROR")
    same = _tool(function_xjev={"risk": "critical"}, wrapper_xjev={"risk": "critical"})
    assert Catalog.from_openai([same])["update_note"].tier is Tier.CRITICAL  # the same value twice is no conflict


# --------------------------------------------------------------------------------------------------------------------
# x-jev that is not an object
# --------------------------------------------------------------------------------------------------------------------

NON_OBJECTS = ["contacts", ["source"], [], "", 0, True, None]


@pytest.mark.parametrize("value", NON_OBJECTS)
@pytest.mark.parametrize(
    ("where", "build"),
    [
        ("function['x-jev']", lambda v: _tool(function_xjev=v) if v is not None else _null_function_xjev()),
        ("tool['x-jev']", lambda v: {**_tool(), "x-jev": v}),
        ("parameters", lambda v: _tool({"type": "object", "x-jev": v, "properties": {"p": dict(_STR)}})),
        ("parameters/properties/p", lambda v: _tool({"type": "object", "properties": {"p": {**_STR, "x-jev": v}}})),
        (
            "parameters/properties/l/items",
            lambda v: _tool({"type": "object", "properties": {"l": {"type": "array", "items": {**_STR, "x-jev": v}}}}),
        ),  # fmt: skip
        (
            "parameters/properties/u/anyOf/0",
            lambda v: _tool(
                {"type": "object", "properties": {"u": {"anyOf": [{**_STR, "x-jev": v}, {"type": "null"}]}}}
            ),
        ),  # fmt: skip
        (
            "parameters/$defs/D",
            lambda v: _tool(
                {"type": "object", "properties": {"d": {"$ref": "#/$defs/D"}}, "$defs": {"D": {**_STR, "x-jev": v}}}
            ),
        ),  # fmt: skip
    ],
)
def test_a_non_object_x_jev_is_an_error_naming_its_location(where: str, build: Any, value: Any) -> None:
    tool = build(value)
    with pytest.raises(CatalogError, match="must be an object") as caught:
        Catalog.from_openai([tool])
    assert where in str(caught.value)
    report = jt.lint([tool])  # lint reports, never raises
    assert not report.ok and any(where in f.message for f in report.findings if f.status == "ERROR"), report.render()


def _null_function_xjev() -> dict[str, Any]:
    tool = _tool()
    tool["function"]["x-jev"] = None
    return tool


@pytest.mark.parametrize(
    ("meta", "where"),
    [
        ("bad", "_meta"),
        ({"x-jev": "read"}, "_meta['x-jev']"),
        ({"x-jev": {"properties": "p"}}, "_meta['x-jev']['properties']"),
        ({"x-jev": {"properties": {"p": "contacts"}}}, "_meta['x-jev']['properties']['p']"),
    ],
)
def test_a_non_object_mcp_meta_x_jev_is_an_error(meta: Any, where: str) -> None:
    tool = {"name": "update_note", "inputSchema": {"type": "object", "properties": {"p": dict(_STR)}}, "_meta": meta}
    with pytest.raises(CatalogError, match="must be an object") as caught:
        Catalog.from_mcp([tool])
    assert where in str(caught.value)


def test_x_jev_beside_an_mcp_tool_is_an_error() -> None:
    tool = {"name": "update_note", "inputSchema": {"type": "object", "properties": {}}, "x-jev": {"risk": "read"}}
    with pytest.raises(CatalogError, match=r"_meta\['x-jev'\]"):
        Catalog.from_mcp([tool])


def test_a_non_object_pydantic_x_jev_is_an_error() -> None:
    from pydantic import BaseModel, ConfigDict

    class Args(BaseModel):
        model_config = ConfigDict(json_schema_extra={"x-jev": "critical"})
        note: str

    with pytest.raises(CatalogError, match="must be an object"):
        Catalog.from_pydantic(Args)


# --------------------------------------------------------------------------------------------------------------------
# Every sub-schema location
# --------------------------------------------------------------------------------------------------------------------


def _holder(where: str, sub: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """A property ``meta`` whose ``where`` keyword holds ``sub``, and the pointer of ``sub``."""
    base = "parameters/properties/meta"
    return {
        "additionalProperties": ({"type": "object", "additionalProperties": sub}, f"{base}/additionalProperties"),
        "patternProperties": ({"type": "object", "patternProperties": {"^x": sub}}, f"{base}/patternProperties/^x"),
        "prefixItems": ({"type": "array", "prefixItems": [sub]}, f"{base}/prefixItems/0"),
        "items_list": ({"type": "array", "items": [sub]}, f"{base}/items/0"),
        "additionalItems": ({"type": "array", "items": [_STR], "additionalItems": sub}, f"{base}/additionalItems"),
        "contains": ({"type": "array", "items": _STR, "contains": sub}, f"{base}/contains"),
        "not": ({"type": "string", "not": sub}, f"{base}/not"),
        "if": ({"type": "string", "if": sub}, f"{base}/if"),
        "then": ({"type": "string", "then": sub}, f"{base}/then"),
        "else": ({"type": "string", "else": sub}, f"{base}/else"),
        "dependentSchemas": ({"type": "object", "dependentSchemas": {"a": sub}}, f"{base}/dependentSchemas/a"),
        "dependencies": ({"type": "object", "dependencies": {"a": sub, "b": ["a"]}}, f"{base}/dependencies/a"),
        "propertyNames": ({"type": "object", "propertyNames": sub}, f"{base}/propertyNames"),
        "unevaluatedProperties": (
            {"type": "object", "unevaluatedProperties": sub},
            f"{base}/unevaluatedProperties",
        ),  # fmt: skip
        "unevaluatedItems": ({"type": "array", "unevaluatedItems": sub}, f"{base}/unevaluatedItems"),
        "contentSchema": ({"type": "string", "contentSchema": sub}, f"{base}/contentSchema"),
        "nested": (
            {"type": "object", "additionalProperties": {"type": "object", "properties": {"q": sub}}},
            f"{base}/additionalProperties/properties/q",
        ),  # fmt: skip
    }[where]


SUBSCHEMA_LOCATIONS = ("additionalProperties", "patternProperties", "prefixItems", "items_list", "additionalItems",
                       "contains", "not", "if", "then", "else", "dependentSchemas", "dependencies", "propertyNames",
                       "unevaluatedProperties", "unevaluatedItems", "contentSchema", "nested")  # fmt: skip


@pytest.mark.parametrize("where", SUBSCHEMA_LOCATIONS)
def test_an_unknown_key_in_a_sub_schema_is_named(where: str) -> None:
    holder, pointer = _holder(where, {"type": "string", "x-jev": {"sourcex": "contacts"}})
    tool = _tool({"type": "object", "properties": {"meta": holder}})
    with pytest.raises(CatalogError, match="sourcex") as caught:
        Catalog.from_openai([tool])
    assert pointer in str(caught.value)
    report = jt.lint([tool])
    errors = [f for f in report.findings if f.status == "ERROR"]
    assert not report.ok and any("sourcex" in f.message for f in errors), report.render()
    assert "x-jev" not in str(strip_xjev(tool))


@pytest.mark.parametrize("where", SUBSCHEMA_LOCATIONS)
def test_a_valid_key_where_no_parameter_binds_is_an_error(where: str) -> None:
    holder, pointer = _holder(where, {"type": "string", "x-jev": {"source": "contacts"}})
    tool = _tool({"type": "object", "properties": {"meta": holder}})
    with pytest.raises(CatalogError, match="binds no parameter") as caught:
        Catalog.from_openai([tool])
    assert pointer in str(caught.value)
    assert not jt.lint([tool]).ok


def test_x_jev_on_a_root_union_branch_binds_nothing() -> None:
    tool = _tool({"anyOf": [{"type": "object", "properties": {"p": _STR}, "x-jev": {"risk": "read"}}]})
    with pytest.raises(CatalogError, match=r"parameters/anyOf/0: unknown key\(s\) \[.risk.\], and it binds no"):
        Catalog.from_openai([tool])


def test_definitions_apply_through_ref_and_are_validated_where_they_sit() -> None:
    used = _tool({"type": "object", "properties": {"d": {"$ref": "#/$defs/D"}},
                  "$defs": {"D": {**_STR, "x-jev": {"noun": "the value"}}}})  # fmt: skip
    assert Catalog.from_openai([used])["update_note"].slot("d").noun == "the value"
    for defs in ("$defs", "definitions"):
        unused = _tool({"type": "object", "properties": {"p": _STR}, defs: {"E": {**_STR, "x-jev": {"nounx": 1}}}})
        with pytest.raises(CatalogError, match="nounx"):
            Catalog.from_openai([unused])
        assert not jt.lint([unused]).ok
    nested = _tool({"type": "object", "properties": {"d": {"$ref": "#/$defs/D"}},
                    "$defs": {"D": {"type": "object", "properties": {"a": _STR},
                                    "additionalProperties": {**_STR, "x-jev": {"noun": "x"}}}}})  # fmt: skip
    with pytest.raises(CatalogError, match=r"parameters/\$defs/D/additionalProperties binds no parameter"):
        Catalog.from_openai([nested])


def test_sites_and_collect_inline_agree() -> None:
    schema = {"x-jev": {"risk": "read"}, "properties": {
        "a": {"x-jev": {"kind": "span"}, "items": {"x-jev": {"k": 3}}},
        "b": {"anyOf": [{"type": "object", "properties": {"c": {"x-jev": {"noun": "c"}}}}]},
        "m": {"type": "object", "additionalProperties": {"x-jev": {"noun": "m"}}}}}  # fmt: skip
    sites = {(s.pointer, s.binds) for s in xjev_sites(schema)}
    assert sites == {("", "root"), ("/properties/a", "param"), ("/properties/a/items", "param"),
                     ("/properties/b/anyOf/0/properties/c", "param"),
                     ("/properties/m/additionalProperties", "none")}  # fmt: skip
    assert collect_inline(schema) == {"a": {"kind": "span"}, "a[]": {"k": 3}, "b.c": {"noun": "c"}}


def test_a_property_named_like_a_keyword_is_a_parameter() -> None:
    tool = _tool({"type": "object", "properties": {"not": {**_STR, "x-jev": {"noun": "the negation"}},
                                                   "items": {**_STR, "x-jev": {"noun": "the items"}}}})  # fmt: skip
    spec = Catalog.from_openai([tool])["update_note"]
    assert spec.slot("not").noun == "the negation" and spec.slot("items").noun == "the items"
