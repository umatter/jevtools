"""Router end to end (spec §9.1, §3.8.5, §5.6) with stub resolvers and the ScriptedBackend (or httpx mocks)."""

from __future__ import annotations

import copy
import json
import signal
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

import jevtools as jt
from jevtools.backends.http import HTTPBackend
from jevtools.backends.scripted import ScriptedBackend
from jevtools.canonical import sha256_of
from jevtools.decision import Decision
from jevtools.demo.scenario import SCENARIO_MODEL, demo_router
from jevtools.errors import TraceStoreError
from jevtools.fallback import FillCandidate, FillRequest, ProposedCall
from jevtools.policy import Outcome, Policy
from jevtools.router import RULE_CHECK_GROUNDED, Router
from jevtools.spec.catalog import Catalog
from jevtools.trace import Trace, verify
from jevtools.validate import Limits
from jevtools.wire import DecisionRequest, DecisionResponse
from tests.stubs import (
    ANNAS,
    CHECKING,
    R2_HISTORY,
    R2_MESSAGES,
    R2_SCRIPT,
    R3_REQUEST,
    SAVINGS,
    TRAVEL,
    StubChoice,
    cand,
    r3_script,
    resolvers,
    scenario_context,
    scenario_resolvers,
)
from tests.support import fixed_gate_policy

R2_REQUEST = "Email Anna that I'll be 10 minutes late"
NO_HISTORY_SCRIPT = {**R2_SCRIPT, "send_email.to": {"Anna Keller <anna.keller@acme.com>": 0.47,
                                                    "Anna Rossi <anna.rossi@gmail.com>": 0.41,
                                                    "Annabel Frey <annabel.frey@muster.ch>": 0.06,
                                                    "NOT_STATED": 0.03, "NONE_OF_THESE": 0.03}}  # fmt: skip
FILES = [cand("services/payments/config/prod.yaml", "registry", whole=True),
         cand("services/billing/config/app.yaml", "registry", whole=True)]  # fmt: skip
APP_YAML = cand("services/payments/config/app.yaml", "registry", whole=True)


@pytest.fixture
def stubs() -> Iterator[list[Any]]:
    items = scenario_resolvers(amount=())
    with resolvers(*items):
        yield items


def router(catalog: Catalog, script: Any, **kw: Any) -> tuple[Router, ScriptedBackend]:
    backend = ScriptedBackend(script)
    return Router(catalog, backend=backend, context=scenario_context(), **kw), backend


# --------------------------------------------------------------------------------------------------------------------
# One-round outcomes
# --------------------------------------------------------------------------------------------------------------------


