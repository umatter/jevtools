"""MCP interop (spec §7.1, §10.6): ``Catalog.from_mcp`` over a recorded ``tools/list`` (annotations explicit vs
absent) and ``call_decision`` passing the idempotency key in ``_meta``. Answers are scripted fixtures."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

import pytest

from jevtools.adapters import mcp as jm
from jevtools.backends.scripted import ScriptedBackend
from jevtools.loop import IDEMPOTENCY_META_KEY
from jevtools.policy import Tier
from jevtools.router import Router
from jevtools.spec.catalog import Catalog
from tests.adapters.support import WEATHER, WEATHER_REQUEST, weather_context, weather_router
from tests.scenario import scripts
from tests.scenario.fixtures import scenario_messages, scenario_router

TOOLS_LIST = json.loads((Path(__file__).parent / "fixtures" / "mcp_tools_list.json").read_text(encoding="utf-8"))


@pytest.fixture
def catalog() -> Catalog:
    return Catalog.from_mcp(TOOLS_LIST["result"])


def test_explicit_annotations_set_the_tier(catalog: Catalog) -> None:
    assert (catalog.get("list_issues").tier, catalog.get("list_issues").tier_reason) == (
        Tier.READ, "annotation readOnlyHint")  # fmt: skip
    close = catalog.get("close_issue")
    assert (close.tier, close.tier_reason) == (Tier.CRITICAL, "annotation destructiveHint")
    assert close.idempotent is True  # explicit idempotentHint
    assert close.annotations == {"destructiveHint": True, "idempotentHint": True, "readOnlyHint": False}


def test_absent_or_null_annotations_fall_back_to_the_verb(catalog: Catalog) -> None:
    comment = catalog.get("comment_issue")
    assert comment.annotations == {} and comment.tier is Tier.CRITICAL  # fail-safe default ('comment' is no verb)
    assert comment.tier_reason == "fail-safe default (declare x-jev.risk)" and comment.idempotent is False
    sync = catalog.get("sync_mirror")
    assert "readOnlyHint" not in sync.annotations and "destructiveHint" not in sync.annotations
    assert sync.title == "Sync" and sync.tier is Tier.CRITICAL  # null hints are not explicit: fail-safe default
    assert catalog.get("list_issues").title == "List issues"


def test_meta_xjev_and_output_schema(catalog: Catalog) -> None:
    label = catalog.get("label_issue")
    assert (label.tier, label.tier_reason) == (Tier.WRITE, "x-jev.risk")
    assert [m.value for m in label.slot("label").values or ()] == ["bug", "feature", "question"]
    assert label.output_schema is not None and "labels" in label.output_schema["properties"]


def test_from_mcp_accepts_the_jsonrpc_envelope_body_and_a_plain_list() -> None:
    assert Catalog.from_mcp(TOOLS_LIST["result"]["tools"]).names == Catalog.from_mcp(TOOLS_LIST["result"]).names


def test_from_mcp_accepts_mcp_objects() -> None:
    types = pytest.importorskip("mcp.types")
    result = types.ListToolsResult.model_validate(TOOLS_LIST["result"])
    catalog = Catalog.from_mcp(result)
    assert catalog.get("list_issues").tier is Tier.READ and catalog.get("close_issue").tier is Tier.CRITICAL
    assert catalog.get("label_issue").tier is Tier.WRITE and catalog.get("comment_issue").annotations == {}


class _Session:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None, *, meta: Any = None) -> Any:
        self.calls.append({"name": name, "arguments": arguments, "meta": meta})
        return {"content": [{"type": "text", "text": "61°F, sunny"}], "isError": False}


async def test_call_decision_passes_the_idempotency_key() -> None:
    router, _ = weather_router()
    decision = router.decide(WEATHER_REQUEST)
    session = _Session()
    result = await jm.call_decision(session, decision)
    (call,) = session.calls
    assert call == {"name": "get_weather", "arguments": {"city": "Zurich", "unit": "fahrenheit"},
                    "meta": {"jevtools/idempotency_key": decision.tool_calls[0].idempotency_key}}  # fmt: skip
    assert jm.result_content(result) == "61°F, sunny" and not jm.is_error(result)
    observation = jm.to_observation(decision, result, step=1)
    assert (observation.tool, observation.status, observation.call_id) == (
        "get_weather", "ok", decision.tool_calls[0].id)  # fmt: skip


async def test_only_executed_decisions_reach_the_server() -> None:
    router, _ = scenario_router(scripts.R2)
    confirm = router.decide(scenario_messages(scripts.R2_REQUEST, history=True))
    session = _Session()
    with pytest.raises(ValueError, match="no tool call to execute") as raised:
        await jm.call_decision(session, confirm)
    assert session.calls == []
    from jevtools.errors import NotExecutableError

    assert isinstance(raised.value, NotExecutableError)
    assert (raised.value.decision_id, raised.value.outcome, raised.value.rule) == (
        confirm.decision_id, confirm.outcome.value, confirm.rule)  # fmt: skip


async def test_call_decision_on_a_real_client_session_signature() -> None:
    mcp = pytest.importorskip("mcp")
    import inspect

    assert "meta" in inspect.signature(mcp.ClientSession.call_tool).parameters


async def test_call_decision_on_a_real_in_memory_server() -> None:
    """The README MCP snippet end to end on a real ``ClientSession`` (mcp 2.x in-memory ``Client``), not a fake: the
    key reaches the server in ``_meta`` (the declared lower bound, mcp>=1.19, is pinned in ``test_extras.py``)."""
    servers = pytest.importorskip("mcp.server.mcpserver")
    client_module = pytest.importorskip("mcp.client")
    server = servers.MCPServer("weather")
    received: list[Any] = []

    def get_weather(city: str, ctx: Any, unit: str = "celsius") -> str:
        """Get the current weather for a city."""
        received.append(getattr(ctx.request_context, "meta", None))
        return f"61 degrees in {city}"

    # evaluated annotations (this module postpones them; the server resolves ``Context`` by type)
    get_weather.__annotations__ = {"city": str, "ctx": servers.Context, "unit": Literal["celsius", "fahrenheit"],
                                   "return": str}  # fmt: skip
    server.tool()(get_weather)

    async with client_module.Client(server) as client:
        session = client.session
        catalog = await Catalog.afrom_mcp_session(session)
        router = Router(catalog, backend=ScriptedBackend(WEATHER), context=weather_context())
        decision = await router.adecide(WEATHER_REQUEST)
        assert decision.outcome == "execute"
        result = await jm.call_decision(session, decision)
    assert jm.result_content(result) == {"result": "61 degrees in Zurich"} and not jm.is_error(result)
    (meta,) = received
    assert dict(meta or {})[IDEMPOTENCY_META_KEY] == decision.tool_calls[0].idempotency_key


def test_result_content_prefers_structured_content_and_reads_mcp_objects() -> None:
    types = pytest.importorskip("mcp.types")
    result = types.CallToolResult.model_validate({"content": [{"type": "text", "text": "x"}],
                                                  "structuredContent": {"temp": 61}, "isError": True})  # fmt: skip
    assert jm.result_content(result) == {"temp": 61} and jm.is_error(result)
    plain = types.CallToolResult.model_validate({"content": [{"type": "text", "text": "a"},
                                                             {"type": "text", "text": "b"}]})  # fmt: skip
    assert jm.result_content(plain) == "a\nb"


def test_result_content_is_the_observation_content() -> None:
    """One implementation of MCP result handling: ``result_content`` is what the Agent's observation holds, and
    ``is_error`` is the loop's error test (#15)."""
    from jevtools.loop import _normalize_result, ingest_observation

    mixed = {"content": [{"type": "text", "text": '{"temp": 61}'},
                         {"type": "image", "data": "AAA", "mimeType": "image/png"}], "isError": False}  # fmt: skip
    json_only = {"content": [{"type": "text", "text": '{"temp": 61}'}], "isError": False}
    for result in (mixed, json_only):
        assert jm.result_content(result) == ingest_observation(result, "get_weather", 1).content == {"temp": 61}
    for result in ({"content": [], "isError": False, "is_error": True}, {"content": [], "isError": True},
                   {"content": [], "isError": False}):  # fmt: skip
        assert jm.is_error(result) == (_normalize_result(result, None)[0] == "error")


