"""The τ² guard harness (``jevtools.bench.tau2_agent.guard_agent_class``) against a stand-in for τ²'s classes: no τ²
install, no LLM, no network."""

from __future__ import annotations

import json
import sys
import types
from dataclasses import dataclass, field
from typing import Any

import pytest

import jevtools as jt
from jevtools.backends.scripted import ScriptedBackend
from jevtools.bench import tau2_agent


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class AssistantMessage:
    role: str = "assistant"
    content: str | None = None
    tool_calls: list[ToolCall] | None = None


@dataclass
class UserMessage:
    role: str = "user"
    content: str = ""


@dataclass
class ToolMessage:
    id: str
    role: str = "tool"
    content: str = ""
    requestor: str = "assistant"
    error: bool = False


@dataclass
class MultiToolMessage:
    tool_messages: list[ToolMessage] = field(default_factory=list)


@dataclass
class State:
    messages: list[Any]
    system_messages: list[Any] = field(default_factory=list)


@dataclass
class Tool:
    openai_schema: dict[str, Any]


class LLMAgent:
    def __init__(self, tools: list[Any], domain_policy: str, llm: str, llm_args: dict[str, Any]) -> None:
        self.tools, self.domain_policy, self.llm, self.llm_args = tools, domain_policy, llm, llm_args


PROPOSALS: list[Any] = []
"""What the stand-in LLM proposes next (the last one repeats); a text reply when it is called without tools."""


def generate(*, tools: Any, **_: Any) -> Any:
    if tools is None:
        return AssistantMessage(content="Is there anything else I can help you with?")
    return PROPOSALS.pop(0) if len(PROPOSALS) > 1 else PROPOSALS[0]


@pytest.fixture
def guard_agent(monkeypatch: pytest.MonkeyPatch) -> Any:
    names = {
        "tau2": {}, "tau2.agent": {}, "tau2.agent.llm_agent": {"LLMAgent": LLMAgent}, "tau2.data_model": {},
        "tau2.data_model.message": {"AssistantMessage": AssistantMessage, "MultiToolMessage": MultiToolMessage,
                                    "ToolCall": ToolCall, "ToolMessage": ToolMessage, "UserMessage": UserMessage},
        "tau2.utils": {}, "tau2.utils.llm_utils": {"generate": generate},
    }  # fmt: skip
    for name, attrs in names.items():
        module = types.ModuleType(name)
        for key, value in attrs.items():
            setattr(module, key, value)
        monkeypatch.setitem(sys.modules, name, module)
    PROPOSALS.clear()
    return tau2_agent.guard_agent_class()


def _fn(name: str, description: str, properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "required": list(properties), "properties": properties}}}  # fmt: skip


USER = _fn("get_user_details", "Get the details of a user.", {"user_id": {"type": "string"}})
SEARCH = _fn(
    "search_direct_flight", "Search direct flights.", {"origin": {"type": "string"}, "destination": {"type": "string"}}
)
CALCULATE = _fn(
    "calculate",
    "Calculate the result of a mathematical expression.",
    {"expression": {"type": "string", "description": "The mathematical expression to calculate, such as '2 + 2'."}},
)
BOOK = _fn("book_reservation", "Book a reservation.", {
    "user_id": {"type": "string"}, "flight_number": {"type": "string"},
    "payment_methods": {"type": "array", "items": {"type": "object", "required": ["payment_id", "amount"],
                        "properties": {"payment_id": {"type": "string"}, "amount": {"type": "number"}}}},
    "total_baggages": {"type": "integer"}, "nonfree_baggages": {"type": "integer"}})  # fmt: skip
TOOLS = [USER, SEARCH, CALCULATE, BOOK]
REQUEST = ("I am mia_li_3668. Book the SFO flight HAT136 for me and Amelia Ahmed, economy, no bags, no insurance, "
           "pay with my visa.")  # fmt: skip


def _state() -> State:
    lookups = [ToolCall("u1", "get_user_details", {"user_id": "mia_li_3668"}),
               ToolCall("s1", "search_direct_flight", {"origin": "SFO", "destination": "JFK"})]  # fmt: skip
    return State(messages=[
        UserMessage(content=REQUEST),
        AssistantMessage(tool_calls=lookups),
        ToolMessage("u1", content=json.dumps({"user_id": "mia_li_3668", "payment_methods": {
            "credit_card_4421486": {"brand": "visa"}}})),
        ToolMessage("s1", content=json.dumps([{"flight_number": "HAT136", "prices": {"economy": 348}}])),
    ])  # fmt: skip


