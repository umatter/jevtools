"""Where ``x-jev`` may live, and that no declaration is dropped silently (SPEC §3.2; DECISIONS "§3.2 x-jev locations").

- the wrapper's ``tool["x-jev"]``, ``function["x-jev"]`` and the parameters root's ``x-jev`` are one layer: merged,
  a key declared in two of them with different values is an error; so are MCP ``_meta`` and ``meta``, an ``x-jev``
  beside a ``$ref`` and the definition's own, and a property's ``x-jev`` and its union branches';
- an ``x-jev`` that is not an object, or has a key that is not a string, is a ``CatalogError`` naming its location,
  wherever it sits;
- ``x-jev`` in a sub-schema that binds nothing (``additionalProperties``, ``patternProperties``, ``prefixItems``,
  tuple ``items``, ``not``, ``if``/``then``/``else``, ``dependentSchemas``, ``contains``, ``propertyNames``,
  ``unevaluated*``, a branch of the root's own union, …) is an error, and an unknown key there is named by the
  catalog and by ``jevtools lint``; ``$defs``/``definitions`` apply through ``$ref``, are validated where they sit,
  and a definition's ``x-jev`` that no ``$ref`` applies where ``x-jev`` binds is an error too.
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
    with pytest.raises(CatalogError, match=r"'risk'.*function\['x-jev'\].*tool\['x-jev'\]"):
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
    with pytest.raises(CatalogError, match="binds nothing") as caught:
        Catalog.from_openai([tool])
    assert pointer in str(caught.value)
    assert not jt.lint([tool]).ok


def test_x_jev_on_a_root_union_branch_binds_nothing() -> None:
    """``risk`` is a known key: the error says the branch binds nothing, without calling the key unknown (in the
    catalog and in lint), and names the parameters root as the place for tool-level keys."""
    tool = _tool({"anyOf": [{"type": "object", "properties": {"p": _STR}, "x-jev": {"risk": "read"}}]})
    with pytest.raises(CatalogError, match=r"parameters/anyOf/0 binds nothing \(.*parameters root") as caught:
        Catalog.from_openai([tool])
    assert "unknown" not in str(caught.value)
    report = jt.lint([tool])
    errors = [f.message for f in report.findings if f.status == "ERROR"]
    assert errors and not any("unknown" in m for m in errors), report.render()
    typo = _tool({"anyOf": [{"type": "object", "properties": {"p": _STR}, "x-jev": {"riskx": "read"}}]})
    with pytest.raises(CatalogError, match=r"parameters/anyOf/0: unknown key\(s\) \['riskx'\], and it binds nothing"):
        Catalog.from_openai([typo])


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
    with pytest.raises(CatalogError, match=r"parameters/\$defs/D/additionalProperties binds nothing"):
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


# --------------------------------------------------------------------------------------------------------------------
# The parameters root is the same inline tool layer
# --------------------------------------------------------------------------------------------------------------------

_ROOT = {"type": "object", "properties": {"p": dict(_STR)}, "x-jev": {"risk": "critical"}}


@pytest.mark.parametrize("place", ["function", "wrapper"])
def test_a_root_risk_and_a_different_function_or_wrapper_risk_are_an_error(place: str) -> None:
    """A declared ``critical`` on the parameters root was silently overridden by ``read`` on the function or the
    wrapper, so the tool ran in the execute band."""
    other = {"function_xjev": {"risk": "read"}} if place == "function" else {"wrapper_xjev": {"risk": "read"}}
    tool = _tool(dict(_ROOT), **other)
    where = "function['x-jev']" if place == "function" else "tool['x-jev']"
    with pytest.raises(CatalogError, match=r"'risk'.*parameters\['x-jev'\] \('critical'\)") as caught:
        Catalog.from_openai([tool])
    assert f"{where} ('read')" in str(caught.value)
    report = jt.lint([tool])
    assert not report.ok and any("'risk'" in f.message for f in report.findings if f.status == "ERROR")


def test_root_function_and_wrapper_keys_are_merged() -> None:
    tool = _tool(dict(_ROOT), function_xjev={"intent": "edit the note", "risk": "critical"}, wrapper_xjev={"noun": "n"})
    spec = Catalog.from_openai([tool])["update_note"]
    assert (spec.tier, spec.tier_reason, spec.intent, spec.noun) == (Tier.CRITICAL, "x-jev.risk", "edit the note", "n")


def test_a_root_risk_through_ref_conflicts_with_the_function() -> None:
    params = {"$ref": "#/$defs/R", "$defs": {"R": {**_ROOT}}}
    with pytest.raises(CatalogError, match=r"'risk'.*parameters\['x-jev'\].*function\['x-jev'\]"):
        Catalog.from_openai([_tool(params, function_xjev={"risk": "read"})])


# --------------------------------------------------------------------------------------------------------------------
# MCP _meta and meta
# --------------------------------------------------------------------------------------------------------------------

_MCP_SCHEMA = {"type": "object", "properties": {"p": dict(_STR)}}


def _mcp(**fields: Any) -> dict[str, Any]:
    return {"name": "update_note", "inputSchema": _MCP_SCHEMA, **fields}


@pytest.mark.parametrize("other", [{"other": 1}, {"x-jev": {"intent": "edit it"}}])
def test_mcp_meta_and_underscore_meta_are_merged(other: dict[str, Any]) -> None:
    """``meta['x-jev']`` was dropped whenever ``_meta`` was non-empty, a declared ``critical`` with it."""
    spec = Catalog.from_mcp([_mcp(_meta=other, meta={"x-jev": {"risk": "critical"}})])["update_note"]
    assert spec.tier is Tier.CRITICAL and spec.tier_reason == "x-jev.risk"
    params = _mcp(_meta={"x-jev": {"properties": {"p": {"noun": "the page"}}}},
                  meta={"x-jev": {"properties": {"p": {"stakes": "cosmetic"}}}})  # fmt: skip
    slot = Catalog.from_mcp([params])["update_note"].slot("p")
    assert (slot.noun, slot.stakes) == ("the page", "cosmetic")


@pytest.mark.parametrize(
    ("meta", "underscore", "where"),
    [
        ({"x-jev": {"risk": "critical"}}, {"x-jev": {"risk": "read"}}, r"_meta\['x-jev'\].*meta\['x-jev'\]"),
        ({"x-jev": {"properties": {"p": {"noun": "a"}}}}, {"x-jev": {"properties": {"p": {"noun": "b"}}}},
         r"'noun'.*_meta\['x-jev'\]\['properties'\]\['p'\].*meta\['x-jev'\]\['properties'\]\['p'\]"),
    ],
)  # fmt: skip
def test_conflicting_mcp_meta_and_underscore_meta_are_an_error(meta: Any, underscore: Any, where: str) -> None:
    tool = _mcp(_meta=underscore, meta=meta)
    with pytest.raises(CatalogError, match=where):
        Catalog.from_mcp([tool])
    assert not jt.lint([tool]).ok


@pytest.mark.parametrize("key", ["_meta", "meta"])
@pytest.mark.parametrize("value", ["", [], 0, False, "x", ["x-jev"]])
def test_a_non_object_mcp_meta_is_an_error_even_when_falsy(key: str, value: Any) -> None:
    """``data.get('_meta') or data.get('meta')`` skipped a falsy ``_meta`` and read ``meta`` instead."""
    tool = _mcp(**{key: value}, **({} if key == "meta" else {"meta": {"x-jev": {"risk": "critical"}}}))
    with pytest.raises(CatalogError, match=rf"{key} must be an object"):
        Catalog.from_mcp([tool])
    assert not jt.lint([tool]).ok


def test_a_null_mcp_meta_is_absent() -> None:
    """MCP servers that serialize ``None`` fields send ``"_meta": null``; it means no ``_meta``."""
    spec = Catalog.from_mcp([_mcp(_meta=None, meta={"x-jev": {"risk": "critical"}})])["update_note"]
    assert spec.tier is Tier.CRITICAL


# --------------------------------------------------------------------------------------------------------------------
# $ref: a sibling x-jev merges with the definition's; a definition must be used where x-jev binds
# --------------------------------------------------------------------------------------------------------------------


def test_a_sibling_x_jev_beside_a_root_ref_keeps_the_definition_risk() -> None:
    definition = {"type": "object", "x-jev": {"risk": "critical"}, "properties": {"note": _STR}}
    params = {"$ref": "#/$defs/R", "x-jev": {"intent": "update it"}, "$defs": {"R": definition}}
    spec = Catalog.from_openai([_tool(params)])["update_note"]
    assert (spec.tier, spec.tier_reason, spec.intent) == (Tier.CRITICAL, "x-jev.risk", "update it")


def _send_money(to: dict[str, Any]) -> dict[str, Any]:
    acct = {"type": "string", "x-jev": {"channels": ["user"], "stakes": "identity"}}
    params = {"type": "object", "properties": {"to": to, "amount": {"type": "number"}}, "$defs": {"Acct": acct}}
    return _tool(params, name="send_money")


def test_a_sibling_x_jev_beside_a_property_ref_keeps_the_definition_channels() -> None:
    """The sibling ``x-jev`` replaced the definition's wholesale, widening an identity slot's channels on a critical
    tool from ``['user']`` to the tier default."""
    spec = Catalog.from_openai([_send_money({"$ref": "#/$defs/Acct", "x-jev": {"noun": "the account"}})])["send_money"]
    slot = spec.slot("to")
    assert [c.value for c in slot.channels] == ["user"] and slot.noun == "the account"


def test_a_sibling_x_jev_that_differs_from_the_definition_is_an_error() -> None:
    tool = _send_money({"$ref": "#/$defs/Acct", "x-jev": {"channels": ["user", "tool_output"]}})
    with pytest.raises(CatalogError, match=r"send_money: x-jev key\(s\) \['channels'\] beside \$ref '#/\$defs/Acct'"):
        Catalog.from_openai([tool])
    assert not jt.lint([tool]).ok


@pytest.mark.parametrize(
    "params",
    [
        {"type": "object", "properties": {"p": _STR}, "$defs": {"X": {**_STR, "x-jev": {"source": "contacts"}}}},
        {"type": "object", "properties": {"m": {"type": "object", "additionalProperties": {"$ref": "#/$defs/X"}}},
         "$defs": {"X": {**_STR, "x-jev": {"source": "accounts"}}}},
        {"type": "object", "properties": {"note": _STR}, "allOf": [{"$ref": "#/$defs/X"}],
         "$defs": {"X": {"x-jev": {"risk": "critical"}}}},
        {"type": "object", "properties": {"p": _STR}, "$defs": {"X": {**_STR, "x-jev": {"noun": "x"}},
                                                                  "Y": {"$ref": "#/$defs/X"}}},
    ],
    ids=["unused", "only-from-additionalProperties", "only-from-a-root-union-branch", "only-from-an-unused-def"],
)  # fmt: skip
def test_a_definition_no_ref_applies_where_x_jev_binds_is_an_error(params: dict[str, Any]) -> None:
    tool = _tool(params)
    with pytest.raises(CatalogError, match=r"x-jev at parameters/\$defs/X binds nothing: no \$ref uses"):
        Catalog.from_openai([tool])
    assert not jt.lint([tool]).ok


def test_a_definition_used_where_x_jev_binds_is_fine_wherever_else_it_is_used() -> None:
    defs = {"X": {**_STR, "x-jev": {"noun": "the code"}},
            "R": {"type": "object", "properties": {"c": {"$ref": "#/$defs/X"}}},
            "N": {"type": "object", "properties": {"kids": {"type": "array", "items": {"$ref": "#/$defs/N"}},
                                                    "c": {"$ref": "#/$defs/X"}}}}  # fmt: skip
    params = {"type": "object", "$defs": defs, "properties": {
        "a": {"$ref": "#/$defs/R"},  # through another definition
        "m": {"type": "object", "additionalProperties": {"$ref": "#/$defs/X"}},  # and also where nothing binds
        "t": {"$ref": "#/$defs/N"}}}  # fmt: skip
    sites = {s.pointer: s.binds for s in xjev_sites(params, follow_refs=True)}  # a recursive schema ends
    assert sites["/$defs/X"] == "param"
    tool = _tool({**params, "properties": {k: v for k, v in params["properties"].items() if k != "t"}})
    assert Catalog.from_openai([tool])["update_note"].slot("a.c").noun == "the code"


# --------------------------------------------------------------------------------------------------------------------
# One parameter, several sites
# --------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("to", "root_extra", "second"),
    [
        ({"x-jev": {"channels": ["user"]}, "anyOf": [{"type": "string", "x-jev": {"channels": ["user", "tool_output"]}},
                                                      {"type": "null"}]}, {}, "parameters/properties/to/anyOf/0"),
        ({"type": "string", "x-jev": {"channels": ["user"]}},
         {"allOf": [{"properties": {"to": {"x-jev": {"channels": ["user", "tool_output"]}}}}]},
         "parameters/allOf/0/properties/to"),
    ],
    ids=["property-and-its-branch", "property-and-a-root-branch"],
)  # fmt: skip
def test_a_key_declared_differently_at_two_sites_of_one_parameter_is_an_error(
    to: dict[str, Any], root_extra: dict[str, Any], second: str
) -> None:
    params = {"type": "object", "properties": {"to": to, "amount": {"type": "number"}}, **root_extra}
    tool = _tool(params, name="send_money")
    with pytest.raises(CatalogError, match=r"'channels' of 'to'.*parameters/properties/to \(\['user'\]\)") as caught:
        Catalog.from_openai([tool])
    assert f"{second} (['user', 'tool_output'])" in str(caught.value)
    assert not jt.lint([tool]).ok


def test_the_same_key_and_value_at_two_sites_of_one_parameter_is_fine() -> None:
    to = {"x-jev": {"channels": ["user"]}, "anyOf": [{"type": "string", "x-jev": {"channels": ["user"], "noun": "n"}},
                                                      {"type": "null"}]}  # fmt: skip
    tool = _tool({"type": "object", "properties": {"to": to, "amount": {"type": "number"}}}, name="send_money")
    slot = Catalog.from_openai([tool])["send_money"].slot("to")
    assert [c.value for c in slot.channels] == ["user"] and slot.noun == "n"


# --------------------------------------------------------------------------------------------------------------------
# Keys that are not strings (Python tool dicts only; JSON cannot express them)
# --------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("build", "where"),
    [
        (lambda x: _tool({"type": "object", "properties": {"m": {"type": "object", "additionalProperties":
                                                                 {**_STR, "x-jev": x}}}}),
         "parameters/properties/m/additionalProperties"),
        (lambda x: _tool({"type": "object", "properties": {"p": {**_STR, "x-jev": x}}}), "parameters/properties/p"),
        (lambda x: _tool({"type": "object", "properties": {"p": _STR}, "x-jev": x}), "parameters"),
        (lambda x: _tool(function_xjev=x), "function['x-jev']"),
        (lambda x: _tool(wrapper_xjev=x), "tool['x-jev']"),
        (lambda x: {"name": "n", "inputSchema": _MCP_SCHEMA, "_meta": {"x-jev": x}}, "_meta['x-jev']"),
    ],
)  # fmt: skip
def test_a_non_string_x_jev_key_is_a_catalog_error_and_lint_does_not_crash(build: Any, where: str) -> None:
    tool = build({1: 2, "zz": 3})
    with pytest.raises(CatalogError, match="non-string key") as caught:
        Catalog.from_any([tool])
    assert where in str(caught.value)
    assert not jt.lint([tool]).ok
