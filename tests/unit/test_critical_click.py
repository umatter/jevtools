"""A critical card is confirmed by a click, never by Jev's reading of a free-text reply (DECISIONS "§3.8.5 a critical
card needs a click"). A click is ``Router.resume(pending_id, selection=...)`` or a reply that code maps to an option
(``parse_short_reply``: an option text or number, ``yes``/``ok``/``send``, ``cancel``). A reply that only the
``reply`` Choice reads as ``ok`` brings back the same card under ``P9.critical.click_required``; a reply read as
``cancel`` or as a change works as before. ``tiers.<tier>.reply_confirms`` (off for critical) opts back in."""

from __future__ import annotations

import json
from typing import Any

import pytest

from jevtools.backends.scripted import ScriptedBackend
from jevtools.decision import Decision, idempotency_key
from jevtools.demo.scenario import demo_router
from jevtools.policy import (
    CLICK_REQUIRED_BAND,
    CRITICAL_CERTIFICATION_CASES,
    TIER_BANDS,
    Outcome,
    Policy,
    PolicyInput,
    PolicyResult,
    Tier,
    evaluate,
    require_click,
)
from jevtools.router import Router
from jevtools.trace import Trace, verify
from tests.scenario import scripts
from tests.scenario.fixtures import scenario_messages

MODEL = "~typesafe/jev-latest"
ARGS = {"from_account": "acc_7731", "to_account": "acc_2210", "amount": "250.00", "currency": "CHF"}
"""R3's card: Transfer 250.00 CHF from Savings to Checking."""
R3 = {**scripts.R3, "transfer_funds.currency": {"CHF": 0.97, "EUR": 0.01, "NONE_OF_THESE": 0.02}}
"""R3 with the currency stated outright (no ``NOT_STATED`` mass, which R3 decodes to the late default from the
account): ``jt.verify`` does not recompute that default in a resume round, whose pools it does not rebuild."""


class LiveLike(ScriptedBackend):
    """A scripted backend that does not declare itself a test double (stands in for a real Jev backend)."""

    test_double = False


def reading(reply: dict[str, float], base: dict[str, Any] | None = None) -> Any:
    """R3, then a resume round whose ``reply`` Choice reads the reply as ``reply`` says."""
    first = base or R3
    return lambda req: {**first, "reply": reply} if "reply" in req.questions else first


READ_AS_OK = {"Confirm": 0.95, "OTHER": 0.03, "CANCEL": 0.02}
READ_AS_CANCEL = {"Confirm": 0.02, "OTHER": 0.03, "CANCEL": 0.95}
READ_AS_ALT = {"Confirm": 0.02, "Travel savings · EUR · CH08…4410 instead": 0.93, "OTHER": 0.03, "CANCEL": 0.02}


def card(script: Any, *, policy: Policy | None = None, **kw: Any) -> tuple[Router, LiveLike, Decision]:
    backend = LiveLike(script, model=MODEL)
    router = demo_router(backend, policy=policy, **kw) if policy is not None else demo_router(backend, **kw)
    d = router.decide(scenario_messages(scripts.R3_REQUEST))
    assert (d.outcome, d.rule) == (Outcome.CONFIRM, "P9.critical.confirm_band") and d.call is not None
    assert d.call.arguments == ARGS
    return router, backend, d


def ctx(router: Router) -> Any:
    return router.context.with_messages(scenario_messages(scripts.R3_REQUEST))


# --------------------------------------------------------------------------------------------------------------------
# the policy setting
# --------------------------------------------------------------------------------------------------------------------


def test_only_the_critical_tier_requires_a_click_by_default() -> None:
    tiers = Policy().tiers
    assert (tiers.read.reply_confirms, tiers.write.reply_confirms, tiers.external.reply_confirms) == (True,) * 3
    assert tiers.critical.reply_confirms is False
    assert CLICK_REQUIRED_BAND == "click_required" and CLICK_REQUIRED_BAND in TIER_BANDS
    opted = Policy.from_toml_text("[tiers.critical]\nreply_confirms = true\n")
    assert opted.tiers.critical.reply_confirms is True and opted.sha256 != Policy().sha256
    assert Policy.from_toml_text("[tiers.external]\nreply_confirms = false\n").tiers.external.reply_confirms is False