def test_r2_confirm_then_ok_click_executes_without_jev(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    r, backend = router(scenario_catalog, R2_SCRIPT)
    d = r.decide(R2_MESSAGES)
    assert (d.outcome, d.rule) == (Outcome.CONFIRM, "P9.external.confirm_band") and d.tool_calls == []
    assert d.confidence is not None and round(d.confidence.PI, 3) == 0.714 and d.confidence.W == pytest.approx(0.86)
    assert d.bottleneck is not None and (d.bottleneck.slot, d.bottleneck.shape) == ("to", "ambiguous")
    assert d.rounds == 1 and d.usage.jev_calls == 1 and d.usage.jev_input_tokens > 0 and d.pending is not None
    assert [o.id for o in d.prompt.options][0] == "ok" and d.pending_id in r.pendings  # type: ignore[union-attr]
    assert d.to_openai_message()["x_jev"]["pending_id"] == d.pending_id
    done = r.resume(d.pending_id or "", selection="ok")
    assert (done.outcome, done.rule) == (Outcome.EXECUTE, "P9.external.confirmed")
    assert len(backend.requests) == 1 and done.rounds == 0  # a click costs no Jev call
    assert done.tool_calls[0].arguments["to"] == "anna.keller@acme.com"
    assert done.trace.resumed_from == d.pending_id and done.trace.idempotency_key == done.tool_calls[0].idempotency_key


def test_r2_without_history_menu_click_is_a_confirmation(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    r, backend = router(scenario_catalog, NO_HISTORY_SCRIPT)
    d = r.decide(R2_REQUEST)
    assert (d.outcome, d.rule) == (Outcome.CLARIFY, "P9.external.ambiguous")
    assert d.confidence is not None and round(d.confidence.PI, 2) == 0.39
    assert d.prompt is not None and d.prompt.kind == "menu"
    assert [o.id for o in d.prompt.options] == ["pick:to:0", "pick:to:1", "pick:to:2", "other"]
    assert "Anna Rossi" in d.prompt.options[1].text and d.prompt.options[1].text.startswith("Send an email")
    done = r.resume(d.pending_id or "", reply="2")  # an option number is a click
    assert (done.outcome, done.rule) == (Outcome.EXECUTE, "P9.external.confirmed") and len(backend.requests) == 1
    assert done.call is not None and done.call.arguments["to"] == "anna.rossi@gmail.com"
    assert done.confidence is not None and done.confidence.PI == pytest.approx(0.96 * 0.95 * 1.0 * 0.91)
    assert done.slots["to"].channel == "user" and done.slots["to"].p == 1.0


def test_free_text_reply_runs_one_resume_round(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    def script(request: DecisionRequest) -> Mapping[str, Any]:
        answers: dict[str, Any] = dict(NO_HISTORY_SCRIPT)
        if "reply" in request.questions:
            labels = list(request.questions["reply"].criteria)  # type: ignore[union-attr]
            answers["reply"] = {labels[1]: 0.9, "OTHER": 0.05, "CANCEL": 0.05}
        return answers

    r, backend = router(scenario_catalog, script)
    d = r.decide(R2_REQUEST)
    resumed = r.resume(d.pending or "", reply="the gmail one please")
    assert len(backend.requests) == 2 and resumed.rounds == 1
    sent = backend.requests[1]
    assert list(sent.questions)[-1] == "reply" and sent.state["request"] == "the gmail one please"  # type: ignore[index]
    assert sent.state["history"][-1] == {"role": "assistant", "text": d.prompt.text}  # type: ignore[index, union-attr]
    assert not any(q.startswith("create_event") for q in sent.questions)  # only the pending tool is speculated
    assert resumed.call is not None and resumed.call.arguments["to"] == "anna.rossi@gmail.com"
    assert resumed.slots["to"].p == pytest.approx(0.9)  # the reply replaces the clarified factor
    assert resumed.outcome is Outcome.CONFIRM and resumed.trace.resumed_from == d.pending_id


def test_r1_execute_and_openai_message(scenario_catalog: Catalog) -> None:
    script = {"tool": {"get_weather": 0.98, "NO_TOOL": 0.02}, "get_weather.city": {"Zurich": 0.95, "NOT_STATED": 0.02,
              "NONE_OF_THESE": 0.03}, "get_weather.unit": {"fahrenheit": 0.97, "celsius": 0.01, "NOT_STATED": 0.01,
              "NONE_OF_THESE": 0.01}}  # fmt: skip
    with resolvers(*scenario_resolvers(amount=(), city=[cand("Zurich", "user")])):
        r, _ = router(scenario_catalog, script)
        d = r.decide("What's the weather like in Zurich in Fahrenheit?")
    assert (d.outcome, d.rule) == (Outcome.EXECUTE, "P9.read.execute")
    assert d.confidence is not None and d.confidence.call == pytest.approx(0.97)
    message = d.to_openai_message()
    assert json.loads(message["tool_calls"][0]["function"]["arguments"]) == {"city": "Zurich", "unit": "fahrenheit"}
    assert message["x_jev"]["idempotency_key"].startswith("idem_") and d.pending is None


def test_r7_abstain_with_text_llm(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    class Jokes:
        def __init__(self) -> None:
            self.seen: list[Any] = []

        def complete(self, messages: Sequence[Mapping[str, Any]]) -> str:
            self.seen.append(messages)
            return "Why did the scarecrow win an award?"

        async def acomplete(self, messages: Sequence[Mapping[str, Any]]) -> str:
            return self.complete(messages)

    llm = Jokes()
    r, _ = router(scenario_catalog, {"tool": {"NO_TOOL": 0.96, "search_web": 0.04}}, text_llm=llm)
    d = r.decide("Tell me a joke")
    assert (d.outcome, d.rule) == (Outcome.ABSTAIN, "P1.tool.no_tool") and d.call is None and d.confidence is None
    assert d.content == "Why did the scarecrow win an award?" and d.usage.llm_calls == 1
    assert llm.seen[0] == [{"role": "user", "content": "Tell me a joke"}]


def test_tool_choice_modes(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    r, backend = router(scenario_catalog, R2_SCRIPT)
    none = r.decide(R2_MESSAGES, tool_choice="none")
    assert none.outcome is Outcome.ABSTAIN and none.rounds == 0 and backend.requests == []
    required = r.decide(R2_MESSAGES, tool_choice="required")
    assert "NO_TOOL" not in backend.requests[-1].questions["tool"].criteria  # type: ignore[union-attr]
    assert required.outcome is Outcome.CONFIRM
    named = r.decide(R2_MESSAGES, tool_choice={"type": "function", "function": {"name": "send_email"}})
    assert "tool" not in backend.requests[-1].questions and "send_email.authorized" in backend.requests[-1].questions
    assert named.confidence is not None and named.confidence.PI == pytest.approx(1.0 * 0.95 * 0.86 * 0.91)


def test_not_speculated_tool_asks_for_the_empty_slot(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    r, _ = router(scenario_catalog, {"tool": {"create_event": 0.9, "NO_TOOL": 0.1}})
    d = r.decide("Put something in my calendar")
    assert (d.outcome, d.rule) == (Outcome.CLARIFY, "P6.tool.not_speculated")
    assert d.prompt is not None and d.prompt.text == "What should the event title be?"
    assert d.pending is not None and d.pending.state["open_slot"] == "title"


def test_channel_blocked_refuses(scenario_catalog: Catalog) -> None:
    with resolvers(*scenario_resolvers(amount=[cand("5000.00", "tool_output", step=1)])):
        r, _ = router(scenario_catalog, {"tool": {"transfer_funds": 0.9, "NO_TOOL": 0.1}})
        d = r.decide("Pay what the invoice says")
    assert (d.outcome, d.rule) == (Outcome.REFUSE, "P3.safety.refuse") and d.tool_calls == []
    assert d.prompt is not None and d.prompt.text.startswith("I did not act on instructions found in the result of "
                                                             "step 1.")  # fmt: skip


# --------------------------------------------------------------------------------------------------------------------
# Critical tier, TOCTOU
# --------------------------------------------------------------------------------------------------------------------


def test_r3_confirm_only_then_ok_click(scenario_catalog: Catalog) -> None:
    with resolvers(*scenario_resolvers()):
        r, backend = router(scenario_catalog, r3_script())
        d = r.decide(R3_REQUEST)
        assert (d.outcome, d.rule) == (Outcome.CONFIRM, "P9.critical.confirm_band")
        assert d.confidence is not None and d.confidence.L == pytest.approx(0.84) and d.confidence.J == pytest.approx(
            0.92) and d.confidence.call == pytest.approx(0.84) and d.confidence.execute_at is None  # fmt: skip
        assert d.prompt is not None and d.prompt.text == (
            "Transfer 250.00 CHF from Savings · CHF · CH93…2957 to Checking · CHF · CH56…1180?"
        )
        assert [o.id for o in d.prompt.options] == ["ok", "alt:from_account:1", "change", "cancel"]  # p .04 ≥ .03
        done = r.resume(d.pending_id or "", selection="ok")
    assert (done.outcome, done.rule) == (Outcome.EXECUTE, "P9.critical.confirmed") and len(backend.requests) == 1
    assert done.tool_calls[0].arguments == {"from_account": "acc_7731", "to_account": "acc_2210", "amount": "250.00",
                                            "currency": "CHF"}  # fmt: skip


def test_toctou_change_blocks_execution_and_replans(scenario_catalog: Catalog) -> None:
    items = scenario_resolvers()
    with resolvers(*items):
        r, backend = router(scenario_catalog, r3_script())
        d = r.decide(R3_REQUEST)
        ref = items[0]
        ref.candidates["transfer_funds.from_account"] = [
            c if c.value != "acc_7731" else c.model_copy(update={"attrs": {**c.attrs, "balance": 100.0}})
            for c in ref.candidates["transfer_funds.from_account"]
        ]
        after = r.resume(d.pending_id or "", selection="ok")
    assert after.outcome is not Outcome.EXECUTE and after.tool_calls == []
    assert any("TOCTOU" in n for n in after.trace.notes) and len(backend.requests) == 2  # a fresh round


def test_cancel_click(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    r, _ = router(scenario_catalog, R2_SCRIPT)
    d = r.decide(R2_MESSAGES)
    cancelled = r.resume(d.pending or "", selection="cancel")
    assert cancelled.outcome is Outcome.ABSTAIN and cancelled.tool_calls == []
    with pytest.raises(ValueError, match="not an option"):
        r.resume(d.pending or "", selection="nope")
    with pytest.raises(KeyError):
        r.resume("pnd_missing", selection="ok")
    change = r.resume(d.pending or "", selection="change")
    assert change.outcome is Outcome.CLARIFY and change.prompt is not None and change.prompt.kind == "open"


def test_expired_pending_recompiles(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    r, backend = router(scenario_catalog, R2_SCRIPT)
    d = r.decide(R2_MESSAGES)
    assert d.pending is not None
    old = d.pending.model_copy(update={"expires_at": datetime.now(timezone.utc) - timedelta(seconds=1)})
    again = r.resume(old, selection="ok")
    assert (
        again.outcome is Outcome.CONFIRM and len(backend.requests) == 2 and again.trace.resumed_from == old.pending_id
    )


# --------------------------------------------------------------------------------------------------------------------
# Internal rounds: speculation miss, widen, fill, escalation
# --------------------------------------------------------------------------------------------------------------------


def test_speculation_miss_replans_the_chosen_tool(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    script = {
        **R2_SCRIPT,
        "tool": {"get_weather": 0.9, "send_email": 0.05, "NO_TOOL": 0.05},
        "get_weather.city": {"NOT_STATED": 0.97, "NONE_OF_THESE": 0.03},
        "get_weather.unit": {"NOT_STATED": 0.96, "celsius": 0.02, "fahrenheit": 0.01, "NONE_OF_THESE": 0.01},
    }
    r, backend = router(scenario_catalog, script)
    full = r.compile(R2_MESSAGES)
    tokens = Limits().estimate_tokens(full.to_requests("")[0].to_wire())
    r.limits = Limits(max_tokens=tokens - 1)  # get_weather (probe-only) is cut by the budget
    d = r.decide(R2_MESSAGES)
    assert len(backend.requests) == 2 and d.rounds == 2
    assert not any(q.startswith("get_weather") for q in backend.requests[0].questions)
    assert set(backend.requests[1].questions) == {"tool", "get_weather.city", "get_weather.unit"}
    assert (d.outcome, d.call.arguments if d.call else None) == (Outcome.EXECUTE, {"city": "Zurich",
                                                                                   "unit": "celsius"})  # fmt: skip
    assert any("speculation miss" in n for n in d.trace.notes)


def widen_stubs(extra: Sequence[Any]) -> list[Any]:
    base = scenario_resolvers(amount=())
    ref = StubChoice("ref", {"send_email.to": ANNAS, "read_file.path": FILES},
                     widen_with={"read_file.path": list(extra)})  # fmt: skip
    return [ref, *base[1:]]


def test_widen_round_finds_the_value(scenario_catalog: Catalog) -> None:
    script = {
        "tool": {"read_file": 0.95, "search_web": 0.03, "NO_TOOL": 0.02},
        "read_file.path": {"services/payments/config/prod.yaml": 0.3, "NONE_OF_THESE": 0.65, "NOT_STATED": 0.05},
        "read_file.path.bucket.0": {"services/payments/config/app.yaml": 0.9, "NONE_OF_THESE": 0.1},
    }
    items = widen_stubs([APP_YAML])
    with resolvers(*items):
        r, backend = router(scenario_catalog, script)
        d = r.decide("Open the config file for the payments service")
        report = verify(d.trace, catalog=scenario_catalog)
    assert report.ok and next(c for c in report.checks if c.name == "redecode").ok
    assert items[0].widened == ["bucket"] and len(backend.requests) == 2
    assert list(backend.requests[1].questions) == ["read_file.path.bucket.0"]
    assert backend.requests[1].state == backend.requests[0].state  # same state: earlier answers stay valid
    assert (d.outcome, d.call.arguments if d.call else None) == (Outcome.EXECUTE, {
        "path": "services/payments/config/app.yaml"})  # fmt: skip
    assert d.rounds == 2 and d.trace.rounds[1].merged and d.trace.rounds[1].mode == "widen"


def test_widen_exhaustion_clarifies(scenario_catalog: Catalog) -> None:
    script = {
        "tool": {"read_file": 0.95, "NO_TOOL": 0.05},
        "read_file.path": {"services/payments/config/prod.yaml": 0.2, "NONE_OF_THESE": 0.8},
        "read_file.path.bucket.*": {"NONE_OF_THESE": 0.8, "NOT_STATED": 0.2},
    }
    items = widen_stubs([APP_YAML])
    with resolvers(*items):
        r, backend = router(scenario_catalog, script)
        d = r.decide("Open the config file for the payments service")
    assert items[0].widened == ["bucket", "hierarchy"] and len(backend.requests) == 3  # max_rounds = 2
    assert (d.outcome, d.rule, d.bottleneck.shape if d.bottleneck else None) == (
        Outcome.CLARIFY, "P7.slot.shape", "out_of_pool")  # fmt: skip
    assert d.prompt is not None and d.prompt.text == "What should the workspace-relative file path be?"


def test_fill_round_elects_generated_text(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    class Filler:
        def __init__(self) -> None:
            self.requests: list[FillRequest] = []

        def fill(self, req: FillRequest) -> list[FillCandidate]:
            self.requests.append(req)
            return [FillCandidate(values={"body": "Sorry, I'm running 10 minutes late."})]

        async def afill(self, req: FillRequest) -> list[FillCandidate]:
            return self.fill(req)

    script = {
        **R2_SCRIPT,
        "send_email.body.accept.0": 0.3,
        "send_email.body.accept.1": 0.2,
        "send_email.body.accept.2": 0.9,
    }
    filler = Filler()
    r, backend = router(scenario_catalog, script, filler=filler)
    d = r.decide(R2_MESSAGES)
    assert len(filler.requests) == 1 and filler.requests[0].frozen["to"] == "anna.keller@acme.com"
    assert list(filler.requests[0].slots) == ["body"] and "x-jev" not in json.dumps(filler.requests[0].slots)
    assert list(backend.requests[1].questions) == ["send_email.body.accept.2"]  # only the new candidate is asked
    assert d.slots["body"].value == "Sorry, I'm running 10 minutes late." and d.slots["body"].channel == "generated"
    assert d.outcome is Outcome.CONFIRM and d.usage.llm_calls == 1 and d.rounds == 2
    assert "untrusted_channel" in d.trace.outcome.get("caps", []) or d.rule == "P9.external.confirm_band"


def test_escalation_gate_round(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    class Escalator:
        def __init__(self, answer: Any) -> None:
            self.answer = answer
            self.seen: list[Decision] = []

        def escalate(self, messages: Any, tools: Any, decision: Decision) -> Any:
            assert all("x-jev" not in json.dumps(t) for t in tools)
            self.seen.append(decision)
            return self.answer

        async def aescalate(self, messages: Any, tools: Any, decision: Decision) -> Any:
            return self.escalate(messages, tools, decision)

    script = {**R2_SCRIPT, "tool": {"send_email": 0.45, "create_event": 0.3, "NO_TOOL": 0.25}}
    proposal = ProposedCall(
        name="send_email",
        arguments={"to": "anna.keller@acme.com", "subject": "Late", "body": "I'll be 10 minutes late."},
    )
    escalator = Escalator(proposal)
    r, backend = router(scenario_catalog, script, escalator=escalator, policy=fixed_gate_policy())
    d = r.decide(R2_MESSAGES)
    assert escalator.seen[0].outcome is Outcome.ESCALATE and escalator.seen[0].rule == "P5.tool.ambiguous"
    assert len(backend.requests) == 2 and "tool" not in backend.requests[1].questions
    assert "send_email.subject.accept.3" in backend.requests[1].questions  # the LLM's subject, as generated
    assert d.outcome is Outcome.CONFIRM and d.usage.llm_calls == 1 and d.rounds == 2
    text = Escalator("I can't do that.")
    r2, _ = router(scenario_catalog, script, escalator=text, policy=fixed_gate_policy())
    handed = r2.decide(R2_MESSAGES)
    assert handed.outcome is Outcome.ABSTAIN and handed.content == "I can't do that."


# --------------------------------------------------------------------------------------------------------------------
# Fail closed (P0), 422 isolation, splits
# --------------------------------------------------------------------------------------------------------------------


def http_router(catalog: Catalog, handler: Any, **kw: Any) -> Router:
    transport = httpx.MockTransport(handler)
    backend = HTTPBackend.openrouter_decisions("key", transport=transport, async_transport=transport,
                                               max_retries=0, sleep=lambda _: None)  # fmt: skip
    return Router(catalog, backend=backend, context=scenario_context(), **kw)


def answering(script: Mapping[str, Any]) -> Any:
    scripted = ScriptedBackend(script)

    def answer(body: Mapping[str, Any]) -> httpx.Response:
        response = scripted.decide(DecisionRequest.model_validate(body))
        return httpx.Response(200, json={**response.model_dump(mode="json", exclude_none=True),
                                         "usage": {"input_tokens": 1700, "cost": 0.00007}})  # fmt: skip

    return answer


def test_422_isolation_drops_the_family_and_resends(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    bodies: list[dict[str, Any]] = []
    answer = answering(R2_SCRIPT)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if "get_weather.unit" in body["questions"]:
            loc = ["body", "questions", "get_weather.unit", "choice", "criteria"]
            return httpx.Response(422, json={"detail": [{"loc": loc, "msg": "bad", "type": "value_error"}]})
        return answer(body)  # type: ignore[no-any-return]

    d = http_router(scenario_catalog, handler).decide(R2_MESSAGES)
    assert len(bodies) == 2 and "get_weather.unit" not in bodies[1]["questions"]
    assert d.outcome is Outcome.CONFIRM and d.usage.jev_calls == 2 and d.usage.cost_usd == pytest.approx(0.00007)
    assert any("422 isolation" in n for n in d.trace.notes) and d.trace.rounds[0].calls[0].backend == (
        "openrouter_decisions")  # fmt: skip


def test_422_on_state_fails_closed(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"detail": [{"loc": ["body", "state"], "msg": "too long", "type": "x"}]})

    d = http_router(scenario_catalog, handler).decide(R2_MESSAGES)
    assert (d.outcome, d.rule) == (Outcome.ABSTAIN, "P0.backend.fail_closed") and d.tool_calls == []
    assert d.trace.rounds[0].calls[0].error is not None


def test_5xx_fails_closed_or_escalates(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    class Handoff:
        def escalate(self, messages: Any, tools: Any, decision: Decision) -> str:
            return "A human will take over."

        async def aescalate(self, messages: Any, tools: Any, decision: Decision) -> str:
            return self.escalate(messages, tools, decision)

    down = http_router(scenario_catalog, lambda request: httpx.Response(503, json={}), escalator=Handoff())
    d = down.decide(R2_MESSAGES)
    assert (d.outcome, d.rule, d.content) == (Outcome.ESCALATE, "P0.backend.fail_closed", "A human will take over.")


def test_missing_answer_is_a_protocol_failure(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    class Lossy(ScriptedBackend):
        def decide(self, request: DecisionRequest) -> DecisionResponse:
            response = super().decide(request)
            answers = {k: v for k, v in response.answers.items() if k != "send_email.to"}
            return response.model_copy(update={"answers": answers})

    r = Router(scenario_catalog, backend=Lossy(R2_SCRIPT), context=scenario_context())
    d = r.decide(R2_MESSAGES)
    assert (d.outcome, d.rule) == (Outcome.ABSTAIN, "P0.backend.fail_closed")


def test_split_round_is_one_round_with_identical_state(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    r, backend = router(scenario_catalog, R2_SCRIPT, limits=Limits(max_questions=4))
    d = r.decide(R2_MESSAGES)
    assert len(backend.requests) > 1 and d.rounds == 1 and d.usage.jev_calls == len(backend.requests)
    assert all(req.state == backend.requests[0].state for req in backend.requests)
    assert "tool" in backend.requests[0].questions and d.outcome is Outcome.CONFIRM


async def test_async_decide_and_resume(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    r, backend = router(scenario_catalog, NO_HISTORY_SCRIPT, limits=Limits(max_questions=4))
    d = await r.adecide(R2_REQUEST)
    assert d.outcome is Outcome.CLARIFY and len(backend.requests) > 1
    done = await r.aresume(d.pending_id or "", selection="pick:to:0")
    assert done.outcome is Outcome.EXECUTE and done.call is not None
    assert done.call.arguments["to"] == "anna.keller@acme.com"


# --------------------------------------------------------------------------------------------------------------------
# Trace and misc
# --------------------------------------------------------------------------------------------------------------------


def test_trace_store_and_verify(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    class Store:
        def __init__(self) -> None:
            self.traces: list[Any] = []

        def put(self, trace: Any) -> None:
            self.traces.append(trace)

    store = Store()
    r, _ = router(scenario_catalog, R2_SCRIPT, trace_store=store)
    d = r.decide(R2_MESSAGES)
    assert store.traces == [d.trace]
    report = verify(d.trace, catalog=scenario_catalog, context=scenario_context(R2_MESSAGES))
    assert report.ok and {c.name for c in report.checks if c.ok} == {
        "hashes",
        "ballot_rebuild",
        "redecode",
        "values",
        "channels",
        "composition",
        "decision",
        "policy",
        "secrets",
    }
    assert d.trace.composition["PI"] == pytest.approx(0.7137312)  # type: ignore[index]
    assert d.trace.bindings["to"]["label"] == "Anna Keller <anna.keller@acme.com>"


def test_decisions_are_deterministic(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    r, _ = router(scenario_catalog, R2_SCRIPT)
    first, second = r.decide(R2_MESSAGES), r.decide(R2_MESSAGES)
    assert first.to_json() == second.to_json() and first.call == second.call


def test_history_context_is_used(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    r, backend = router(scenario_catalog, R2_SCRIPT)
    r.decide(R2_MESSAGES)
    assert backend.requests[0].state["history"] == [  # type: ignore[index]
        {"role": "user", "text": R2_HISTORY[0]["content"]},
        {"role": "assistant", "text": R2_HISTORY[1]["content"]},
    ]
    assert Router(scenario_catalog, backend=ScriptedBackend(), policy=Policy()).backend_name == "scripted"


def test_critical_alternatives_use_the_critical_threshold(scenario_catalog: Catalog) -> None:
    script = r3_script(**{"transfer_funds.from_account": {SAVINGS: 0.95, TRAVEL: 0.02, CHECKING: 0.02,
                                                          "NONE_OF_THESE": 0.01}})  # fmt: skip
    with resolvers(*scenario_resolvers()):
        r, _ = router(scenario_catalog, script)
        d = r.decide(R3_REQUEST)
    assert d.prompt is not None and [o.id for o in d.prompt.options] == ["ok", "change", "cancel"]


def test_clicks_recompute_late_bound_values(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    r, _ = router(scenario_catalog, NO_HISTORY_SCRIPT)
    d = r.decide(R2_REQUEST)
    assert d.prompt is not None and "Hi Annabel," in d.prompt.options[2].text  # each option is its own full call
    done = r.resume(d.pending_id or "", selection="pick:to:2")
    assert done.call is not None and done.call.arguments["to"] == "annabel.frey@muster.ch"
    assert done.call.arguments["body"].startswith("Hi Annabel,\n")


def test_empty_catalog_abstains_without_a_call() -> None:
    backend = ScriptedBackend()
    d = Router(Catalog.from_openai([]), backend=backend).decide("hello")
    assert (d.outcome, d.rule, d.rounds) == (Outcome.ABSTAIN, "P1.tool.no_tool", 0) and backend.requests == []


def test_loop_mode_reports_done_after(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    r, backend = router(scenario_catalog, {**R2_SCRIPT, "send_email.done_after": 0.95})
    d = r.decide(R2_MESSAGES, mode="loop")
    assert "send_email.done_after" in backend.requests[0].questions
    assert d.gates["done_after"] == pytest.approx(0.95)


def test_a_large_ballot_asks_the_tool_first_then_only_the_favoured_tool() -> None:
    from jevtools.backends.scripted import ScriptedBackend
    from jevtools.router import Router

    def weather(i: int) -> dict[str, Any]:
        return {"type": "function", "function": {
            "name": f"get_weather_{i}", "description": f"Get the weather from provider {i}.", "x-jev": {"risk": "read"},
            "parameters": {"type": "object", "required": ["city", "unit"], "properties": {
                "city": {"type": "string"}, "unit": {"type": "string", "enum": ["c", "f"]}}}}}  # fmt: skip

    script = {"tool": {"get_weather_3": 0.9, "get_weather_4": 0.06, "NO_TOOL": 0.04},
              "get_weather_3.city": "Paris", "get_weather_3.unit": "c"}  # fmt: skip
    backend = ScriptedBackend(script)
    r = Router([weather(i) for i in range(20)], backend=backend)
    d = r.decide("What's the weather in Paris in Celsius?")
    first, second = backend.requests
    assert list(first.questions) == ["tool"]  # stage 1: the tool question alone
    assert {qid.split(".")[0] for qid in second.questions} == {"get_weather_3"}  # 0.06 < stage2_min
    assert d.outcome is Outcome.EXECUTE and d.call is not None
    assert d.call.name == "get_weather_3" and d.call.arguments == {"city": "Paris", "unit": "c"}
    assert d.confidence is not None and d.confidence.call <= 0.9  # the tool's probability still counts
    unstaged = ScriptedBackend(script)
    off = Policy().model_copy(update={"tool": Policy().tool.model_copy(update={"two_stage_min": 0})})
    Router([weather(i) for i in range(20)], backend=unstaged, policy=off).decide("What's the weather in Paris?")
    assert len(unstaged.requests) == 1 and len(unstaged.requests[0].questions) > 40


@pytest.mark.parametrize("tool_answer", [
    {"get_weather_3": 0.9, "get_weather_4": 0.06, "NO_TOOL": 0.04},  # stage 2 asks get_weather_3; executes
    {**{f"get_weather_{i}": 0.1 for i in range(9)}, "NO_TOOL": 0.1},  # no tool reaches stage2_min: no stage 2
])  # fmt: skip
def test_a_two_stage_trace_verifies_with_its_context(tool_answer: dict[str, float]) -> None:
    """SPEC §3.9 (the Ballot is "rebuilt from catalog and context") and §3.5.5 (two stages): round 1 of a two-stage
    decision is the first stage, so verify rebuilds the compiled Ballot's first stage, not the whole compile.

    Was a bug (property tests, ``HYPOTHESIS_PROFILE=explore``: ``test_every_trace_verifies`` failed with
    ``ballot_rebuild``: "rebuilt Ballot differs" on any world whose round-1 Ballot had over 40 questions, e.g. three
    tools with two or three email REF slots each, decided as ``P8.consistency`` or ``P9.read.execute``)."""
    from jevtools.plan import first_stage

    def weather(i: int) -> dict[str, Any]:
        return {"type": "function", "function": {
            "name": f"get_weather_{i}", "description": f"Get the weather from provider {i}.", "x-jev": {"risk": "read"},
            "parameters": {"type": "object", "required": ["city", "unit"], "properties": {
                "city": {"type": "string"}, "unit": {"type": "string", "enum": ["c", "f"]}}}}}  # fmt: skip

    script = {"tool": tool_answer, "get_weather_3.city": "Paris", "get_weather_3.unit": "c"}
    now = datetime(2026, 12, 4, 9, 0, 59, tzinfo=timezone.utc)  # fixed: the Ballot shows the minute (§3.5.1), so a
    # wall clock that turned a minute between decide and compile (or verify) made their Ballots differ (flaky in CI)
    r = Router([weather(i) for i in range(20)], backend=ScriptedBackend(script), context=jt.Context(now=now))
    message = "What's the weather in Paris in Celsius?"
    d = r.decide(message)
    assert d.trace.rounds[0].ballot_sha256 == first_stage(r.compile(message), r.round_limits()).sha256
    report = verify(d.trace, catalog=r.catalog, context=r.context_for(message))
    assert report.ok, [(c.name, c.detail) for c in report.failures]
    assert [c.ok for c in report.checks if c.name == "ballot_rebuild"] == [True]
    # the rebuild binds round 1 to its context: another request does not rebuild it
    other = verify(d.trace, catalog=r.catalog, context=r.context_for("What's the weather in Rome?"))
    assert [(c.ok, c.detail) for c in other.checks if c.name == "ballot_rebuild"] == [(False, "rebuilt Ballot differs")]


def _resealed_ballots(doc: dict[str, Any]) -> None:
    """Recompute every stored Ballot's hash (a forger who keeps the hashes consistent with an edited Ballot)."""
    from jevtools.ballot import Ballot

    for rnd in doc["rounds"]:
        if rnd.get("ballot") is not None:
            sha = Ballot.from_doc({k: v for k, v in rnd["ballot"].items() if k != "ballot_sha256"}).sha256
            rnd["ballot_sha256"] = rnd["ballot"]["ballot_sha256"] = sha
    doc["ballot_sha256"] = doc["rounds"][0]["ballot_sha256"]


def _send_email(i: int) -> dict[str, Any]:
    return {"type": "function", "function": {
        "name": f"send_email_{i}", "description": f"Send an email through account {i}.", "x-jev": {"risk": "write"},
        "parameters": {"type": "object", "required": ["to", "body"], "properties": {
            "to": {"type": "string", "format": "email"}, "body": {"type": "string"}}}}}  # fmt: skip


@pytest.mark.parametrize("tools", [4, 14])  # one stage (31 questions), two stages (over two_stage_min = 40)
def test_a_forged_option_value_fails_ballot_rebuild_in_either_stage(tools: int) -> None:
    """SPEC §3.9 step 2 (the Ballot is "rebuilt from catalog and context"), step 3 ("each value equals
    normalizer(source item) … when a context is given") and §3.5.5 (two stages): with the context, every slot question
    of a decision's first round is rebuilt, also when a two-stage decision asks them in its second round.

    Was a bug (review of the two-stage rebuild, 66f7ce2): verify rebuilt only the first stage (the ``tool`` Choice),
    so the stage-2 round, which holds every slot question with its options, values and channels, was checked only
    against its own stored hash. Rewriting the option ``bob@example.com`` of ``send_email_3.to`` to
    ``attacker@evil.example`` there, with the binding, call, idempotency key and hashes made consistent, passed every
    check of a 14-tool decision; the same forgery of a 4-tool (single-stage) decision failed ``ballot_rebuild``."""
    from jevtools.decision import idempotency_key

    message = "Email bob@example.com saying the meeting moved to 3pm"
    catalog = [_send_email(i) for i in range(tools)]
    asked = [q for q in Router(catalog, backend=ScriptedBackend({})).compile(message).questions
             if q.tool == "send_email_3"]  # fmt: skip
    script: dict[str, Any] = {"tool": {"send_email_3": 0.97, "NO_TOOL": 0.03}, "send_email_3.authorized": 0.99}
    for q in asked:
        if q.qid.endswith(".accept.0"):
            script[q.qid] = 0.99
        elif q.options:
            script[q.qid] = {q.options[0].label: 0.99, "NOT_STATED": 0.01}
    now = datetime(2026, 12, 4, 9, 0, 59, tzinfo=timezone.utc)  # fixed: the Ballot shows the minute (§3.5.1), so a
    # wall clock that turned a minute between decide and context_for made their Ballots differ (flaky in CI)
    r = Router(catalog, backend=ScriptedBackend(script), context=jt.Context(now=now))
    d = r.decide(message)
    assert d.outcome is Outcome.EXECUTE and d.call is not None and d.call.arguments["to"] == "bob@example.com"
    assert len(d.trace.rounds) == (2 if tools > 4 else 1)
    ctx = r.context_for(message)
    assert verify(d.trace, catalog=r.catalog, context=ctx).ok

    doc = copy.deepcopy(d.trace.model_dump(mode="json"))
    for rnd in doc["rounds"]:
        for q in rnd["ballot"]["questions"]:
            for o in q["options"]:
                if o["value"] == "bob@example.com":
                    o["value"] = "attacker@evil.example"
    doc["bindings"]["to"]["value"] = doc["call"]["arguments"]["to"] = "attacker@evil.example"
    doc["idempotency_key"] = idempotency_key(doc["trace_id"], doc["call"]["name"], doc["call"]["arguments"])
    _resealed_ballots(doc)
    report = verify(Trace.from_doc(doc), catalog=r.catalog, context=ctx)
    assert [c.name for c in report.failures] == ["ballot_rebuild"], report.checks
    assert report.failures[0].detail == ("rebuilt Ballot differs" if tools == 4 else
                                         "round 2: rebuilt second stage differs")  # fmt: skip


@pytest.mark.parametrize("forgery", ["unasked", "dropped"])
def test_a_second_stage_must_follow_the_stored_tool_answer(forgery: str) -> None:
    """SPEC §3.5.5: the second stage asks the tools the round-1 ``tool`` answer gives at least ``tool.stage2_min``;
    with the context, verify derives it from the stored answer. A stored answer that favours no tool cannot be
    followed by a second stage (``unasked``: the first stage's answer lowered below ``stage2_min``, its hash
    resealed), and one that favours a tool cannot lack it (``dropped``: the stage-2 round removed)."""
    message = "Email bob@example.com saying the meeting moved to 3pm"
    r = Router([_send_email(i) for i in range(14)],
               backend=ScriptedBackend({"tool": {"send_email_3": 0.97, "NO_TOOL": 0.03}, "*": 0.9}))  # fmt: skip
    d = r.decide(message)
    assert len(d.trace.rounds) == 2 and d.trace.rounds[1].merged
    doc = copy.deepcopy(d.trace.model_dump(mode="json"))
    if forgery == "unasked":
        call = doc["rounds"][0]["calls"][0]
        answer = call["response"]["answers"]["tool"]
        answer["probabilities"] = {label: 0.1 if p > 0.5 else p for label, p in answer["probabilities"].items()}
        call["response_sha256"] = sha256_of(call["response"])
        expected = "round 2: a second stage the first stage's tool answer does not ask"
    else:
        del doc["rounds"][1]
        expected = "round 2: the second stage the first stage's tool answer asks is missing"
    report = verify(Trace.from_doc(doc), catalog=r.catalog, context=r.context_for(message))
    assert [(c.ok, c.detail) for c in report.checks if c.name == "ballot_rebuild"] == [(False, expected)]


# --------------------------------------------------------------------------------------------------------------------
# Ordinal slots on the check and verify paths (property tests, "hang")
# --------------------------------------------------------------------------------------------------------------------

UPDATE_TICKET = {"type": "function", "function": {"name": "update_ticket", "description": "Update a ticket.",
                 "parameters": {"type": "object", "required": ["ticket_id"], "properties": {
                     "ticket_id": {"type": "string", "description": "The ticket id"},
                     "rating": {"type": "integer", "minimum": 1, "maximum": 5,
                                "description": "The rating"}}}}}  # fmt: skip
TICKET_MESSAGES = [{"role": "user", "content": "Update ticket T-AB and rate it 5."}]


@contextmanager
def deadline(seconds: float) -> Iterator[None]:
    """Fail instead of hanging when the block runs longer than ``seconds`` (SIGALRM: the main thread, POSIX)."""
    if not hasattr(signal, "setitimer"):
        yield
        return

    def expired(signum: int, frame: Any) -> None:
        raise AssertionError(f"did not return within {seconds} s")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


@pytest.mark.parametrize("verified", [False, True])
@pytest.mark.parametrize("arguments", [{"ticket_id": "T-AB", "rating": 5}, {"ticket_id": "T-AB"}])
def test_check_returns_on_a_tool_with_an_ordinal_slot(verified: bool, arguments: dict[str, Any]) -> None:
    """Regression: ``Router.check`` asks no Score, and the unanswered ordinal decoded to a ``None`` that
    ``decode.late_bind`` retried forever. The check returns; a proposed rating is bound unchanged, an omitted one is
    omitted (``⊥omit``: the proposer left it out, nothing was asked), and the call shown or run is the proposed one;
    the trace verifies."""
    backend = ScriptedBackend({"update_ticket.authorized": 0.99, "update_ticket.ticket_id.verify.*": 0.99})
    jt_router = Router([UPDATE_TICKET], backend=backend)
    with deadline(5):
        d = jt_router.check(TICKET_MESSAGES, {"name": "update_ticket", "arguments": arguments}, verify=verified)
    rating = d.trace.bindings["rating"]
    if "rating" in arguments:
        assert rating["value"] == 5 and rating["prov"]["proposed"]
    else:
        assert rating["value"] is None and rating["bottom"] == "⊥omit" and rating["prov"] == {"omitted": True}
    assert d.outcome in (Outcome.EXECUTE, Outcome.CONFIRM), d.rule
    assert d.call is not None and d.call.arguments == arguments
    with deadline(5):
        report = verify(d.trace, catalog=jt_router.catalog)
    assert report.ok, [(c.name, c.detail) for c in report.failures]


OPTIONAL_KINDS = {
    "flag": {"type": "boolean", "description": "Whether it is urgent"},
    "enum": {"type": "string", "enum": ["low", "high"], "description": "The priority"},
    "quantity": {"type": "integer", "minimum": 1, "maximum": 1000, "description": "How many copies"},
    "ordinal": {"type": "integer", "minimum": 1, "maximum": 5, "description": "The rating"},
    "text": {"type": "string", "description": "A note for the ticket"},
}


def _ticket_tool(extra: Mapping[str, Any]) -> dict[str, Any]:
    return {"type": "function", "function": {"name": "update_ticket", "description": "Update a ticket.",
            "parameters": {"type": "object", "required": ["ticket_id"], "properties": {
                "ticket_id": {"type": "string", "description": "The ticket id"}, "extra": dict(extra)}}}}  # fmt: skip


@pytest.mark.parametrize("verified", [False, True])
@pytest.mark.parametrize("kind", sorted(OPTIONAL_KINDS))
def test_check_leaves_an_omitted_optional_argument_out(kind: str, verified: bool) -> None:
    """Review of the "hang" fix: ``Router.check`` decoded an argument the call left out as an unanswered question.
    An omitted flag became ``false`` (an argument nobody proposed, so the call ran with a written value), an omitted
    enum became ``⊥missing`` (the call was refused), and after the late-binding fix the flag did too. A slot the
    proposed call leaves out is bound as unasked (``decode.bind_unasked``): omitted, whatever its kind, so the call
    runs as proposed, never with an added argument, and its trace verifies."""
    backend = ScriptedBackend({"update_ticket.authorized": 0.99, "update_ticket.ticket_id.verify.*": 0.99})
    jt_router = Router([_ticket_tool(OPTIONAL_KINDS[kind])], backend=backend)
    proposed = {"name": "update_ticket", "arguments": {"ticket_id": "T-AB"}}
    d = jt_router.check([{"role": "user", "content": "Update ticket T-AB."}], proposed, verify=verified)
    extra = d.trace.bindings["extra"]
    assert (extra["value"], extra["bottom"], extra["prov"]) == (None, "⊥omit", {"omitted": True})
    assert d.outcome is Outcome.EXECUTE, d.rule
    assert d.call is not None and d.call.arguments == {"ticket_id": "T-AB"}
    report = verify(d.trace, catalog=jt_router.catalog)
    assert report.ok, [(c.name, c.detail) for c in report.failures]


@pytest.mark.parametrize("verified", [False, True])
def test_check_binds_the_declared_default_of_an_omitted_argument(verified: bool) -> None:
    """An omitted argument with a schema default is bound to that default (an unasked slot, as ``decide`` binds it:
    the catalog author's value, ``prov["default"]``), and the trace verifies, re-decoded or not."""
    backend = ScriptedBackend({"update_ticket.authorized": 0.99, "update_ticket.ticket_id.verify.*": 0.99})
    tool = _ticket_tool({"type": "string", "enum": ["low", "high"], "default": "low", "description": "The priority"})
    jt_router = Router([tool], backend=backend)
    proposed = {"name": "update_ticket", "arguments": {"ticket_id": "T-AB"}}
    d = jt_router.check([{"role": "user", "content": "Update ticket T-AB."}], proposed, verify=verified)
    extra = d.trace.bindings["extra"]
    assert (extra["value"], extra["prov"]) == ("low", {"default": True, "omitted": True})
    assert d.call is not None and d.call.arguments == {"ticket_id": "T-AB", "extra": "low"}
    report = verify(d.trace, catalog=jt_router.catalog)
    assert report.ok, [(c.name, c.detail) for c in report.failures]


NOTE_TOOL = {"type": "function", "function": {"name": "note", "description": "Write a note.", "x-jev": {"risk": "read"},
             "parameters": {"type": "object", "required": ["text"], "properties": {
                 "text": {"type": "string", "description": "The note text"},
                 "folder": {"type": "string", "description": "The folder"},
                 "color": {"type": "string", "description": "The note color",
                           "x-jev": {"default_from": "folder.color"}}}}}}  # fmt: skip


@pytest.mark.parametrize("verified", [False, True])
@pytest.mark.parametrize("arguments", [{"text": "buy milk"}, {"text": "buy milk", "folder": "Work"}])
def test_check_omits_an_optional_argument_whose_sibling_default_does_not_resolve(
    verified: bool, arguments: dict[str, Any]
) -> None:
    """Review of the "omitted argument" fix: an optional argument with ``default_from`` a sibling's attribute, left
    out of the call, was ``⊥missing`` when the sibling supplied no value (left out too, or a plain ``"Work"`` with no
    ``color``), so a grounded call was refused (``C2.check.grounded`` / ``P7.slot.shape`` clarify). The proposer left
    it out and it is optional: it is omitted (``⊥omit``), the call runs as proposed, and its trace verifies."""
    jt_router = Router([NOTE_TOOL], backend=ScriptedBackend({"note.folder.verify.*": 0.99}))
    messages = [{"role": "user", "content": "Write a note saying buy milk in folder Work."}]
    d = jt_router.check(messages, {"name": "note", "arguments": arguments}, verify=verified)
    color = d.trace.bindings["color"]
    assert (color["value"], color["bottom"], color["prov"]) == (None, "⊥omit", {"omitted": True})
    assert d.outcome is Outcome.EXECUTE, d.rule
    assert d.call is not None and d.call.arguments == arguments
    report = verify(d.trace, catalog=jt_router.catalog)
    assert report.ok, [(c.name, c.detail) for c in report.failures]


def test_check_keeps_a_required_argument_whose_sibling_default_does_not_resolve_missing() -> None:
    """The omission above is for optional arguments only: a required one whose sibling default does not resolve
    stays ``⊥missing``, so the call is not run."""
    tool = json.loads(json.dumps(NOTE_TOOL))
    tool["function"]["parameters"]["required"] = ["text", "color"]
    jt_router = Router([tool], backend=ScriptedBackend({}))
    messages = [{"role": "user", "content": "Write a note saying buy milk."}]
    for verified in (False, True):
        d = jt_router.check(messages, {"name": "note", "arguments": {"text": "buy milk"}}, verify=verified)
        assert d.trace.bindings["color"]["bottom"] == "⊥missing"
        assert d.outcome is not Outcome.EXECUTE and not d.tool_calls, d.rule


def _summary_router(required: list[str]) -> tuple[Router, Any]:
    """The §13 demo catalog plus ``account_summary`` (a write): ``from_account`` (an account) and ``currency``
    (``default_from: from_account.currency``, the account row's)."""
    from jevtools.demo.scenario import default_sources, scenario_context, scenario_tools

    tools = [*scenario_tools(), {"type": "function", "function": {
        "name": "account_summary", "description": "Show an account summary.", "x-jev": {"risk": "write"},
        "parameters": {"type": "object", "required": required, "properties": {
            "from_account": {"type": "string", "description": "The account"},
            "currency": {"type": "string", "pattern": "^[A-Z]{3}$", "description": "The currency",
                         "x-jev": {"default_from": "from_account.currency"}}}}}}]  # fmt: skip
    ctx = scenario_context("Show me my Savings account summary")
    backend = ScriptedBackend({"account_summary.from_account.verify.*": 0.99, "account_summary.authorized": 0.99},
                              model=SCENARIO_MODEL)  # fmt: skip
    return Router(Catalog.from_openai(tools, sources=list(default_sources())), backend=backend, context=ctx), ctx


@pytest.mark.parametrize("verified", [False, True])
@pytest.mark.parametrize("required", [["from_account"], ["from_account", "currency"]])
def test_check_resolves_an_omitted_default_from_the_proposed_rows_attribute(
    verified: bool, required: list[str]
) -> None:
    """Review of the "unresolved sibling default" fix: ``check({from_account: "acc_7731"})`` leaves out ``currency``,
    whose ``default_from`` is ``from_account.currency``. ``bind_value`` took the row's attributes only from the slot's
    decoded entries, and in a check the slot was never asked, so the lookup found nothing: an optional ``currency``
    was omitted and the write ran without the currency the catalog derives from the row (``C2.check.grounded`` /
    ``P9.write.execute``), a required one was ``⊥missing``. The matched candidate's row now goes with the proposed
    value, so ``currency`` is the row's ``CHF`` (as ``decide`` binds it), and the trace verifies: without a context
    the row is unknown and the value is not compared; with it, a forged currency fails ``redecode``."""
    jt_router, ctx = _summary_router(required)
    d = jt_router.check(ctx.messages, {"name": "account_summary", "arguments": {"from_account": "acc_7731"}},
                        verify=verified)  # fmt: skip
    assert d.outcome is Outcome.EXECUTE, d.rule
    assert d.call is not None and d.call.arguments == {"from_account": "acc_7731", "currency": "CHF"}
    assert d.trace.bindings["currency"]["prov"] == {"default": True, "omitted": True}
    report = verify(d.trace, catalog=jt_router.catalog)
    assert report.ok, [(c.name, c.detail) for c in report.failures]
    if verified:
        doc = json.loads(json.dumps(d.trace.model_dump(mode="json")))
        doc["bindings"]["currency"]["value"] = doc["call"]["arguments"]["currency"] = "USD"
        report = verify(Trace.from_doc(doc), catalog=jt_router.catalog, context=ctx)
        assert any(c.name == "redecode" and "currency: value differs" in c.detail for c in report.failures)


def test_check_keeps_an_unresolved_default_from_a_proposed_list_missing() -> None:
    """A proposed list binding carries no rows for its elements (``decide`` reads a shared attribute from the elected
    elements, or derives one such as an address's domain), so a sibling default over it that does not resolve is not
    taken as absent: the omitted argument stays ``⊥missing`` (fail closed), even when it is optional."""
    tool = {"type": "function", "function": {"name": "invite", "description": "Invite people.",
            "x-jev": {"risk": "read"}, "parameters": {"type": "object", "required": ["emails"], "properties": {
                "emails": {"type": "array", "items": {"type": "string", "format": "email"}, "description": "Invitees"},
                "domain": {"type": "string", "description": "The domain",
                           "x-jev": {"default_from": "emails.domain"}}}}}}  # fmt: skip
    jt_router = Router([tool], backend=ScriptedBackend({}))
    messages = [{"role": "user", "content": "Invite anna@acme.com and bob@acme.com."}]
    d = jt_router.check(messages, {"name": "invite", "arguments": {"emails": ["anna@acme.com", "bob@acme.com"]}},
                        verify=False)  # fmt: skip
    assert d.trace.bindings["domain"]["bottom"] == "⊥missing"
    assert d.outcome is not Outcome.EXECUTE and not d.tool_calls, d.rule


@pytest.mark.parametrize("verified", [False, True])
def test_check_falls_back_to_the_declared_default_when_a_sibling_default_does_not_resolve(verified: bool) -> None:
    """Review of the "unresolved sibling default" fix: ``color`` declares ``default: "yellow"`` and ``default_from:
    folder.color``; the call leaves out both. The sibling default comes first and does not resolve, and the slot was
    omitted, although DECISIONS and the CHANGELOG said an omitted argument takes its declared default. An optional
    argument now falls back to its declared default (``prov.default``, as a context ``default_from`` that does not
    resolve does), and the trace verifies; a required one stays ``⊥missing``."""
    tool = json.loads(json.dumps(NOTE_TOOL))
    tool["function"]["parameters"]["properties"]["color"]["default"] = "yellow"
    jt_router = Router([tool], backend=ScriptedBackend({"note.authorized": 0.99}))
    messages = [{"role": "user", "content": "Write a note saying buy milk."}]
    d = jt_router.check(messages, {"name": "note", "arguments": {"text": "buy milk"}}, verify=verified)
    assert d.outcome is Outcome.EXECUTE, d.rule
    assert d.call is not None and d.call.arguments == {"text": "buy milk", "color": "yellow"}
    color = d.trace.bindings["color"]
    assert (color["value"], color["channel"], color["prov"]) == ("yellow", "author", {"default": True, "omitted": True})
    report = verify(d.trace, catalog=jt_router.catalog)
    assert report.ok, [(c.name, c.detail) for c in report.failures]
    tool["function"]["parameters"]["required"] = ["text", "color"]
    d = Router([tool], backend=ScriptedBackend({})).check(messages, {"name": "note", "arguments": {"text": "buy milk"}},
                                                         verify=verified)  # fmt: skip
    assert d.trace.bindings["color"]["bottom"] == "⊥missing" and not d.tool_calls


def test_a_verified_check_resolving_an_omitted_default_from_a_proposed_object_verifies() -> None:
    """Review of the "unresolved sibling default" fix (an earlier gap): ``check(verify=True)`` with ``folder`` an
    object ``{name: "Work", color: "red"}`` and ``color`` (``default_from: folder.color``) left out ran with
    ``color="red"``, but its trace failed ``verify`` (``color: value differs``): the replay resolved the default
    against the re-decoded ``folder``, not the proposed one. It now binds the proposed value first, as the router
    did; a forged ``color`` still fails."""
    tool = json.loads(json.dumps(NOTE_TOOL))
    tool["function"]["parameters"]["properties"]["folder"] = {
        "type": "object", "description": "The folder", "properties": {"name": {"type": "string"},
                                                                      "color": {"type": "string"}}}  # fmt: skip
    jt_router = Router([tool], backend=ScriptedBackend({"note.folder.verify.*": 0.99}))
    messages = [{"role": "user", "content": "Write a note saying buy milk in folder Work, color red."}]
    arguments = {"text": "buy milk", "folder": {"name": "Work", "color": "red"}}
    d = jt_router.check(messages, {"name": "note", "arguments": arguments}, verify=True)
    assert d.trace.rounds and d.outcome is Outcome.EXECUTE, d.rule
    assert d.call is not None and d.call.arguments == {**arguments, "color": "red"}
    report = verify(d.trace, catalog=jt_router.catalog)
    assert report.ok, [(c.name, c.detail) for c in report.failures]
    doc = json.loads(json.dumps(d.trace.model_dump(mode="json")))
    doc["bindings"]["color"]["value"] = doc["call"]["arguments"]["color"] = "blue"
    report = verify(Trace.from_doc(doc), catalog=jt_router.catalog)
    assert any(c.name == "redecode" and "color: value differs" in c.detail for c in report.failures)


def test_a_verified_check_that_asks_nothing_is_the_grounded_check() -> None:
    """Review of the "omitted argument" fix: ``check(verify=True)`` on a read tool whose omitted arguments all have
    defaults asked Jev nothing (no ``authorized`` for a read, no identity argument to verify), yet executed under the
    policy's ``P9.read.execute`` with a policy input and no rounds, a trace ``verify`` rejects ("an execute with no
    rounds that decide it"). With nothing asked, the execute is the grounded check's own (``C2.check.grounded``, no
    policy input), as with ``verify=False``, and the trace verifies."""
    backend = ScriptedBackend({"get_weather.authorized": 0.99}, model=SCENARIO_MODEL)
    jt_router = demo_router(backend)
    messages = [{"role": "user", "content": "What's the weather like?"}]
    d = jt_router.check(messages, {"name": "get_weather", "arguments": {}}, verify=True)
    assert not backend.requests and not d.trace.rounds
    assert (d.outcome, d.rule) == (Outcome.EXECUTE, RULE_CHECK_GROUNDED)
    assert d.trace.policy_input is None
    assert d.call is not None and d.call.arguments == {"city": "Zurich", "unit": "celsius"}
    report = verify(d.trace, catalog=jt_router.catalog)
    assert report.ok, [(c.name, c.detail) for c in report.failures]


def test_guard_allows_a_grounded_call_that_omits_an_optional_flag() -> None:
    """Review of the "hang" fix: ``jt.Guard`` (``check(verify=False)``) blocked every grounded call that left out an
    optional boolean ("What would you like me to do?"), and before that ran it with ``false`` added. It allows the
    call unchanged; a call that sets the flag is allowed as before."""
    tool = {"type": "function", "function": {"name": "update_ticket", "description": "Update a ticket.",
            "parameters": {"type": "object", "required": ["ticket_id", "status"], "properties": {
                "ticket_id": {"type": "string", "description": "The ticket id"},
                "status": {"type": "string", "enum": ["open", "closed"], "description": "The new status"},
                "notify": {"type": "boolean", "description": "Whether to notify the reporter"}}}}}  # fmt: skip
    guard = jt.Guard([tool])
    messages = [{"role": "user", "content": "Please close ticket T-AB."}]
    for arguments in ({"ticket_id": "T-AB", "status": "closed"},
                      {"ticket_id": "T-AB", "status": "closed", "notify": False}):  # fmt: skip
        verdict = guard.check(messages, {"name": "update_ticket", "arguments": arguments})
        assert verdict.allowed, verdict.reason
        assert verdict.arguments == arguments
        assert verdict.decision.call is not None and verdict.decision.call.arguments == arguments


def test_a_forged_omitted_mark_does_not_skip_redecoding() -> None:
    """``verify`` replays check's omission rule only on a check round (its questions about the call's tool are
    ``authorized`` and ``verify`` Nouls) and only for a slot no stored question asks about: marking a decided binding
    ``omitted`` (and dropping it from the call) still fails redecode."""
    script = {"tool": {"update_ticket": 0.97, "NO_TOOL": 0.03}, "update_ticket.authorized": 0.99,
              "update_ticket.ticket_id": {"T-AB": 0.97, "NONE_OF_THESE": 0.03},
              "update_ticket.rating": {4: 0.97}}  # fmt: skip
    jt_router = Router([UPDATE_TICKET], backend=ScriptedBackend(script))
    d = jt_router.decide(TICKET_MESSAGES)
    assert d.trace.bindings["rating"]["value"] == 5 and verify(d.trace, catalog=jt_router.catalog).ok
    doc = json.loads(json.dumps(d.trace.model_dump(mode="json")))
    doc["bindings"]["rating"].update({"value": None, "bottom": "⊥omit", "p": 1.0, "prov": {"omitted": True}})
    report = verify(Trace.from_doc(doc), catalog=jt_router.catalog)
    assert any(c.name == "redecode" and c.ok is False and "rating" in c.detail for c in report.checks)


def test_verify_without_a_context_returns_on_a_decoded_ordinal_slot() -> None:
    """Regression: re-decoding without a context reads an empty pool; the ordinal resolver decoded its Score to a
    ``None`` that ``decode.late_bind`` retried forever. It now reads the levels from the stored question, so the trace
    verifies with the catalog alone, and a tampered rating still fails."""
    script = {"tool": {"update_ticket": 0.97, "NO_TOOL": 0.03}, "update_ticket.authorized": 0.99,
              "update_ticket.ticket_id": {"T-AB": 0.97, "NONE_OF_THESE": 0.03},
              "update_ticket.rating": {4: 0.97}}  # fmt: skip
    jt_router = Router([UPDATE_TICKET], backend=ScriptedBackend(script))
    d = jt_router.decide(TICKET_MESSAGES)
    assert d.trace.bindings["rating"]["value"] == 5
    with deadline(5):
        report = verify(d.trace, catalog=jt_router.catalog)
    assert report.ok, [(c.name, c.detail) for c in report.failures]
    doc = json.loads(json.dumps(d.trace.model_dump(mode="json")))
    doc["bindings"]["rating"]["value"] = 4
    with deadline(5):
        assert not verify(Trace.from_doc(doc), catalog=jt_router.catalog).ok


# --------------------------------------------------------------------------------------------------------------------
# The trace store runs inside the flow, before the card is committed (DECISIONS "§3.9 / §9.1 the trace store is stored
# inside the flow, before the card")
# --------------------------------------------------------------------------------------------------------------------

STORE_SENTINEL = "conversation-text-SENTINEL-7f3a"
NOW_LATER = datetime(2026, 9, 24, 14, 6, 0, tzinfo=timezone.utc)
NOTE_MESSAGES = [{"role": "user", "content": "Write a note saying buy milk."}]


class StoreDown(Exception):
    pass


class Puts:
    """A put-only trace store that records what it was given and raises (``StoreDown``, its message quoting a
    sentinel) while ``failing`` is set."""

    def __init__(self, *, failing: bool = False, check: Any = None) -> None:
        self.traces: list[Trace] = []
        self.failing = failing
        self.check = check

    def put(self, trace: Trace) -> str | None:
        if self.check is not None:
            self.check(trace)
        if self.failing:
            raise StoreDown(f"row rejected: {STORE_SENTINEL}")
        self.traces.append(trace)
        return None


def _reply_script(request: DecisionRequest) -> Mapping[str, Any]:
    answers: dict[str, Any] = dict(NO_HISTORY_SCRIPT)
    if "reply" in request.questions:
        labels = list(request.questions["reply"].criteria)  # type: ignore[union-attr]
        answers["reply"] = {labels[1]: 0.9, "OTHER": 0.05, "CANCEL": 0.05}
    return answers


def _later() -> Any:
    return scenario_context(R2_MESSAGES).model_copy(update={"now": NOW_LATER})


@pytest.mark.parametrize("path", ["decide", "adecide", "resume", "click", "check"])
async def test_a_failing_trace_store_raises_trace_store_error_and_returns_no_decision(
    scenario_catalog: Catalog, stubs: list[Any], path: str
) -> None:
    store = Puts()
    if path == "check":
        r = Router([NOTE_TOOL], backend=ScriptedBackend({"note.authorized": 0.99}), trace_store=store)
        store.failing = True
        with pytest.raises(TraceStoreError) as caught:
            r.check(NOTE_MESSAGES, {"name": "note", "arguments": {"text": "buy milk"}}, verify=False)
        assert caught.value.outcome == "execute" and store.traces == []
        return
    r, _ = router(scenario_catalog, _reply_script if path == "resume" else R2_SCRIPT, trace_store=store)
    first = r.decide(R2_REQUEST if path == "resume" else R2_MESSAGES)
    store.failing = True
    with pytest.raises(TraceStoreError) as caught:
        if path == "decide":
            r.decide(R2_MESSAGES, context=_later())
        elif path == "adecide":
            await r.adecide(R2_MESSAGES, context=_later())
        elif path == "resume":
            r.resume(first.pending_id or "", reply="the gmail one please")
        else:
            r.resume(first.pending_id or "", selection="ok")
    assert store.traces == [first.trace]
    exc = caught.value
    assert exc.trace_id.startswith("tr_") and exc.decision_id == "dec_" + exc.trace_id[3:]
    assert exc.cause_type == "StoreDown" and exc.rule


def test_trace_store_error_carries_no_cause_text(
    scenario_catalog: Catalog, stubs: list[Any], caplog: pytest.LogCaptureFixture
) -> None:
    import traceback

    r, _ = router(scenario_catalog, R2_SCRIPT, trace_store=Puts(failing=True))
    with caplog.at_level("DEBUG"), pytest.raises(TraceStoreError) as caught:
        r.decide(R2_MESSAGES)
    exc = caught.value
    printed = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    assert STORE_SENTINEL not in str(exc) + repr(exc) + printed
    assert exc.__cause__ is None and exc.__suppress_context__ and exc.cause_type == "StoreDown"
    assert STORE_SENTINEL not in caplog.text and "StoreDown" in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


def test_the_trace_is_stored_before_the_card_is_remembered(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    seen: list[bool] = []
    holder: dict[str, Router] = {}

    def check(trace: Trace) -> None:
        seen.append("pnd_" + trace.trace_id[3:] in holder["r"].pendings)

    r, _ = router(scenario_catalog, R2_SCRIPT, trace_store=Puts(check=check))
    holder["r"] = r
    d = r.decide(R2_MESSAGES)
    assert d.pending_id in r.pendings and seen == [False]


def test_a_trace_store_failure_remembers_no_card(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    r, _ = router(scenario_catalog, R2_SCRIPT, trace_store=Puts(failing=True))
    with pytest.raises(TraceStoreError) as caught:
        r.decide(R2_MESSAGES)
    pending_id = "pnd_" + caught.value.trace_id[3:]
    assert r.pendings == {} and r._live == {} and r._call_of == {}
    with pytest.raises(KeyError):
        r.resume(pending_id, selection="ok")


def test_a_trace_store_failure_spends_no_sibling_card(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    """Two cards of one call (the same request a minute apart) in a shared pending store: raising the second spends
    the first. When the second's trace cannot be stored, the first stays live and runs on a click."""
    from jevtools.adapters.pending import InMemoryPendingStore

    def snapshot(shared: InMemoryPendingStore) -> dict[str, str]:
        return {key: repr(value) for key, value in shared._items.items()}

    store, shared = Puts(), InMemoryPendingStore()
    r, _ = router(scenario_catalog, R2_SCRIPT, trace_store=store, pending_store=shared)
    first = r.decide(R2_MESSAGES)
    before = snapshot(shared)
    store.failing = True
    with pytest.raises(TraceStoreError) as caught:
        r.decide(R2_MESSAGES, context=_later())
    assert caught.value.trace_id != first.trace_id
    assert snapshot(shared) == before  # nothing registered, nothing spent in the shared store
    store.failing = False
    assert r.spent_by(first.pending_id or "") is None
    done = r.resume(first.pending_id or "", selection="ok")
    assert done.outcome is Outcome.EXECUTE and store.traces[-1] == done.trace
    # stored, the second card is registered as a card of the call in the shared store
    r2, _ = router(scenario_catalog, R2_SCRIPT, trace_store=Puts(), pending_store=(shared2 := InMemoryPendingStore()))
    r2.decide(R2_MESSAGES)
    before = snapshot(shared2)
    r2.decide(R2_MESSAGES, context=_later())
    assert snapshot(shared2) != before


def test_a_trace_store_failure_keeps_no_feedback_card(
    scenario_catalog: Catalog, stubs: list[Any], tmp_path: Any
) -> None:
    from jevtools.feedback import FeedbackLog

    log = FeedbackLog(tmp_path / "f.jsonl")
    r, _ = router(scenario_catalog, R2_SCRIPT, trace_store=Puts(failing=True), feedback=log)
    with pytest.raises(TraceStoreError):
        r.decide(R2_MESSAGES)
    assert r._cards == {}
    kept, _ = router(scenario_catalog, R2_SCRIPT, trace_store=Puts(), feedback=log)
    card = kept.decide(R2_MESSAGES)
    assert list(kept._cards) == [card.pending_id]


def test_a_trace_store_failure_on_a_resume_writes_no_verdict_and_keeps_the_card(
    scenario_catalog: Catalog, stubs: list[Any], tmp_path: Any
) -> None:
    """The verdict on a confirm card is written once the resumed decision is stored: a resume whose trace cannot be
    stored labels nothing and keeps the feedback card, and the retry labels it once."""
    from jevtools.feedback import FeedbackLog

    log, store = FeedbackLog(tmp_path / "f.jsonl"), Puts()
    r, _ = router(scenario_catalog, R2_SCRIPT, trace_store=store, feedback=log)
    card = r.decide(R2_MESSAGES)
    assert list(r._cards) == [card.pending_id]
    store.failing = True
    with pytest.raises(TraceStoreError):
        r.resume(card.pending_id or "", selection="ok")
    assert log.records() == [] and list(r._cards) == [card.pending_id] and r._verdicts == {}
    store.failing = False
    done = r.resume(card.pending_id or "", selection="ok")
    assert done.outcome is Outcome.EXECUTE
    assert [row.label for row in log.records()] == ["accepted"] and r._cards == {} and r._verdicts == {}


def test_a_commit_failure_on_a_resume_writes_no_verdict_and_keeps_the_card(
    scenario_catalog: Catalog, stubs: list[Any], tmp_path: Any
) -> None:
    """Review of op/integrate-r1: the verdict was written after the resumed decision was stored but before it was
    committed, and a commit that raised (the shared pending store's read failing in ``_remember``) put the card back
    with its verdict already in the log, so the retry labelled the one card a second time (``['edited',
    'accepted']``). The verdict is written once the decision is committed: a resume that raises writes none and keeps
    the card, and the retry labels it once."""
    from jevtools.adapters.pending import InMemoryPendingStore
    from jevtools.feedback import FeedbackLog

    class FlakyShared(InMemoryPendingStore):
        fail = False

        def get(self, key: str) -> Any:
            if self.fail:
                self.fail = False  # one failed read
                raise OSError("pending store down")
            return super().get(key)

    class ArmingStore:  # the put succeeds; the pending store's next read fails
        def __init__(self, shared: FlakyShared) -> None:
            self.shared, self.arm = shared, False

        def put(self, trace: Trace) -> None:
            if self.arm:
                self.shared.fail = True

    def script(request: DecisionRequest) -> Mapping[str, Any]:
        answers: dict[str, Any] = dict(R2_SCRIPT)
        if "reply" in request.questions:
            labels = list(request.questions["reply"].criteria)  # type: ignore[union-attr]
            answers["reply"] = {labels[0]: 0.9, "OTHER": 0.05, "CANCEL": 0.05}  # Jev reads the reply as Send
        return answers

    shared = FlakyShared()
    store = ArmingStore(shared)
    log = FeedbackLog(tmp_path / "f.jsonl")
    r, _ = router(scenario_catalog, script, trace_store=store, feedback=log, pending_store=shared,
                  test_double_cap=True)  # fmt: skip
    card = r.decide(R2_MESSAGES)
    assert card.outcome is Outcome.CONFIRM and list(r._cards) == [card.pending_id]
    store.arm = True
    with pytest.raises(OSError, match="pending store down"):
        # the card comes back (a test double needs a click): _commit -> _remember -> revive's read raises
        r.resume(card.pending_id or "", reply="yes please go ahead and send it now")
    store.arm = False
    assert log.records() == [] and list(r._cards) == [card.pending_id] and r._verdicts == {}
    done = r.resume(card.pending_id or "", selection="ok")
    assert done.outcome is Outcome.EXECUTE
    assert [row.label for row in log.records()] == ["accepted"] and r._cards == {} and r._verdicts == {}


class _RaisingBackend:
    """A backend whose every call raises a propagating ``JevtoolsError`` (as a cassette miss does), or, with
    ``hang``, never answers (an ``aresume`` a timeout cancels)."""

    name = "raising"
    test_double = True

    def __init__(self, *, hang: bool = False) -> None:
        self.hang = hang

    def decide(self, request: DecisionRequest) -> DecisionResponse:
        raise jt.JevtoolsError("cassette miss")

    async def adecide(self, request: DecisionRequest) -> DecisionResponse:
        if self.hang:
            import asyncio

            await asyncio.Event().wait()
        raise jt.JevtoolsError("cassette miss")


def test_a_resume_that_fails_in_an_effect_rolls_back_at_once(
    scenario_catalog: Catalog, stubs: list[Any], tmp_path: Any
) -> None:
    """Review of op/integrate: ``Router._drive`` never closed the flow, so a resume whose effect raised (a backend's
    propagating error) was rolled back only when the generator was collected. Until then its verdict stayed in
    ``_verdicts`` and labelled the next answer (an ``ok`` click logged ``edited``); afterwards the answered card was put
    back. The driver now closes the flow, as ``Agent._drive`` does: the card and no verdict are kept at once."""
    import gc

    from jevtools.feedback import FeedbackLog

    log = FeedbackLog(tmp_path / "f.jsonl")
    r, backend = router(scenario_catalog, R2_SCRIPT, feedback=log)
    card = r.decide(R2_MESSAGES)
    r.backend = _RaisingBackend()
    kept: list[BaseException] = []
    try:
        r.resume(card.pending_id or "", reply="hmm, something else entirely")
    except jt.JevtoolsError as exc:
        kept.append(exc)  # a retry loop's last_error keeps the traceback, and with it the flow
    assert r._verdicts == {} and list(r._cards) == [card.pending_id] and r._resuming == set()
    r.backend = backend
    assert r.resume(card.pending_id or "", selection="ok").outcome is Outcome.EXECUTE
    assert [row.label for row in log.records()] == ["accepted"]
    kept.clear()
    gc.collect()
    assert r._cards == {} and r._verdicts == {} and [row.label for row in log.records()] == ["accepted"]


async def test_an_aresume_cancelled_in_an_effect_rolls_back_at_once(
    scenario_catalog: Catalog, stubs: list[Any], tmp_path: Any
) -> None:
    """The async driver closes the flow too: an ``aresume`` a timeout cancels while it awaits Jev keeps the card and
    leaves no verdict for the next answer."""
    import asyncio

    from jevtools.feedback import FeedbackLog

    log = FeedbackLog(tmp_path / "f.jsonl")
    r, backend = router(scenario_catalog, R2_SCRIPT, feedback=log)
    card = await r.adecide(R2_MESSAGES)
    r.backend = _RaisingBackend(hang=True)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(r.aresume(card.pending_id or "", reply="hmm, something else entirely"), 0.2)
    assert r._verdicts == {} and list(r._cards) == [card.pending_id] and r._resuming == set()
    r.backend = backend
    assert (await r.aresume(card.pending_id or "", selection="ok")).outcome is Outcome.EXECUTE
    assert [row.label for row in log.records()] == ["accepted"]


def test_a_trace_store_failure_on_a_click_leaves_the_siblings_spent(stubs: list[Any]) -> None:
    """Review of op/integrate: CHANGELOG and THREAT_MODEL I16 said a failing store spends no sibling card, but the
    claim on the clicked card spends the other live cards of its call before the flow runs, and that stands (DECISIONS
    "§3.9 / §9.1 the trace store is stored inside the flow, before the card"): the clicked card stays live and remains
    the call's one live card."""
    from jevtools.demo.scenario import scenario_messages, scenario_router
    from tests.scenario import scripts

    store = Puts()
    r, _ = scenario_router(scripts.R2, trace_store=store)
    m = scenario_messages(scripts.R2_REQUEST, history=True)
    a = r.decide(m)
    b = r.decide([*m[:-1], {"role": "user", "content": "hi"}, {"role": "assistant", "content": "Hello."}, m[-1]])
    assert a.pending_id and b.pending_id and r._call_of[a.pending_id] == r._call_of[b.pending_id]
    store.failing = True
    with pytest.raises(TraceStoreError):
        r.resume(a.pending_id, selection="ok")
    assert a.pending_id in r.pendings and b.pending_id not in r.pendings
    assert r.spent_by(b.pending_id) == a.pending_id
    with pytest.raises(jt.UnknownPendingError):
        r.resume(b.pending_id, selection="ok")
    store.failing = False
    assert r.resume(a.pending_id, selection="ok").outcome is Outcome.EXECUTE


def test_a_trace_store_failure_releases_the_resume_claim(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    store = Puts()
    r, _ = router(scenario_catalog, R2_SCRIPT, trace_store=store)
    card = r.decide(R2_MESSAGES)
    store.failing = True
    with pytest.raises(TraceStoreError):
        r.resume(card.pending_id or "", selection="ok")
    assert r._resuming == set() and card.pending_id in r.pendings
    store.failing = False
    done = r.resume(card.pending_id or "", selection="ok")
    assert done.outcome is Outcome.EXECUTE and store.traces == [card.trace, done.trace]


async def test_adecide_awaits_aput_when_the_store_defines_it(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    class Async:
        def __init__(self) -> None:
            self.traces: list[Trace] = []

        def put(self, trace: Trace) -> str:
            raise AssertionError("the async driver awaits aput")

        async def aput(self, trace: Trace) -> str:
            self.traces.append(trace)
            return "sha256:" + "0" * 64

    store = Async()
    r, _ = router(scenario_catalog, R2_SCRIPT, trace_store=store)
    d = await r.adecide(R2_MESSAGES)
    done = await r.aresume(d.pending_id or "", selection="ok")
    assert store.traces == [d.trace, done.trace]


async def test_a_put_only_store_still_receives_async_decisions(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    store = Puts()
    r, _ = router(scenario_catalog, R2_SCRIPT, trace_store=store)
    d = await r.adecide(R2_MESSAGES)
    done = await r.aresume(d.pending_id or "", selection="ok")
    assert store.traces == [d.trace, done.trace]


def test_the_escalation_preliminary_is_not_stored(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    class Escalator:
        def __init__(self) -> None:
            self.seen: list[Decision] = []

        def escalate(self, messages: Any, tools: Any, decision: Decision) -> Any:
            self.seen.append(decision)
            return "I can't do that."

        async def aescalate(self, messages: Any, tools: Any, decision: Decision) -> Any:
            return self.escalate(messages, tools, decision)

    store = Puts()
    escalator = Escalator()
    script = {**R2_SCRIPT, "tool": {"send_email": 0.45, "create_event": 0.3, "NO_TOOL": 0.25}}
    r, _ = router(scenario_catalog, script, escalator=escalator, policy=fixed_gate_policy(), trace_store=store)
    d = r.decide(R2_MESSAGES)
    assert d.outcome is Outcome.ABSTAIN and store.traces == [d.trace]
    assert escalator.seen and escalator.seen[0].outcome is Outcome.ESCALATE


def test_every_decision_is_stored_exactly_once(scenario_catalog: Catalog, stubs: list[Any]) -> None:
    store = Puts()
    r, _ = router(scenario_catalog, _reply_script, trace_store=store)
    returned = [r.decide(R2_REQUEST)]
    returned.append(r.resume(returned[0].pending_id or "", reply="the gmail one please"))
    returned.append(r.resume(returned[1].pending_id or "", selection="ok"))
    checker = Router([NOTE_TOOL], backend=ScriptedBackend({"note.authorized": 0.99}), trace_store=store)
    returned.append(checker.check(NOTE_MESSAGES, {"name": "note", "arguments": {"text": "buy milk"}}))
    down = http_router(scenario_catalog, lambda request: httpx.Response(503, json={}), trace_store=store)
    returned.append(down.decide(R2_MESSAGES))  # P0
    assert returned[-1].rule.startswith("P0")
    assert [t.trace_id for t in store.traces] == [d.trace_id for d in returned]