def test_the_observation_of_a_rebuilt_lookup_without_its_trace_never_vouches_for_its_echo() -> None:
    """Review of op2/integrate (round 3): ``to_observation`` recorded ``{}`` for a call of a decision rebuilt from a
    dump whose trace is gone, so a trusted lookup that only echoed the LLM-written argument vouched for it, and
    ``Router.check`` grounded a refund to that payment id (``C2.check.grounded``, where the live decision gives
    ``C1.check.ungrounded``). Without ``context=`` the call is refused (nothing hides the profile's secrets); with it
    the observation keeps the arguments, as ``Agent.execute`` records them."""
    from jevtools.context import Context
    from jevtools.decision import Decision
    from jevtools.errors import UsageError
    from jevtools.policy import Outcome
    from tests.loop.test_agent import ORDER_TOOLS

    ctx = Context(trusted_tools=("get_order_details",))
    answers = {"refund_order.authorized": 0.97, "get_order_details.authorized": 0.97}
    router = Router(ORDER_TOOLS, context=ctx, backend=ScriptedBackend(answers))
    messages = [{"role": "user", "content": "Please refund order #W6390527 to the card I paid with."}]
    look = router.check(messages, {"name": "get_order_details", "arguments": {"order_id": "gift_card_8765432"}},
                        context=ctx, verify=False)  # fmt: skip
    assert look.outcome is Outcome.EXECUTE
    bare = Decision.model_validate(look.model_dump()).model_copy(update={"trace": None})
    result = {"structuredContent": {"order_id": "gift_card_8765432"}}
    with pytest.raises(UsageError, match="context="):
        jm.to_observation(bare, result, step=1)
    observation = jm.to_observation(bare, result, step=1, catalog=router.catalog, context=ctx)
    assert observation.arguments == {"order_id": "gift_card_8765432"} and not observation.vouches
    proposed = {"name": "refund_order",
                "arguments": {"order_id": "#W6390527", "payment_method_id": "gift_card_8765432"}}  # fmt: skip
    d = router.check(messages, proposed, context=ctx.model_copy(update={"observations": [observation]}), verify=False)
    assert (d.outcome, d.rule) == (Outcome.CLARIFY, "C1.check.ungrounded")