def _input(tier: str, *, confirmed: bool = True, C: float = 0.85) -> PolicyInput:  # noqa: N803
    return PolicyInput(tools={"pay": 0.97, "NO_TOOL": 0.03}, chosen="pay", tier=Tier(tier), C=C, authorized=0.99,
                       confirmed=confirmed)  # fmt: skip


def test_require_click_turns_only_a_reply_confirmed_execute_into_a_card() -> None:
    policy = Policy()
    confirmed = evaluate(_input("critical"), policy)
    assert (confirmed.outcome, confirmed.rule) == (Outcome.EXECUTE, "P9.critical.confirmed")
    held = require_click(confirmed, _input("critical"), policy)
    assert (held.outcome, held.rule, held.ask) == (Outcome.CONFIRM, "P9.critical.click_required", "confirm")
    assert CLICK_REQUIRED_BAND in held.caps
    for tier in ("read", "write", "external"):  # replies still confirm there
        result = evaluate(_input(tier), policy)
        assert require_click(result, _input(tier), policy) == result
    opted = Policy.from_dict({"tiers": {"critical": {"reply_confirms": True}}})
    assert require_click(evaluate(_input("critical"), opted), _input("critical"), opted).outcome is Outcome.EXECUTE
    strict = Policy.from_dict({"tiers": {"external": {"reply_confirms": False}}})
    band = _input("external", C=0.6)  # in the confirm band: only the confirmation would execute it
    held = require_click(evaluate(band, strict), band, strict)
    assert (held.outcome, held.rule) == (Outcome.CONFIRM, "P9.external.click_required")
    own = _input("external", C=0.9)  # clears execute on its own: the reply's reading is not needed
    assert require_click(evaluate(own, strict), own, strict).rule == "P9.external.execute"
    # what is not a confirmed execute is left alone
    other = PolicyResult(outcome=Outcome.CONFIRM, rule="P9.critical.confirm_band", ask="confirm")
    assert require_click(other, _input("critical"), policy) == other


def test_certification_does_not_let_a_reply_confirm() -> None:
    """A certified critical tier auto-executes a call whose own C clears ``auto_execute``; that is the call's own
    standing, not a confirmation. Below it, a reply's reading still does not confirm: certification counts labelled
    requests, not readings of replies to cards."""
    certified = Policy.from_dict({"tiers": {"critical": {"auto_execute": 0.85}},
                                  "certified": {"critical_cases": CRITICAL_CERTIFICATION_CASES}})  # fmt: skip
    below = _input("critical", C=0.84)
    held = require_click(evaluate(below, certified), below, certified)
    assert (held.outcome, held.rule) == (Outcome.CONFIRM, "P9.critical.click_required")
    above = _input("critical", C=0.95)
    plain = require_click(evaluate(above, certified), above, certified)
    assert (plain.outcome, plain.rule) == (Outcome.EXECUTE, "P9.critical.execute")


# --------------------------------------------------------------------------------------------------------------------
# the router: a reply Jev reads as ok, a click, a cancel, a change
# --------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["yes please go ahead", "NO, cancel", "Sure, why not.", "Confirm it now"])
def test_a_reply_read_as_ok_brings_back_the_same_card(text: str) -> None:
    """Whatever the user wrote — a refusal included — a reply only Jev reads as the card's ``ok`` executes nothing:
    the same call comes back as a card under a new pending id, saying how to confirm it."""
    router, backend, d = card(reading(READ_AS_OK))
    r = router.resume(d.pending_id or "", reply=text)
    assert (r.outcome, r.rule) == (Outcome.CONFIRM, "P9.critical.click_required") and r.tool_calls == []
    assert r.call is not None and r.call.arguments == ARGS and len(backend.requests) == 2
    assert r.pending_id is not None and r.pending_id != d.pending_id
    assert r.prompt is not None and d.prompt is not None
    assert [o.id for o in r.prompt.options][0] == "ok" and r.prompt.options[0].text == "Confirm"
    assert r.prompt.text.startswith(d.prompt.text) and 'choose "Confirm" or reply "yes"' in r.prompt.text
    assert r.trace is not None and r.trace.outcome["caps"][-1] == CLICK_REQUIRED_BAND
    assert r.trace.policy_input is not None and r.trace.policy_input["confirmed"] is True
    # the click on the card that came back is the confirmation
    done = router.resume(r.pending_id, selection="ok")
    assert (done.outcome, done.rule) == (Outcome.EXECUTE, "P9.critical.confirmed") and len(backend.requests) == 2
    assert done.tool_calls[0].arguments == ARGS


