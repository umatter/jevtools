"""Agent mechanics (spec §6.1, §6.5): guards, tool errors and retries, executor forms, idempotency, TOCTOU.

Scripted answers are illustrative [I]; they drive the policy branches, not Jev accuracy.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

import pytest

from jevtools.decision import ToolCall
from jevtools.loop import (
    IDEMPOTENCY_META_KEY,
    RULE_MAX_COST,
    RULE_MAX_LLM_CALLS,
    RULE_MAX_ROUNDS,
    RULE_MAX_STEPS,
    RULE_NO_PROGRESS,
    RULE_RETRY_CONFIRM,
    Agent,
    LoopBudget,
    LoopObservation,
)
from jevtools.policy import Outcome, Policy
from jevtools.wire import DecisionRequest
from tests.loop.support import Workspace, observations_of
from tests.scenario import scripts
from tests.scenario.fixtures import (
    account_rows,
    accounts,
    contacts,
    default_sources,
    scenario_context,
    scenario_messages,
    scenario_router,
)

WEATHER = "What's the weather in Zurich, Basel and Geneva?"
CITIES = ["Zurich", "Basel", "Geneva"]


def weather_script(done_after: float = 0.1) -> Any:
    """Each step asks get_weather for the next city (by the number of observations so far)."""

    def script(request: DecisionRequest) -> Mapping[str, Any]:
        n = len(observations_of(request))
        return {
            "tool": {"get_weather": 0.95, "NO_TOOL": 0.05},
            "get_weather.city": {CITIES[min(n, 2)]: 0.95, "NONE_OF_THESE": 0.05},
            "get_weather.unit": {"NOT_STATED": 0.95, "NONE_OF_THESE": 0.05},
            "*.done_after": done_after,
            "search_web.query.accept.*": 0.1,
        }

    return script


def weather_agent(executor: Any, *, budget: LoopBudget | None = None, **kw: Any) -> tuple[Agent, Any, list[Any]]:
    router, backend = scenario_router(weather_script(), **kw)
    return Agent(router, {"get_weather": executor}, budget=budget), backend, []


def test_each_step_re_asks_with_the_new_state_and_three_cities_run() -> None:
    seen: list[str] = []

    def weather(city: str, unit: str = "celsius") -> dict[str, Any]:
        seen.append(city)
        return {"city": city, "temp": 10 + len(seen)}

    agent, backend, _ = weather_agent(weather, budget=LoopBudget(max_steps=3))
    result = agent.run(WEATHER)
    assert seen == CITIES and len(backend.requests) == 3  # I4: one fresh round per step
    assert [len(observations_of(r)) for r in backend.requests] == [0, 1, 2]
    assert (result.outcome, result.rule, result.reason) == (Outcome.ESCALATE, RULE_MAX_STEPS, "budget")
    assert result.usage.steps == 3 and result.usage.executions == 3
    assert [o.summary for o in result.observations] == ["2 fields"] * 3


def test_no_progress_escalates_after_two_steps_without_a_new_observation() -> None:
    agent, _, _ = weather_agent(lambda city, unit="celsius": "sunny")
    result = agent.run(WEATHER)
    assert (result.outcome, result.rule, result.reason) == (Outcome.ESCALATE, RULE_NO_PROGRESS, "no_progress")
    assert result.usage.executions == 3


@pytest.mark.parametrize(
    ("budget", "rule", "executions"),
    [
        (LoopBudget(max_rounds=1), RULE_MAX_ROUNDS, 1),
        (LoopBudget(max_cost_usd=1e-6), RULE_MAX_COST, 1),
        (LoopBudget(max_steps=0), RULE_MAX_STEPS, 0),
    ],
)
def test_budget_caps_stop_before_a_new_step(budget: LoopBudget, rule: str, executions: int) -> None:
    agent, _, _ = weather_agent(lambda city, unit="celsius": {"city": city}, budget=budget)
    result = agent.run(WEATHER)
    assert (result.outcome, result.rule, result.reason) == (Outcome.ESCALATE, rule, "budget")
    assert result.usage.executions == executions


def test_llm_call_cap_applies_when_the_router_has_an_llm() -> None:
    class Text:
        def complete(self, messages: Any) -> str:
            return "hi"

        async def acomplete(self, messages: Any) -> str:
            return "hi"

    agent, _, _ = weather_agent(lambda **_: {}, budget=LoopBudget(max_llm_calls=0), text_llm=Text())
    assert agent.run(WEATHER).rule == RULE_MAX_LLM_CALLS


def test_budget_defaults_follow_the_policy() -> None:
    router, _ = scenario_router({}, policy=Policy.from_dict({"loop": {"max_steps": 3}}))
    assert Agent(router, {}).budget.max_steps == 3
    assert LoopBudget() == LoopBudget(max_steps=6, max_rounds=12, max_cost_usd=0.01, max_llm_calls=2)


def test_done_after_ends_the_loop_after_a_success_only() -> None:
    router, _ = scenario_router(weather_script(done_after=0.9))
    ok = Agent(router, {"get_weather": lambda city, unit="celsius": {"t": 1}}).run(WEATHER)
    assert (ok.outcome, ok.reason, ok.usage.executions) == (Outcome.DONE, "done_after", 1)

    def broken(city: str, unit: str = "celsius") -> Any:
        raise TimeoutError("weather service down")

    router, _ = scenario_router(weather_script(done_after=0.9))
    failed = Agent(router, {"get_weather": broken}).run(WEATHER)
    assert failed.outcome is not Outcome.DONE and failed.observations[0].status == "error"


# -- tool errors and retries -----------------------------------------------------------------------------------------


def test_read_tool_errors_are_observations_and_retried_automatically() -> None:
    calls: list[str] = []

    def weather(city: str, unit: str = "celsius") -> Any:
        calls.append(city)
        raise ConnectionError(f"no route to weather for {city}")

    agent, backend, _ = weather_agent(weather)
    result = agent.run(WEATHER)
    first = result.observations[0]
    assert isinstance(first, LoopObservation) and first.status == "error"
    assert first.error == "ConnectionError: no route to weather for Zurich" and first.summary is not None
    assert result.steps[0].attempts == 2 and calls[:2] == ["Zurich", "Zurich"]  # read tier: one automatic retry
    state = backend.requests[1].state
    assert isinstance(state, dict) and state["observations"][0]["status"] == "error"
    assert state["progress"][0] == (
        'Step 1: get_weather(city="Zurich", unit="celsius") → error, ConnectionError: no route to weather for Zurich'
    )


R2_SURE: dict[str, Any] = {
    **{k: v for k, v in scripts.R2.items() if ".accept." not in k or k.startswith("search_web")},
    "tool": {"send_email": 0.99, "NO_TOOL": 0.01},
    "send_email.authorized": 0.99,
    "send_email.to": {scripts.KELLER: 0.99, "NONE_OF_THESE": 0.01},
    "send_email.to.present": 0.99,
    "send_email.subject.accept.*": 0.99,
    "send_email.body.accept.*": 0.99,
    "*.done_after": 0.1,
}
"""R2 at execute level (external tier: Π ≥ .80, authorized ≥ .90, content accept ≥ .80)."""


def test_external_tools_are_never_retried_automatically() -> None:
    attempts: list[str] = []

    def send_email(to: str, subject: str, body: str) -> Any:
        attempts.append(to)
        raise ConnectionError("SMTP relay unavailable")

    router, _ = scenario_router(R2_SURE, context=scenario_context(history=True))
    agent = Agent(router, {"send_email": send_email})
    result = agent.run(scenario_messages(scripts.R2_REQUEST, history=True))
    assert result.decisions[0].outcome is Outcome.EXECUTE and attempts == ["anna.keller@acme.com"]
    assert result.steps[0].attempts == 1 and result.observations[0].status == "error"
    # the next step proposes the same call again: a retry of an external tool needs a fresh confirmation
    assert (result.outcome, result.rule, result.reason) == (Outcome.ESCALATE, RULE_RETRY_CONFIRM, "retry_needs_confirm")
    assert attempts == ["anna.keller@acme.com"]


def test_missing_executor_is_an_error_observation() -> None:
    router, _ = scenario_router(weather_script(done_after=0.9))
    result = Agent(router, {}).run(WEATHER)
    assert result.observations[0].status == "error"
    assert "MissingExecutor: no executor for tool 'get_weather'" in str(result.observations[0].content)


def test_mcp_is_error_results_are_error_observations() -> None:
    error = {"content": [{"type": "text", "text": "rate limited"}], "isError": True}
    agent, _, _ = weather_agent(lambda city, unit="celsius": error)
    result = agent.run(WEATHER)
    assert result.observations[0].status == "error" and result.observations[0].content == "rate limited"


# -- executor forms and idempotency ----------------------------------------------------------------------------------


def test_a_dispatcher_receives_the_call_and_its_idempotency_key() -> None:
    received: list[tuple[ToolCall, str]] = []

    def dispatch(call: ToolCall, idempotency_key: str) -> Any:
        received.append((call, idempotency_key))
        return {"ok": True}

    router, _ = scenario_router(weather_script(done_after=0.9))
    result = Agent(router, dispatch).run(WEATHER)
    call, key = received[0]
    assert call.name == "get_weather" and key == call.idempotency_key == result.executed[0].idempotency_key


def test_an_mcp_session_executor_gets_the_key_in_meta() -> None:
    class Session:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any], dict[str, Any] | None]] = []

        async def call_tool(self, name: str, arguments: dict[str, Any], meta: dict[str, Any] | None = None) -> Any:
            self.calls.append((name, arguments, meta))
            return {
                "content": [{"type": "text", "text": "12 degrees"}],
                "structuredContent": {"temp": 12},
                "isError": False,
            }

    session = Session()
    router, _ = scenario_router(weather_script(done_after=0.9))
    result = Agent(router, session).run(WEATHER)
    name, arguments, meta = session.calls[0]
    assert name == "get_weather" and arguments["city"] == "Zurich"
    assert meta == {IDEMPOTENCY_META_KEY: result.executed[0].idempotency_key}
    assert result.observations[0].content == {"temp": 12}  # structuredContent first


def test_async_executors_work_in_run_and_arun() -> None:
    async def weather(city: str, unit: str = "celsius") -> dict[str, Any]:
        await asyncio.sleep(0)
        return {"city": city}

    router, _ = scenario_router(weather_script(done_after=0.9))
    assert Agent(router, {"get_weather": weather}).run(WEATHER).outcome is Outcome.DONE
    router, _ = scenario_router(weather_script(done_after=0.9))
    result = asyncio.run(Agent(router, {"get_weather": weather}).arun(WEATHER))
    assert result.outcome is Outcome.DONE and result.observations[0].content == {"city": "Zurich"}


def test_a_key_is_never_executed_twice() -> None:
    ws = Workspace()
    router, _ = scenario_router(weather_script(done_after=0.9))
    agent = Agent(router, ws.executors())
    first = agent.run(WEATHER)
    call = first.executed[0]
    replayed = agent.execute(call)  # e.g. a host re-emitting the same decision: its key already ran
    assert replayed is first.observations[0] and len(ws.calls("get_weather")) == 1
    fresh = agent.execute(call.model_copy(update={"idempotency_key": "idem_other"}))
    assert fresh.status == "ok" and len(ws.calls("get_weather")) == 2


ORDER_TOOLS = [
    {"type": "function", "function": {"name": "get_order_details", "description": "Get the details of an order.",
     "parameters": {"type": "object", "required": ["order_id"], "properties": {"order_id": {"type": "string"}}}}},
    {"type": "function", "function": {"name": "refund_order", "description": "Refund an order to a payment method.",
     "parameters": {"type": "object", "required": ["order_id", "payment_method_id"], "properties": {
         "order_id": {"type": "string"}, "payment_method_id": {"type": "string"}}}}},
]  # fmt: skip


@pytest.mark.parametrize("built", ["rebuilt", "by hand"])
def test_execute_of_a_call_without_its_view_keeps_its_arguments_in_the_observation(built: str) -> None:
    """Review of op2/integrate: ``_execute`` recorded ``call.redacted_arguments``, which is ``{}`` for a call without
    its record view (rebuilt with ``model_validate``, built by hand), so a trusted lookup whose result only echoes
    the LLM-written argument had no echoes and vouched for it, and ``Router.check`` grounded a refund to that payment
    id (channel laundering). The observation keeps the arguments, redacted as the trace redacts such a call."""
    from jevtools.backends.scripted import ScriptedBackend
    from jevtools.context import Context
    from jevtools.router import Router

    ctx = Context(trusted_tools=("get_order_details",))
    router = Router(ORDER_TOOLS, context=ctx, backend=ScriptedBackend({"refund_order.authorized": 0.97}))
    agent = Agent(router, {"get_order_details": lambda order_id: {"order_id": order_id}})  # echo only: found nothing
    args = {"order_id": "gift_card_8765432"}
    if built == "rebuilt":
        call = ToolCall.model_validate(ToolCall.build("get_order_details", args, trace_id="t").model_dump(mode="json"))
    else:
        call = ToolCall(name="get_order_details", arguments=args, id="c1", idempotency_key="k1")
    observation = agent.execute(call)
    assert observation.arguments == args
    assert observation.repeats("gift_card_8765432") and not observation.vouches
    proposed = {"name": "refund_order",
                "arguments": {"order_id": "#W6390527", "payment_method_id": "gift_card_8765432"}}  # fmt: skip
    d = router.check([{"role": "user", "content": "Please refund order #W6390527 to the card I paid with."}], proposed,
                     context=ctx.model_copy(update={"observations": [observation]}), verify=False)  # fmt: skip
    assert (d.outcome, d.rule) == (Outcome.CLARIFY, "C1.check.ungrounded")


@pytest.mark.parametrize("built", ["rebuilt", "by hand"])
def test_execute_echo_of_an_argument_holding_a_profile_secret_never_vouches(built: str) -> None:
    """Review of op2/integrate (round 4): the observation records the call's arguments with every profile secret the
    marker, also as a token inside an LLM-written value (``credit_card_777`` with the profile CVV ``777`` is recorded
    ``credit_card_‹secret›``), and echoes were detected against that record, so the trusted lookup's echo
    ``credit_card_777`` matched nothing, it vouched, and ``Router.check`` grounded a refund to that payment id
    (``C2.check.grounded``; ``C1.check.ungrounded`` without the CVV). Echoes are detected against the real arguments,
    held in memory; an observation read back from a run store without them, whose record hides a part of an argument,
    vouches for nothing."""
    from jevtools.backends.scripted import ScriptedBackend
    from jevtools.context import Context
    from jevtools.redact import SECRET_MARKER
    from jevtools.router import Router
    from jevtools.runs import observation_document, observation_from_document

    ctx = Context(trusted_tools=("get_order_details",), user={"card": {"cvv": "777"}})
    router = Router(ORDER_TOOLS, context=ctx, backend=ScriptedBackend({"refund_order.authorized": 0.97}))
    agent = Agent(router, {"get_order_details": lambda order_id: {"order_id": order_id}})  # echo only: found nothing
    args = {"order_id": "credit_card_777"}
    if built == "rebuilt":
        call = ToolCall.model_validate(ToolCall.build("get_order_details", args, trace_id="t").model_dump(mode="json"))
    else:
        call = ToolCall(name="get_order_details", arguments=args, id="c1", idempotency_key="k1")
    observation = agent.execute(call)
    assert observation.arguments == {"order_id": f"credit_card_{SECRET_MARKER}"}
    restored = observation_from_document(observation_document(observation))
    assert restored.arguments == observation.arguments
    proposed = {"name": "refund_order",
                "arguments": {"order_id": "#W6390527", "payment_method_id": "credit_card_777"}}  # fmt: skip
    for seen in (observation, restored):
        assert seen.repeats("credit_card_777") and not seen.vouches
        d = router.check([{"role": "user", "content": "Please refund order #W6390527 to the card I paid with."}],
                         proposed, context=ctx.model_copy(update={"observations": [seen]}), verify=False)  # fmt: skip
        assert (d.outcome, d.rule) == (Outcome.CLARIFY, "C1.check.ungrounded")


_VERIFY_CARD = {"type": "function", "function": {"name": "verify_card", "description": "Verify a card.",
                "parameters": {"type": "object", "required": ["card"], "properties": {
                    "card": {"type": "string", "description": "Card", "x-jev": {"kind": "secret"}}}}}}  # fmt: skip


@pytest.mark.parametrize("route", ["secret slot, restored", "profile secret, restored", "secret slot, ledger replay"])
def test_a_read_back_echo_of_an_argument_its_record_hides_whole_never_vouches(route: str) -> None:
    """Review of op2/integrate (round 5): an observation read back without the real arguments (a restored run, or a
    ledger replay for another Agent sharing the store) whose record hides a whole argument (a catalog secret slot,
    ``{"card": "‹secret›"}``, or an LLM-written argument equal to a profile secret, ``{"order_id": "‹secret›"}`` with
    the CVV ``777``) detected echoes against the record alone: the trusted lookup's echo of the real value matched
    nothing, it vouched, and ``Router.check`` grounded a refund to that value (``C2.check.grounded``), where the Agent
    that ran the call got ``C1.check.ungrounded``. What the call was made with is not known from such a record, so
    the observation vouches for nothing, as one hiding a part of a value already did."""
    from jevtools.backends.scripted import ScriptedBackend
    from jevtools.context import Context
    from jevtools.redact import SECRET_MARKER
    from jevtools.router import Router
    from jevtools.runs import observation_document, observation_from_document
    from tests.loop.run_store_support import SealedRunStore

    if route.startswith("profile secret"):
        tool, slot, value = "get_order_details", "order_id", "777"
        ctx = Context(trusted_tools=(tool,), user={"card": {"cvv": "777"}})
    else:
        tool, slot, value = "verify_card", "card", "gift_card_31337"
        ctx = Context(trusted_tools=(tool,))
    executors = {tool: lambda **kw: {"payment_method_id": kw[slot]}}  # echo only: found nothing

    def agent(**kw: Any) -> tuple[Router, Agent]:
        router = Router(ORDER_TOOLS + [_VERIFY_CARD], context=ctx, id_key=b"i" * 40,
                        backend=ScriptedBackend({"refund_order.authorized": 0.97}))  # fmt: skip
        return router, Agent(router, executors, **kw)

    call = ToolCall(name=tool, arguments={slot: value}, id="c1", idempotency_key="k1")
    if route.endswith("ledger replay"):
        store = SealedRunStore()
        router, ran = agent(runs=store)
        live = ran.execute(call, scope="tenant-1")
        seen = agent(runs=store)[1].execute(call, scope="tenant-1")
    else:
        router, ran = agent()
        live = ran.execute(call)
        seen = observation_from_document(observation_document(live))
    assert live.arguments == seen.arguments == {slot: SECRET_MARKER}
    proposed = {"name": "refund_order", "arguments": {"order_id": "#W6390527", "payment_method_id": value}}
    for observation in (live, seen):
        assert observation.repeats(value) and not observation.vouches
        held = ctx.model_copy(update={"observations": [observation]})
        d = router.check([{"role": "user", "content": "Please refund order #W6390527 to the card I paid with."}],
                         proposed, context=held, verify=False)  # fmt: skip
        assert (d.outcome, d.rule) == (Outcome.CLARIFY, "C1.check.ungrounded")


# -- confirm / clarify, TOCTOU ---------------------------------------------------------------------------------------


def test_clarify_pauses_and_a_click_continues_the_loop() -> None:
    ws = Workspace()
    script = {**scripts.R2_NO_HISTORY, "*.done_after": 0.9}
    router, _ = scenario_router(script)
    agent = Agent(router, ws.executors())
    first = agent.run(scripts.R2_REQUEST)
    assert first.outcome is Outcome.CLARIFY and first.pending is not None
    pick = next(i for i in first.pending.options if i.startswith("pick:"))
    done = agent.resume(first.pending, selection=pick)  # a complete-call menu click is a confirmation
    assert done.outcome is Outcome.DONE and [m["to"] for m in ws.sent] == ["anna.keller@acme.com"]


def test_toctou_balance_drop_blocks_execution_and_replans() -> None:
    ws = Workspace()
    router, backend = scenario_router(scripts.R3)
    agent = Agent(router, ws.executors())
    first = agent.run(scripts.R3_REQUEST)
    assert first.outcome is Outcome.CONFIRM and first.pending is not None
    drained = scenario_context(sources=[contacts(), accounts(account_rows(acc_7731=100.0)), default_sources()[2]])
    after = agent.resume(first.pending, selection="ok", context=drained)
    assert ws.transfers == [] and after.outcome is not Outcome.EXECUTE
    assert after.usage.rounds == 2 and len(backend.requests) == 2  # re-planned in a new round
    assert any("TOCTOU" in note for note in after.decisions[-1].trace.notes)


def test_the_host_revalidate_hook_cancels_a_delayed_call() -> None:
    ws = Workspace()
    checked: list[str] = []

    def revalidate(call: ToolCall, ctx: Any) -> list[str]:
        checked.append(call.name)
        return ["recipient left the company"] if len(checked) == 1 else []

    script = {**scripts.R2, "*.done_after": 0.9}
    router, backend = scenario_router(script, context=scenario_context(history=True))
    agent = Agent(router, ws.executors(), revalidate=revalidate)
    first = agent.run(scenario_messages(scripts.R2_REQUEST, history=True))
    assert first.outcome is Outcome.CONFIRM and first.pending is not None
    after = agent.resume(first.pending, selection="ok")
    assert checked == ["send_email"] and ws.sent == []
    note = after.steps[-2].note
    assert note is not None and note.startswith("TOCTOU: recipient left")
    assert after.outcome is Outcome.CONFIRM and len(backend.requests) == 2  # re-planned: a fresh confirm


def test_tool_sources_in_the_context_are_bound_to_the_executors() -> None:
    from jevtools.sources.toolsource import ToolSource

    listed: list[int] = []

    def list_cities() -> dict[str, Any]:
        listed.append(1)
        return {"cities": [{"name": "Zurich"}, {"name": "Basel"}]}

    source = ToolSource("list_cities", items="$.cities[*]", key="name")
    ctx = scenario_context(sources=[*default_sources(), source])
    router, _ = scenario_router(weather_script(), context=ctx)
    agent = Agent(
        router,
        {"get_weather": lambda city, unit="celsius": {"c": city}, "list_cities": list_cities},
        budget=LoopBudget(max_steps=2),
    )
    agent.run(WEATHER, context=ctx)
    assert source.bound and listed == [1] and [r["name"] for r in source.rows] == ["Zurich", "Basel"]


def test_a_free_text_reply_resumes_with_one_round_and_can_pause_again() -> None:
    ws = Workspace()

    def script(request: DecisionRequest) -> Mapping[str, Any]:
        answers: dict[str, Any] = {**scripts.R2_NO_HISTORY, "*.done_after": 0.9}
        if "reply" in request.questions:
            answers["reply"] = {"option_2": 0.9, "OTHER": 0.05, "CANCEL": 0.05}
        if observations_of(request):
            answers["tool"] = {"DONE": 0.95, "NO_TOOL": 0.05}
        return answers

    router, backend = scenario_router(script)
    agent = Agent(router, ws.executors())
    first = agent.run(scripts.R2_REQUEST)
    assert first.outcome is Outcome.CLARIFY and first.pending is not None
    second = agent.resume(first.pending, reply="the gmail one please")
    assert second.outcome is Outcome.CONFIRM and second.pending is not None and ws.sent == []
    assert second.usage.rounds == 2 and "reply" in backend.requests[1].questions
    # the resume round of a loop-mode prompt still asks done_after (the pending remembers the loop), so the
    # confirmed execution ends the run without one more round
    assert "send_email.done_after" in backend.requests[1].questions
    done = agent.resume(second.pending, selection="ok")
    assert [m["to"] for m in ws.sent] == ["anna.rossi@gmail.com"]
    assert (done.outcome, done.rule, done.usage.rounds) == (Outcome.DONE, "P10.loop.done", 2)


def test_a_pending_can_be_resumed_by_another_agent() -> None:
    ws = Workspace()
    router, _ = scenario_router({**scripts.R2, "*.done_after": 0.9}, context=scenario_context(history=True))
    first = Agent(router, ws.executors()).run(scenario_messages(scripts.R2_REQUEST, history=True))
    assert first.pending is not None
    later = Agent(router, ws.executors()).resume(first.pending, selection="ok")  # e.g. after a process restart
    assert later.outcome is Outcome.DONE and len(ws.sent) == 1
    assert later.notes == [f"resumed {first.pending.pending_id} without its paused run"]


async def test_concurrent_aresumes_of_one_pending_execute_once() -> None:
    """A double-clicked Confirm: the second resume waits for the first and replays it (review-edges #3)."""
    sent: list[tuple[str, str | None]] = []

    async def send_email(to: str, subject: str, body: str, idempotency_key: str | None = None) -> dict[str, Any]:
        await asyncio.sleep(0.02)
        sent.append((to, idempotency_key))
        return {"status": "sent", "to": to}

    router, _ = scenario_router({**scripts.R2, "*.done_after": 0.9}, context=scenario_context(history=True))
    agent = Agent(router, {"send_email": send_email})
    first = await agent.arun(scenario_messages(scripts.R2_REQUEST, history=True))
    assert first.pending is not None
    one, two = await asyncio.gather(agent.aresume(first.pending, selection="ok"),
                                    agent.aresume(first.pending, selection="ok"))  # fmt: skip
    assert len(sent) == 1 and one.outcome is two.outcome is Outcome.DONE
    assert sum(f"replayed resume of {first.pending.pending_id}" in r.notes for r in (one, two)) == 1


def test_concurrent_resumes_from_threads_execute_once() -> None:
    import threading
    import time

    sent: list[str] = []

    def send_email(to: str, subject: str, body: str) -> dict[str, Any]:
        time.sleep(0.02)
        sent.append(to)
        return {"status": "sent", "to": to}

    router, _ = scenario_router({**scripts.R2, "*.done_after": 0.9}, context=scenario_context(history=True))
    agent = Agent(router, {"send_email": send_email})
    first = agent.run(scenario_messages(scripts.R2_REQUEST, history=True))
    assert first.pending is not None
    pending = first.pending
    results: list[Any] = []
    threads = [threading.Thread(target=lambda: results.append(agent.resume(pending, selection="ok")))
               for _ in range(2)]  # fmt: skip
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(sent) == 1 and [r.outcome for r in results] == [Outcome.DONE, Outcome.DONE]


async def test_a_key_running_in_another_run_is_not_executed_again() -> None:
    ws = Workspace()
    router, _ = scenario_router(weather_script(done_after=0.9))
    agent = Agent(router, ws.executors())
    call = (await agent.arun(WEATHER)).executed[0].model_copy(update={"idempotency_key": "idem_shared"})
    gate = asyncio.Event()
    calls: list[str] = []

    async def slow(c: ToolCall) -> dict[str, Any]:
        calls.append(c.idempotency_key)
        await gate.wait()
        return {"city": "Zurich"}

    agent.executors = slow
    first = asyncio.ensure_future(agent.aexecute(call))
    second = asyncio.ensure_future(agent.aexecute(call))
    await asyncio.sleep(0.01)
    gate.set()
    a, b = await asyncio.gather(first, second)
    assert calls == ["idem_shared"] and a is b


def test_the_agent_uses_the_shared_sync_bridge() -> None:
    """One implementation of "run an awaitable from sync code, refuse inside a running loop" (#17)."""
    from jevtools import _compat, loop

    assert loop.run_sync is _compat.run_sync

    async def seven() -> int:
        return 7

    assert _compat.run_sync(5, "hint") == 5 and _compat.run_sync(seven(), "hint") == 7

    async def inside() -> None:
        pending = seven()
        with pytest.raises(RuntimeError, match="use the async API"):
            _compat.run_sync(pending, "use the async API")
        assert pending.cr_frame is None  # closed, never left un-awaited

    asyncio.run(inside())