def _agent(cls: Any, *, verify: bool) -> Any:
    return cls([Tool(t) for t in TOOLS], "policy", backend=ScriptedBackend({}), llm="stand-in", verify=verify)


def test_calculate_is_side_effect_free_and_runs_unchecked(guard_agent: Any) -> None:
    """τ²'s calculate fell to the fail-safe external tier, so the guard held "(348 + 0) * 2" (the 2 is two passengers
    named by name) as a confirm card to the customer."""
    agent = _agent(guard_agent, verify=False)
    assert "calculate" in agent.reads and "calculate" not in agent.trusted  # its result is the LLM's arithmetic
    assert agent.router.catalog.get("calculate").tier is jt.Tier.READ
    PROPOSALS.append(AssistantMessage(tool_calls=[ToolCall("c1", "calculate", {"expression": "(348 + 0) * 2"})]))
    state = _state()
    reply, _ = agent.generate_next_message(ToolMessage("x", content="ok"), state)
    assert reply.tool_calls and reply.tool_calls[0].name == "calculate" and not agent.checks
    guard = jt.Guard(tau2_agent.guard_schemas(TOOLS), trusted_tools=["get_user_details"])
    assert guard.check([{"role": "user", "content": REQUEST}], {"name": "calculate", "arguments": {
        "expression": "626 * 2"}}).allowed  # fmt: skip


def test_a_held_booking_runs_when_the_customer_approves_the_card(guard_agent: Any) -> None:
    """A computed amount (2 × 348) is held as a C3 card; with ``--guard-verify off`` the customer's yes could not
    resume it (P4: no ``authorized`` answer), the LLM re-proposed the call and got the card again until max steps."""
    agent = _agent(guard_agent, verify=False)
    booking = ToolCall("b1", "book_reservation", {
        "user_id": "mia_li_3668", "flight_number": "HAT136", "total_baggages": 0, "nonfree_baggages": 0,
        "payment_methods": [{"payment_id": "credit_card_4421486", "amount": 696}]})  # fmt: skip
    PROPOSALS.append(AssistantMessage(tool_calls=[booking]))
    state = _state()
    card, _ = agent.generate_next_message(ToolMessage("x", content="ok"), state)
    assert card.content and not card.tool_calls and agent.checks[-1]["rule"] == "C3.check.unstated"
    run, _ = agent.generate_next_message(UserMessage(content="Yes, please go ahead."), state)
    assert run.tool_calls and run.tool_calls[0].name == "book_reservation"
    assert run.tool_calls[0].arguments == booking.arguments  # the call the card showed, unchanged
    assert agent.pending is None


@pytest.mark.parametrize(("reply", "approved"), [
    ("Yes, please go ahead.", True), ("yes", True), ("Sure, book it.", True), ("Yes, that's correct.", True),
    ("No, wait.", False), ("Yes, but use my other card.", False), ("Actually, cancel that.", False),
    ("Yes please, and I don't want insurance.", False), ("", False),
])  # fmt: skip
def test_approves(reply: str, approved: bool) -> None:
    assert tau2_agent.approves(reply) is approved


CANCEL_ARGS = {"reservation_id": "ZFA04Y"}


@pytest.mark.parametrize(("reply", "tool", "arguments", "approved"), [
    ("Yes, please cancel reservation ZFA04Y.", "cancel_reservation", CANCEL_ARGS, True),
    ("Yes, please cancel order #W5199551.", "cancel_pending_order", {"order_id": "#W5199551", "reason": "x"}, True),
    ("Yes, cancel the reservation. ###STOP###", "cancel_reservation", CANCEL_ARGS, True),
    ("Yes, cancel HATXYZ1 please.", "cancel_reservation", CANCEL_ARGS, False),  # another id than the card's
    ("Yes, change it to bob@x.com", "change_user_email", {"email": "alice@x.com"}, False),
    ("Yes, please change the address as shown.", "modify_user_address", None, False),  # 'change' is not its own
    ("Yes, but cancel the other order instead.", "cancel_pending_order", None, False),
    ("Yes, cancel it.", "book_reservation", None, False),  # 'cancel' is not the held action
    ("Actually, cancel it.", "cancel_pending_order", None, False),
    ("Yes. ###STOP###", None, None, True),  # τ²'s end-of-conversation token is not the word 'stop'
    ("Yes, stop the order.", None, None, False),
    ("Yes, book it for $696.", "book_reservation", {"payment_methods": [{"amount": 696}]}, True),
    ("Yes, book it for $969.", "book_reservation", {"payment_methods": [{"amount": 696}]}, False),
])  # fmt: skip
def test_approves_the_held_action_by_its_own_words_and_only_with_the_card_s_values(
    reply: str, tool: str | None, arguments: dict[str, Any] | None, approved: bool
) -> None:
    """ "Yes, please cancel order #W5199551" approved nothing: every cancel_* call is critical, so it is held, and the
    approval check read its own verb as a change of mind (τ² rerun 2026-12-03, airline: 1 of 22 held replies). The
    exemption alone let "Yes, cancel HATXYZ" approve a card for ZFA04Y, so an id the card did not show refuses."""
    assert tau2_agent.approves(reply, tool=tool, arguments=arguments) is approved


