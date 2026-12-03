"""A slot that declares an ``x-jev.source`` nobody registered fails loudly (DECISIONS "Remaining safety and usability
fixes"): the Router raises :class:`CatalogError` naming the tool, the slot, the source and the closest registered
name before any Jev call, instead of compiling an empty pool that ends every request in a clarify with no cause."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from jevtools.backends.scripted import ScriptedBackend
from jevtools.cli import lint
from jevtools.context import Context
from jevtools.demo import scripts
from jevtools.demo.scenario import SCENARIO_MODEL, scenario_context, scenario_messages, scenario_tools
from jevtools.errors import CatalogError
from jevtools.router import Router
from jevtools.sources import Registry
from jevtools.spec.catalog import Catalog

ROWS = [{"name": "Anna Keller", "email": "anna.keller@acme.com"}, {"name": "Lisa Wong", "email": "lisa@acme.com"}]
REQUEST = "Email Anna Keller that the contract is signed"


def contacts() -> Registry:
    return Registry("contacts", ROWS, "email", label="{name} <{email}>", match=["name"], provides=["email", "person"])


def send_email(source: Any) -> dict[str, Any]:
    return {"type": "function", "function": {
        "name": "send_email",
        "description": "Send an email from the user to one recipient.",
        "parameters": {"type": "object", "required": ["to", "body"], "properties": {
            "to": {"type": "string", "description": "The recipient", "x-jev": {"source": source}},
            "body": {"type": "string", "description": "The body of the email"}}}}}  # fmt: skip


def notify_all(source: Any) -> dict[str, Any]:
    return {"type": "function", "function": {
        "name": "notify_all",
        "description": "Notify several people.",
        "parameters": {"type": "object", "required": ["people"], "properties": {
            "people": {"type": "array", "items": {"type": "string"}, "description": "Who to notify",
                       "x-jev": {"source": source}}}}}}  # fmt: skip


def router(source: Any, *sources: Any) -> tuple[Router, ScriptedBackend]:
    backend = ScriptedBackend({})
    return Router([send_email(source)], backend=backend, context=Context(sources=list(sources))), backend


def test_a_misspelled_source_raises_with_a_suggestion_before_any_jev_call() -> None:
    r, backend = router("contact", contacts())
    with pytest.raises(CatalogError) as raised:
        r.decide(REQUEST)
    text = str(raised.value)
    assert "send_email.to" in text and "'contact'" in text and "did you mean 'contacts'?" in text
    assert backend.requests == []


@pytest.mark.parametrize("call", ["decide", "check", "compile"])
def test_every_entry_point_checks_the_sources(call: str) -> None:
    r, backend = router("contact", contacts())
    with pytest.raises(CatalogError, match="'contact' is not registered"):
        if call == "check":
            r.check(REQUEST, {"name": "send_email", "arguments": {"to": "anna.keller@acme.com", "body": "Signed."}})
        else:
            getattr(r, call)(REQUEST)
    assert backend.requests == []


async def test_adecide_checks_the_sources() -> None:
    r, _ = router("nosuch", contacts())
    with pytest.raises(CatalogError, match="'nosuch' is not registered"):
        await r.adecide(REQUEST)


def test_without_a_close_match_the_registered_sources_are_listed() -> None:
    r, _ = router("nosuch", contacts())
    with pytest.raises(CatalogError) as raised:
        r.decide(REQUEST)
    assert "did you mean" not in str(raised.value) and "registered sources: 'contacts'" in str(raised.value)


def test_a_registered_source_passes() -> None:
    r, backend = router("contacts", contacts())
    r.decide(REQUEST)  # the scripted backend has no answers: whatever it decides, it does not raise CatalogError
    assert backend.requests


def test_union_and_list_sources_are_checked_once_per_tool() -> None:
    catalog = Catalog.from_openai([send_email(["contacts", "contactz"]), notify_all("peeple")])
    missing = catalog.unregistered_sources(["contacts"])
    assert missing == [("send_email", "to", "contactz"), ("notify_all", "people", "peeple")]


def test_sources_given_per_request_work_and_the_router_can_be_built_before_them() -> None:
    """A router built without sources (adapters and ``decide(context=…)`` pass a whole Context per request) is
    checked against the sources of each request, not at construction."""
    r, backend = router("contacts")  # no sources yet: constructing it is fine
    r.decide(REQUEST, context=Context(sources=[contacts()]))
    assert backend.requests
    with pytest.raises(CatalogError, match="'contacts' is not registered"):
        r.decide(REQUEST)  # the router's own context has none


def test_lint_reports_the_unknown_source_as_an_error_with_a_suggestion() -> None:
    lines, counts = lint([send_email("contact")], source_specs=[{"name": "contacts", "provides": ["email"]}])
    line = next(line for line in lines if "send_email.to" in line)
    assert "ERROR" in line and "source 'contact' is not registered (did you mean 'contacts'?)" in line
    assert counts["ERROR"] == 1


def test_lint_checks_a_declared_source_on_a_slot_of_another_kind() -> None:
    tool = send_email("contact")
    tool["function"]["parameters"]["properties"]["to"]["x-jev"]["kind"] = "text"
    lines, counts = lint([tool], source_specs=[{"name": "contacts", "provides": ["email"]}])
    line = next(line for line in lines if "send_email.to" in line)
    assert "ERROR" in line and "source 'contact' is not registered" in line and counts["ERROR"] == 1


def test_lint_reports_a_list_source_once() -> None:
    """A list's items inherit the list's source: lint names the mistake once, on the list, as the Router does."""
    lines, counts = lint([notify_all("contact")], source_specs=[{"name": "contacts", "provides": ["email", "person"]}])
    flagged = [line for line in lines if "'contact' is not registered" in line]
    assert len(flagged) == 1 and "notify_all.people " in flagged[0] and "did you mean 'contacts'?" in flagged[0]
    assert counts["ERROR"] == 1


def test_a_tag_matched_source_missing_from_the_request_context_is_not_checked_and_fails_closed() -> None:
    """Documented limit (DECISIONS): a slot tag-matched when the catalog was compiled (``format: email`` →
    ``contacts``) is not checked against a request's Context, since custom (and the tests' stub) resolvers may supply
    its candidates without the source. Without one, the slot's pool is empty and the request ends without a call."""
    tool = send_email(None)
    del tool["function"]["parameters"]["properties"]["to"]["x-jev"]
    tool["function"]["parameters"]["properties"]["to"]["format"] = "email"
    r = Router([tool], backend=ScriptedBackend({}), context=Context(sources=[contacts()]))
    assert r.catalog.get("send_email").slot("to").source_names == ("contacts",)  # tag-matched, not declared
    assert r.catalog.unregistered_sources([]) == []
    decision = r.decide(REQUEST, context=Context(sources=[]))
    assert decision.outcome != "execute" and decision.tool_calls == []