@pytest.mark.parametrize("text", ["yes", "Yes.", "ok", "Confirm", "1"])
def test_a_reply_code_maps_to_ok_is_a_click(text: str) -> None:
    """``parse_short_reply`` maps these to the ``ok`` option in code: no Jev call, the user's own click."""
    router, backend, d = card(reading(READ_AS_CANCEL))  # Jev would read them as cancel: it is never asked
    done = router.resume(d.pending_id or "", reply=text)
    assert (done.outcome, done.rule) == (Outcome.EXECUTE, "P9.critical.confirmed") and len(backend.requests) == 1
    assert done.tool_calls[0].arguments == ARGS and done.rounds == 0


def test_a_reply_read_as_cancel_still_cancels() -> None:
    router, _, d = card(reading(READ_AS_CANCEL))
    r = router.resume(d.pending_id or "", reply="No, don't do that")
    assert (r.outcome, r.rule) == (Outcome.ABSTAIN, "P1.tool.no_tool") and r.tool_calls == []
    assert verify(r.trace, catalog=router.catalog).ok


def test_a_reply_read_as_a_change_still_rebinds() -> None:
    """A reply read as the runner-up option binds it (at the reply's p) as before: the new call is not the card's,
    so it is decided afresh (here a menu: the reply's p is a coin flip away from the card's) and executes nothing,
    never as ``click_required``."""
    router, _, d = card(reading(READ_AS_ALT))
    r = router.resume(d.pending_id or "", reply="from travel savings instead")
    assert r.outcome is not Outcome.EXECUTE and r.rule != "P9.critical.click_required" and r.tool_calls == []
    assert r.call is not None and r.call.arguments["from_account"] == "acc_4410"


def test_operators_can_let_a_reply_confirm_a_critical_card() -> None:
    policy = Policy.from_toml_text("[tiers.critical]\nreply_confirms = true\n")
    router, _, d = card(reading(READ_AS_OK), policy=policy)
    r = router.resume(d.pending_id or "", reply="yes please go ahead")
    assert (r.outcome, r.rule) == (Outcome.EXECUTE, "P9.critical.confirmed") and r.tool_calls[0].arguments == ARGS
    assert verify(r.trace, catalog=router.catalog, policy=policy).ok
    # the same trace under the default policy: the execute is one the default never makes
    assert "policy" in {c.name for c in verify(r.trace, catalog=router.catalog).failures}


def test_on_a_test_double_the_card_comes_back_as_click_required() -> None:
    """The click requirement is the policy's and comes first; the test-double cap has nothing left to cap."""
    backend = ScriptedBackend(reading(READ_AS_OK), model=MODEL)
    router = demo_router(backend, test_double_cap=True)
    d = router.decide(scenario_messages(scripts.R3_REQUEST))
    r = router.resume(d.pending_id or "", reply="yes please go ahead")
    assert (r.outcome, r.rule) == (Outcome.CONFIRM, "P9.critical.click_required") and r.tool_calls == []
    assert verify(r.trace, catalog=router.catalog).ok


# --------------------------------------------------------------------------------------------------------------------
# jt.verify
# --------------------------------------------------------------------------------------------------------------------