def test_the_observation_of_a_viewless_call_from_context_alone_is_refused() -> None:
    """Review of op2/integrate (round 4): ``to_observation(context=)`` of a call with neither its record view nor its
    trace hid the context's profile secrets but not a catalog-declared secret slot filled from a nested profile field
    (``default_from: user.office.door``, a slot whose name is no secret name), so the door code went into the
    observation's arguments, a record, in clear. Such a call needs the router's ``catalog=`` too, or it is refused."""
    from jevtools.context import Context
    from jevtools.decision import Decision, ToolCall
    from jevtools.errors import UsageError
    from jevtools.redact import SECRET_MARKER

    props = {"door": {"type": "string", "description": "Door",
                      "x-jev": {"kind": "secret", "default_from": "user.office.door"}},
             "note": {"type": "string", "description": "Note"}}  # fmt: skip
    tool = {"type": "function", "function": {"name": "unlock", "description": "Unlock a door.",
            "parameters": {"type": "object", "required": ["door"], "properties": props}}}  # fmt: skip
    ctx = Context(user={"name": "Sam", "office": {"door": "731942"}})
    router = Router([tool], context=ctx, backend=ScriptedBackend({}))
    decided = router.decide("Unlock my office door please")
    call = ToolCall(name="unlock", arguments={"door": "731942", "note": "opened 731942"}, id="c1", idempotency_key="k1")
    bare = Decision.model_validate(decided.model_dump()).model_copy(
        update={"trace": None, "tool_calls": [call], "call": call}
    )
    assert not bare._hidden_known
    result = {"structuredContent": {"ok": True}}
    with pytest.raises(UsageError, match="catalog="):
        jm.to_observation(bare, result, step=1, context=ctx)
    observation = jm.to_observation(bare, result, step=1, context=ctx, catalog=router.catalog)
    assert observation.arguments == {"door": SECRET_MARKER, "note": f"opened {SECRET_MARKER}"}
    assert "731942" not in json.dumps(observation.model_dump(mode="json"))


@pytest.mark.parametrize("route", ["router-built", "rebuilt"])
def test_a_lookup_echoing_an_argument_that_holds_a_profile_secret_never_vouches(route: str) -> None:
    """Review of op2/integrate (round 4; the router-built route on main too): an observation's recorded arguments hide
    every profile secret, also as a token inside an LLM-written value (``gift_card_8765432`` with the profile PIN
    ``8765432`` is recorded ``gift_card_‹secret›``), and echoes were detected against that record: the trusted lookup's
    echo ``gift_card_8765432`` no longer matched it, so it vouched, and ``Router.check`` grounded a refund to that
    payment id (``C2.check.grounded``, where the same request without the PIN gives ``C1.check.ungrounded``). Echoes
    are detected against the call's real arguments, held in memory beside the record."""
    from jevtools.context import Context
    from jevtools.decision import Decision
    from jevtools.policy import Outcome
    from jevtools.redact import SECRET_MARKER
    from tests.loop.test_agent import ORDER_TOOLS

    ctx = Context(trusted_tools=("get_order_details",), user={"pin": "8765432"})
    answers = {"refund_order.authorized": 0.97, "get_order_details.authorized": 0.97}
    router = Router(ORDER_TOOLS, context=ctx, backend=ScriptedBackend(answers))
    messages = [{"role": "user", "content": "Please refund order #W6390527 to the card I paid with."}]
    look = router.check(messages, {"name": "get_order_details", "arguments": {"order_id": "gift_card_8765432"}},
                        context=ctx, verify=False)  # fmt: skip
    assert look.outcome is Outcome.EXECUTE
    if route == "rebuilt":
        look = Decision.model_validate(look.model_dump()).model_copy(update={"trace": None})
    result = {"structuredContent": {"order_id": "gift_card_8765432"}}
    observation = jm.to_observation(look, result, step=1, catalog=router.catalog, context=ctx)
    assert observation.arguments == {"order_id": f"gift_card_{SECRET_MARKER}"} and not observation.vouches
    proposed = {"name": "refund_order",
                "arguments": {"order_id": "#W6390527", "payment_method_id": "gift_card_8765432"}}  # fmt: skip
    d = router.check(messages, proposed, context=ctx.model_copy(update={"observations": [observation]}), verify=False)
    assert (d.outcome, d.rule) == (Outcome.CLARIFY, "C1.check.ungrounded")