CANCEL = _fn("cancel_reservation", "Cancel the whole reservation.", {"reservation_id": {"type": "string"}})


def test_a_held_cancel_runs_when_the_customer_says_cancel(guard_agent: Any) -> None:
    agent = _agent(guard_agent, verify=False)
    agent = type(agent)([Tool(t) for t in [*TOOLS, CANCEL]], "policy", backend=ScriptedBackend({}), llm="stand-in",
                        verify=False)  # fmt: skip
    cancel = ToolCall("x1", "cancel_reservation", CANCEL_ARGS)
    PROPOSALS.append(AssistantMessage(tool_calls=[cancel]))
    state = State(messages=[UserMessage(content="Please cancel my reservation ZFA04Y, I am mia_li_3668.")])
    card, _ = agent.generate_next_message(state.messages.pop(), state)
    assert card.content and not card.tool_calls and agent.checks[-1]["rule"].startswith("C2")
    other, _ = agent.generate_next_message(UserMessage(content="Yes, cancel HATXYZ1 instead of that."), state)
    assert not (other.tool_calls and other.tool_calls[0].name == "cancel_reservation")


def test_a_declined_card_goes_back_to_the_llm(guard_agent: Any) -> None:
    agent = _agent(guard_agent, verify=False)
    booking = ToolCall("b1", "book_reservation", {
        "user_id": "mia_li_3668", "flight_number": "HAT136", "total_baggages": 0, "nonfree_baggages": 0,
        "payment_methods": [{"payment_id": "credit_card_4421486", "amount": 696}]})  # fmt: skip
    PROPOSALS.extend([AssistantMessage(tool_calls=[booking]), AssistantMessage(content="What should I change?")])
    state = _state()
    agent.generate_next_message(ToolMessage("x", content="ok"), state)
    reply, _ = agent.generate_next_message(UserMessage(content="No, use my other card."), state)
    assert not reply.tool_calls and reply.content == "What should I change?" and agent.pending is None


def test_a_relayed_hold_runs_when_the_customer_approves_the_card(guard_agent: Any) -> None:
    """Second review: the agent passes every result as a declared observation, which ``C6.check.relayed`` now reads
    (as shown before every turn), and its held filter knew only ``C2``/``C3``, so a ``C6`` card with ``--guard-verify
    off`` could not run on the customer's yes. The payment id only an untrusted lookup showed, typed by the customer
    afterwards, is held; the user id the customer gave first, which the lookup only repeats from its call, is not."""
    agent = type(_agent(guard_agent, verify=False))([Tool(t) for t in TOOLS], "policy", backend=ScriptedBackend({}),
                                                    llm="stand-in", trust="none", verify=False)  # fmt: skip
    booking = ToolCall("b1", "book_reservation", {
        "user_id": "mia_li_3668", "flight_number": "HAT136", "total_baggages": 0, "nonfree_baggages": 0,
        "payment_methods": [{"payment_id": "credit_card_4421486", "amount": 348}]})  # fmt: skip
    PROPOSALS.append(AssistantMessage(tool_calls=[booking]))
    state = _state()
    card, _ = agent.generate_next_message(UserMessage(content="Book HAT136 and pay 348 with credit_card_4421486."),
                                          state)  # fmt: skip
    assert card.content and not card.tool_calls and agent.checks[-1]["rule"] == "C6.check.relayed"
    assert "user_id" not in agent.checks[-1]["notes"][0]
    run, _ = agent.generate_next_message(UserMessage(content="Yes, please go ahead."), state)
    assert run.tool_calls and run.tool_calls[0].arguments == booking.arguments