def test_both_honest_paths_verify() -> None:
    router, _, d = card(reading(READ_AS_OK))
    r = router.resume(d.pending_id or "", reply="yes please go ahead")
    assert r.trace is not None and d.trace is not None
    report = verify(r.trace, catalog=router.catalog, context=ctx(router))
    assert report.ok, report.failures
    done = router.resume(r.pending_id or "", selection="ok")
    report = verify(done.trace, catalog=router.catalog, context=ctx(router), card=r.trace)
    assert report.ok and done.outcome is Outcome.EXECUTE, report.failures
    clicked = router.resume(d.pending_id or "", selection="ok")  # the first card, clicked directly
    report = verify(clicked.trace, catalog=router.catalog, card=d.trace)
    assert report.ok and clicked.outcome is Outcome.EXECUTE, report.failures


def _forge_execute(trace: Trace) -> Trace:
    doc = json.loads(trace.to_json())
    doc["outcome"] = {"value": "execute", "rule": "P9.critical.confirmed", "bottleneck": None, "shape": None,
                      "caps": doc["outcome"].get("caps", [])[:-1]}  # fmt: skip
    doc["idempotency_key"] = idempotency_key(doc["trace_id"], doc["call"]["name"], doc["call"]["arguments"])
    return Trace.from_doc(doc)


def test_a_forged_execute_on_a_reply_fails_verify() -> None:
    router, _, d = card(reading(READ_AS_OK))
    r = router.resume(d.pending_id or "", reply="NO, cancel")
    assert r.trace is not None
    forged = _forge_execute(r.trace)
    for context in (None, ctx(router)):
        report = verify(forged, catalog=router.catalog, context=context)
        assert "policy" in {c.name for c in report.failures}, report.checks
    assert "policy" in {c.name for c in verify(forged).failures}  # without a catalog too


# --------------------------------------------------------------------------------------------------------------------
# a Router.check card of a critical tool
# --------------------------------------------------------------------------------------------------------------------


PAYOUT: dict[str, Any] = {"type": "function", "function": {
    "name": "refund_payment", "description": "Refund a payment to the customer.", "x-jev": {"risk": "critical"},
    "parameters": {"type": "object", "required": ["payment_id"], "properties": {
        "payment_id": {"type": "string", "description": "The payment to refund"}}}}}  # fmt: skip


def _check_picker(reply: str) -> Any:
    def script(request: Any) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for qid, question in request.questions.items():
            if question.type != "choice":
                out[qid] = 0.99
                continue
            labels = list(question.criteria)
            want = {"tool": "refund_payment", "refund_payment.payment_id": "pay_123", "reply": reply}.get(qid)
            pick = want if want in labels else next(s for s in ("NOT_STATED", "OTHER", "NO_TOOL", labels[-1])
                                                    if s in labels)  # fmt: skip
            rest = [label for label in labels if label != pick]
            out[qid] = {pick: 0.98, **{label: 0.02 / len(rest) for label in rest}}
        return out

    return script


def test_a_free_text_yes_on_a_critical_check_card_needs_a_click() -> None:
    """``Router.check``'s card binds the card's values on a reply read as ``ok``; on a critical tool that reading is
    not a confirmation either. The exact ``yes`` is a click and runs the shown call."""
    messages = [{"role": "user", "content": "Please refund payment pay_123."}]
    proposed = {"name": "refund_payment", "arguments": {"payment_id": "pay_123"}}
    router = Router([PAYOUT], backend=LiveLike(_check_picker("Confirm"), model=MODEL))
    first = router.check(messages, proposed)
    assert first.outcome is Outcome.CONFIRM and first.pending is not None, first.rule
    r = router.resume(first.pending, reply="Yes, please go ahead.")
    assert (r.outcome, r.rule) == (Outcome.CONFIRM, "P9.critical.click_required") and r.tool_calls == []
    assert r.call is not None and r.call.arguments == {"payment_id": "pay_123"}
    assert r.trace is not None and "card_rounds" in r.trace.outcome
    report = verify(r.trace, catalog=router.catalog)
    assert report.ok, report.failures
    assert "policy" in {c.name for c in verify(_forge_execute(r.trace), catalog=router.catalog).failures}
    done = router.resume(r.pending_id or "", reply="yes")
    assert (done.outcome, done.rule) == (Outcome.EXECUTE, "P9.critical.confirmed")
    assert done.tool_calls[0].arguments == {"payment_id": "pay_123"}