def test_resuming_a_stored_pending_on_a_router_without_the_source_raises() -> None:
    """A Pending carried to another router (a restore, another worker) resumes in that router's context: when it
    lacks a source a slot declares, the resume raises before any Jev call instead of binding from an empty pool."""
    tools = scenario_tools()
    for tool in tools:
        if tool["function"]["name"] == "send_email":
            tool["function"]["parameters"]["properties"]["to"]["x-jev"] = {"source": "contacts"}
    ctx = scenario_context()
    backend = ScriptedBackend(scripts.R2_NO_HISTORY, model=SCENARIO_MODEL)
    first = Router(Catalog.from_openai(tools, sources=list(ctx.sources.values())), backend=backend, context=ctx)
    decision = first.decide(scenario_messages(scripts.R2_REQUEST))
    assert decision.outcome == "clarify" and decision.pending_id is not None
    pending = first.pendings[decision.pending_id]
    without = {name: source for name, source in ctx.sources.items() if name != "contacts"}
    fresh = Router(first.catalog, backend=backend, context=ctx.model_copy(update={"sources": without}))
    sent = len(backend.requests)
    with pytest.raises(CatalogError, match=r"send_email\.to: x-jev\.source 'contacts' is not registered"):
        fresh.resume(pending, reply="the one at acme please")
    with pytest.raises(CatalogError, match="'contacts' is not registered"):
        asyncio.run(fresh.aresume(pending, selection=1))
    assert len(backend.requests) == sent
