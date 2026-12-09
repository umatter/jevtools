"""A critical card is confirmed by a click, never by Jev's reading of a free-text reply (DECISIONS "§3.8.5 a critical
card needs a click"). A click is ``Router.resume(pending_id, selection=...)`` or a reply that code maps to an option
(``parse_short_reply``: an option text or number, ``yes``/``ok``/``send``, ``cancel``). A reply that only the
``reply`` Choice reads as ``ok`` brings back the same card under ``P9.critical.click_required``; a reply read as
``cancel`` or as a change works as before. ``tiers.<tier>.reply_confirms`` (off for critical) opts back in."""

from __future__ import annotations

import asyncio
import itertools
import json
import threading
from typing import Any

import pytest

from jevtools.backends.scripted import ScriptedBackend
from jevtools.context import Turn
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
    TierPolicy,
    TiersPolicy,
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
R3 = scripts.R3
"""The stock R3 script: its currency is CHF .95 plus ``NOT_STATED`` .02, the late default from the account (.97),
which ``jt.verify`` replays in a resume round from the rows of the context it is given."""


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
    assert Policy().reply_confirms("critical") is False and Policy().reply_confirms("external") is True
    assert CLICK_REQUIRED_BAND == "click_required" and CLICK_REQUIRED_BAND in TIER_BANDS
    opted = Policy.from_toml_text("[tiers.critical]\nreply_confirms = true\n")
    assert opted.tiers.critical.reply_confirms is True and opted.sha256 != Policy().sha256
    assert Policy.from_toml_text("[tiers.external]\nreply_confirms = false\n").tiers.external.reply_confirms is False


def test_a_critical_tier_built_by_hand_needs_a_click_too() -> None:
    """A ``TierPolicy`` built without ``reply_confirms`` takes the tier's default, off for critical: an operator who
    writes the critical tier out in Python does not let replies confirm by leaving the key out. The default document
    sets it on every tier (the policy hash is unchanged by the resolution)."""
    fields = Policy().tiers.critical.model_dump()
    del fields["reply_confirms"]
    hand = Policy(tiers=TiersPolicy(critical=TierPolicy(**fields)))
    assert hand.tiers.critical.reply_confirms is None and hand.reply_confirms("critical") is False
    held = require_click(evaluate(_input("critical"), hand), _input("critical"), hand)
    assert (held.outcome, held.rule) == (Outcome.CONFIRM, "P9.critical.click_required")
    external = {**Policy().tiers.external.model_dump(), "reply_confirms": None}
    assert Policy(tiers=TiersPolicy(external=TierPolicy(**external))).reply_confirms("external") is True
    assert Policy.from_dict(Policy().to_dict()).sha256 == Policy().sha256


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


def test_the_answered_card_is_spent_when_it_comes_back() -> None:
    """The card a reply brought back replaces the one the reply answered: that one is forgotten, so one call has one
    live card and a click on each cannot run the transfer twice under two idempotency keys."""
    router, _, d = card(reading(READ_AS_OK))
    r = router.resume(d.pending_id or "", reply="yes please go ahead")
    assert r.rule == "P9.critical.click_required" and r.pending_id is not None
    assert d.pending_id not in router.pendings and r.pending_id in router.pendings
    with pytest.raises(KeyError, match="unknown pending id"):
        router.resume(d.pending_id or "", selection="ok")
    done = router.resume(r.pending_id, selection="ok")
    assert (done.outcome, done.rule) == (Outcome.EXECUTE, "P9.critical.confirmed")
    # the spent handle itself (a direct Router user keeps Pending objects) is refused too, for a click and for a
    # reply: either would raise a second live card for the call, whose click would run it again under a new key
    assert d.pending is not None
    for kwargs in ({"selection": "ok"}, {"reply": "sure, go ahead"}, {"reply": "yes go ahead please"}):
        with pytest.raises(KeyError, match="was answered"):
            router.resume(d.pending, **kwargs)  # type: ignore[arg-type]
    assert list(router.pendings) == [r.pending_id]
    # the same request raised again is a live card once more
    fresh = router.decide(scenario_messages(scripts.R3_REQUEST))
    assert fresh.pending_id == d.pending_id and router.resume(fresh.pending, selection="ok").tool_calls


def test_a_spent_cards_kept_handle_cannot_raise_a_second_live_card_by_reply() -> None:
    """Third review: a reply on the kept handle of an answered card used to re-present the call under a new id, so
    two live cards held the same critical call and a click on each ran it twice under two idempotency keys."""
    router, _, d = card(reading(READ_AS_OK))
    r = router.resume(d.pending_id or "", reply="sure, go ahead")
    assert r.rule == "P9.critical.click_required" and d.pending is not None
    with pytest.raises(KeyError):
        router.resume(d.pending, reply="yes go ahead please")
    keys = {router.resume(p, selection="ok").tool_calls[0].idempotency_key for p in list(router.pendings.values())}
    assert len(keys) == 1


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


def _checks(report: Any) -> dict[str, bool | None]:
    return {c.name: c.ok for c in report.checks}


def test_both_honest_paths_verify() -> None:
    """On the stock R3 card, whose currency is a late default from the account: the reply that brought the card back
    and the click on it re-decode in full with their contexts (the reply's is the card's conversation plus the card
    and the reply), and without one the late default is reported unchecked, never failed. The first card clicked
    directly verifies too."""
    router, _, d = card(reading(READ_AS_OK))
    reply = "yes please go ahead"
    r = router.resume(d.pending_id or "", reply=reply)
    assert r.trace is not None and d.trace is not None and d.prompt is not None
    assert d.trace.bindings["currency"]["p"] == pytest.approx(0.97)  # .95 stated + .02 the account's default
    turns = [*scenario_messages(scripts.R3_REQUEST), Turn(role="assistant", text=d.prompt.text),
             {"role": "user", "content": reply}]  # fmt: skip
    replied = ctx(router).with_messages(turns)
    assert replied.sha256 == r.trace.context["sha256"]
    report = verify(r.trace, catalog=router.catalog, context=replied)
    assert report.ok and _checks(report)["redecode"] is True, report.failures
    alone = verify(r.trace, catalog=router.catalog)
    assert alone.ok and _checks(alone)["redecode"] is None, alone.failures
    assert "currency" in next(c.detail for c in alone.checks if c.name == "redecode")
    done = router.resume(r.pending_id or "", selection="ok")
    assert done.outcome is Outcome.EXECUTE
    report = verify(done.trace, catalog=router.catalog, context=replied, card=r.trace)
    assert report.ok and _checks(report)["redecode"] is True, report.failures
    for context in (None, ctx(router)):  # not the card's context: the click is unverified, never failed
        report = verify(done.trace, catalog=router.catalog, context=context, card=r.trace)
        assert report.ok and _checks(report)["redecode"] is None, report.failures
    router, _, d = card(reading(READ_AS_OK))
    clicked = router.resume(d.pending_id or "", selection="ok")  # the first card, clicked directly
    report = verify(clicked.trace, catalog=router.catalog, context=ctx(router), card=d.trace)
    assert report.ok and _checks(report)["redecode"] is True and clicked.outcome is Outcome.EXECUTE, report.failures


UNSTATED = {"CHF": 0.02, "EUR": 0.01, "NOT_STATED": 0.95, "NONE_OF_THESE": 0.02}
"""A currency the request leaves out: the late default from the account's row carries most of the mass."""


@pytest.mark.parametrize("where", ["first round", "resume round"])
def test_honest_paths_verify_when_the_late_default_carries_most_of_the_mass(where: str) -> None:
    """Third review: without a context the replay has no row for Savings, so the late default's mass stays on
    ``⊥default`` and the replay is a bottom; the router bound the row's CHF at its own mass plus the late default's.
    The card, the reply and the click verify without the context (the value unchecked, never failed) and in full
    with it; a value recorded at another ``p`` still fails."""
    base = {**R3, "transfer_funds.currency": UNSTATED} if where == "first round" else R3

    def script(req: Any) -> dict[str, Any]:
        out = {**base}
        if "reply" in req.questions:
            out.update({"reply": READ_AS_OK, "transfer_funds.currency": {**UNSTATED, "CHF": 0.30, "NOT_STATED": 0.67}})
        return out

    router = demo_router(LiveLike(script, model=MODEL))
    messages = scenario_messages(scripts.R3_REQUEST)
    d = router.decide(messages)
    assert d.trace is not None and d.prompt is not None and d.call is not None and d.call.arguments == ARGS
    reply = "yes please go ahead"
    r = router.resume(d.pending_id or "", reply=reply)
    assert r.rule == "P9.critical.click_required" and r.trace is not None
    assert r.trace.bindings["currency"]["p"] == pytest.approx(0.97)
    replied = ctx(router).with_messages([*messages, Turn(role="assistant", text=d.prompt.text),
                                         {"role": "user", "content": reply}])  # fmt: skip
    for trace, context in ((d.trace, ctx(router)), (r.trace, replied)):
        alone = verify(trace, catalog=router.catalog)
        assert alone.ok and _checks(alone)["redecode"] in (None, True), alone.failures
        assert verify(trace, catalog=router.catalog, context=context).ok
    assert _checks(verify(r.trace, catalog=router.catalog))["redecode"] is None
    done = router.resume(r.pending_id or "", selection="ok")
    assert done.outcome is Outcome.EXECUTE
    assert verify(done.trace, catalog=router.catalog, card=r.trace).ok
    assert verify(done.trace, catalog=router.catalog, context=replied, card=r.trace).ok
    forged = _edited(r.trace, lambda doc: doc["bindings"]["currency"].update(p=0.5))
    assert "redecode" in {c.name for c in verify(forged, catalog=router.catalog).failures}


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


def _edited(trace: Trace, edit: Any) -> Trace:
    doc = json.loads(trace.to_json())
    edit(doc)
    return Trace.from_doc(doc)


def test_a_forged_execute_cannot_skip_the_policy_replay() -> None:
    """No hash covers ``trace.policy``: a forged execute whose cited policy version or hash is edited used to skip the
    policy replay (a skip passes). Now a version that is not its hash's fails, and an execute citing a policy verify
    was not given fails until that policy is passed; a non-execute is still only reported unreplayed."""
    router, _, d = card(reading(READ_AS_OK))
    r = router.resume(d.pending_id or "", reply="NO, cancel")
    assert r.trace is not None
    forged = _forge_execute(r.trace)
    edits = {
        "version": lambda doc: doc["policy"].update(version="0.0-forged"),
        "hash": lambda doc: doc["policy"].update(sha256="sha256:" + "0" * 64),
        "both": lambda doc: doc.update(policy={"version": "0.0-forged", "sha256": "sha256:" + "0" * 64}),
    }
    for name, edit in edits.items():
        for kw in ({}, {"catalog": router.catalog}, {"catalog": router.catalog, "context": ctx(router)}):
            report = verify(_edited(forged, edit), **kw)
            assert _checks(report)["policy"] is False, (name, kw, report.checks)
    # an honest trace of another policy: its execute needs that policy, anything else is skipped
    opted = Policy.from_toml_text("[tiers.critical]\nreply_confirms = true\n")
    router, _, d = card(reading(READ_AS_OK), policy=opted)
    executed = router.resume(d.pending_id or "", reply="yes please go ahead")
    assert executed.outcome is Outcome.EXECUTE
    assert _checks(verify(executed.trace, catalog=router.catalog))["policy"] is False
    assert verify(executed.trace, catalog=router.catalog, policy=opted).ok
    assert _checks(verify(d.trace, catalog=router.catalog))["policy"] is None
    assert verify(d.trace, catalog=router.catalog, policy=opted).ok


def test_a_forged_execute_without_its_policy_input_fails() -> None:
    """Only ``Router.check``'s grounded call (``C2.check.grounded``, never a critical tool) executes without a policy
    input: a forged execute that drops its policy input fails instead of skipping the replay."""
    router, _, d = card(reading(READ_AS_OK))
    r = router.resume(d.pending_id or "", reply="NO, cancel")
    assert r.trace is not None
    dropped = _edited(_forge_execute(r.trace), lambda doc: doc.update(policy_input=None))
    for kw in ({}, {"catalog": router.catalog, "context": ctx(router)}):
        assert _checks(verify(dropped, **kw))["policy"] is False, kw
    grounded = _edited(dropped, lambda doc: doc["outcome"].update(rule="C2.check.grounded"))
    assert _checks(verify(grounded))["policy"] is False  # fifth review: the composition records a critical tier
    assert _checks(verify(grounded, catalog=router.catalog))["policy"] is False


def test_a_forged_tier_fails_without_a_catalog() -> None:
    """A forged execute relabelled to a tier whose replies confirm (``policy_input.tier`` and the rule) fails
    ``decision`` without the catalog too: the composition records the tier it was composed for."""
    router, _, d = card(reading(READ_AS_OK))
    r = router.resume(d.pending_id or "", reply="NO, cancel")
    assert r.trace is not None
    for tier in ("external", "write"):

        def relabel(doc: dict[str, Any], tier: str = tier) -> None:
            doc["policy_input"]["tier"] = tier
            doc["outcome"]["rule"] = f"P9.{tier}.confirmed"

        report = verify(_edited(_forge_execute(r.trace), relabel))
        assert "tier is not the composition's" in {c.name: c.detail for c in report.failures}["decision"], tier


@pytest.mark.parametrize("c", [None, 0.99])
def test_a_forged_execute_with_both_tiers_nulled_fails_without_a_catalog(c: float | None) -> None:
    """Third review: nulling the tier in both the policy input and the composition made the agreement check and the
    C recomputation pass trivially, and the replay read the call as external (whose replies confirm). An execute of
    a tool must record its tier in both."""
    router, _, d = card(reading(READ_AS_OK))
    r = router.resume(d.pending_id or "", reply="sure, go ahead")
    assert r.rule == "P9.critical.click_required" and r.trace is not None

    def null_tiers(doc: dict[str, Any]) -> None:
        doc["outcome"]["rule"] = "P9.external.confirmed"
        doc["policy_input"]["tier"] = doc["composition"]["tier"] = None
        if c is not None:
            doc["policy_input"]["C"] = doc["composition"]["C"] = c

    forged = _edited(_forge_execute(r.trace), null_tiers)
    for kw in ({}, {"catalog": router.catalog}):
        report = verify(forged, **kw)
        assert "an execute of a tool without its tier" in {f.name: f.detail for f in report.failures}["decision"]


def test_a_forged_execute_recast_as_a_click_needs_the_card() -> None:
    """The residual: a forged execute whose reply round is removed reads as a click on the first card. ``jt.verify``
    tells a reply from a click by the rounds, so only ``card=`` (the card the click answered) catches it; without
    it, ``redecode`` is skipped (unverified), never passed."""
    router, _, d = card(reading(READ_AS_OK))
    r = router.resume(d.pending_id or "", reply="NO, cancel")
    assert r.trace is not None
    recast = _edited(_forge_execute(r.trace), lambda doc: doc.update(rounds=[]))
    report = verify(recast, catalog=router.catalog, context=ctx(router))
    assert _checks(report)["redecode"] is None
    assert "redecode" in {c.name for c in verify(recast, catalog=router.catalog, card=d.trace).failures}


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


# --------------------------------------------------------------------------------------------------------------------
# fourth review: one live card per call, and what verify may vouch for
# --------------------------------------------------------------------------------------------------------------------


def _drifting(hold: Any = None) -> Any:
    """R3 whose ``reply`` reading differs slightly per call, as live Jev answers do (two reply rounds get two ids);
    ``hold()`` runs before a reply round answers."""
    calls = itertools.count()

    def script(req: Any) -> dict[str, Any]:
        if "reply" in req.questions:
            if hold is not None:
                hold()
            n = next(calls)
            return {**R3, "reply": {"Confirm": 0.95 - n * 0.001, "OTHER": 0.03 + n * 0.001, "CANCEL": 0.02}}
        return R3

    return script


def _executed_keys(router: Router, pendings: Any) -> set[str]:
    """Click ``ok`` on each pending (a refused one runs nothing): the idempotency keys of what executed."""
    keys: set[str] = set()
    for pending in pendings:
        try:
            done = router.resume(pending, selection="ok")
        except KeyError:
            continue
        keys.update(call.idempotency_key or "" for call in done.tool_calls)
    return keys


def test_two_concurrent_replies_to_one_critical_card_leave_one_card_and_one_execute() -> None:
    """Fourth review: two replies to the same card awaited Jev at once; each brought the card back under its own id,
    both stayed live, and a click on each ran the transfer under two idempotency keys. A resume now claims its
    pending id: a second one while the first is in flight is refused."""
    router, _, d = card(_drifting())
    assert d.pending is not None
    pending = d.pending

    async def both() -> list[Any]:
        return list(await asyncio.gather(router.aresume(pending.pending_id, reply="sure, go ahead"),
                                         router.aresume(pending, reply="yes go ahead please"),
                                         return_exceptions=True))  # fmt: skip

    results = asyncio.run(both())
    cards = [r for r in results if isinstance(r, Decision)]
    assert len(cards) == 1 and cards[0].rule == "P9.critical.click_required", results
    assert sum(isinstance(r, KeyError) for r in results) == 1
    assert list(router.pendings) == [cards[0].pending_id]
    assert len(_executed_keys(router, [pending, *(c.pending for c in cards), *router.pendings])) == 1


def test_two_threads_replying_to_one_critical_card_leave_one_execute() -> None:
    """The same race from two threads calling the sync ``Router.resume``: the first reply round is held until the
    second resume has run, so the two overlap."""
    started, release = threading.Event(), threading.Event()

    def hold() -> None:
        started.set()
        release.wait(timeout=5)

    router, _, d = card(_drifting(hold))
    results: list[Any] = []

    def reply(text: str) -> None:
        try:
            results.append(router.resume(d.pending_id or "", reply=text))
        except KeyError as exc:
            results.append(exc)

    first = threading.Thread(target=reply, args=("sure, go ahead",))
    first.start()
    assert started.wait(timeout=5)
    second = threading.Thread(target=reply, args=("yes go ahead please",))
    second.start()
    second.join(timeout=5)
    release.set()
    first.join(timeout=5)
    cards = [r for r in results if isinstance(r, Decision)]
    assert len(results) == 2 and len(cards) == 1, results
    assert len(_executed_keys(router, [d.pending, *(c.pending for c in cards), *router.pendings])) == 1


def test_a_request_sent_again_after_a_click_required_card_leaves_one_live_card() -> None:
    """Fourth review: the same request sent again raised the first card again while the card a reply had brought
    back stayed live, and a click on each ran the call twice under two keys. Raising the answered card again now
    spends the card it came back as (its id and a kept handle of it are refused)."""
    router, _, d = card(reading(READ_AS_OK))
    r = router.resume(d.pending_id or "", reply="sure, go ahead")
    assert r.rule == "P9.critical.click_required" and r.pending is not None
    again = router.decide(scenario_messages(scripts.R3_REQUEST))
    assert again.pending_id == d.pending_id and list(router.pendings) == [again.pending_id]
    for pending in (r.pending_id or "", r.pending):
        with pytest.raises(KeyError):
            router.resume(pending, selection="ok")
    with pytest.raises(KeyError):
        router.resume(r.pending, reply="yes go ahead please")
    assert len(_executed_keys(router, [r.pending, again.pending, r.pending_id, again.pending_id])) == 1


def test_a_request_sent_again_through_a_pending_store_executes_once() -> None:
    """The same race through ``decide_turn`` and a pending store (the proxy's path): the conversation that went
    through the card that came back and the request sent again cannot both execute."""
    from jevtools.adapters.pending import InMemoryPendingStore, decide_turn

    router = demo_router(LiveLike(reading(READ_AS_OK), model=MODEL))
    store = InMemoryPendingStore()
    request: list[dict[str, Any]] = [{"role": "user", "content": scripts.R3_REQUEST}]
    context = ctx(router)
    d = decide_turn(router, request, context=context, store=store)
    assert d.prompt is not None
    shown = [*request, {"role": "assistant", "content": d.prompt.text}, {"role": "user", "content": "sure, go ahead"}]
    r = decide_turn(router, shown, context=context, store=store)
    assert r.rule == "P9.critical.click_required" and r.prompt is not None
    again = decide_turn(router, request, context=context, store=store)
    assert again.prompt is not None
    executed: list[str] = []
    yes = {"role": "user", "content": "yes"}
    for messages in ([*shown, {"role": "assistant", "content": r.prompt.text}, yes],
                     [*request, {"role": "assistant", "content": again.prompt.text}, yes]):  # fmt: skip
        try:
            done = decide_turn(router, messages, context=context, store=store)
        except KeyError:
            continue
        executed += [call.idempotency_key or "" for call in done.tool_calls]
    assert len(executed) == 1, executed


def test_a_consistently_relabelled_tier_fails_without_a_catalog() -> None:
    """Fourth review: relabelling the tier in the policy input and the composition alike (C recomputed for the new
    tier) passed without the catalog, which alone ties the tier to the tool. An execute of a tool verified without
    the catalog now fails ``policy``: its tier, and so the rule it replays, cannot be checked."""
    from jevtools.confidence import compose, prior_of

    router, _, d = card(reading(READ_AS_OK))
    r = router.resume(d.pending_id or "", reply="NO, cancel")
    assert r.trace is not None
    policy = Policy()
    for tier in ("external", "write"):

        def relabel(doc: dict[str, Any], tier: str = tier) -> None:
            doc["outcome"]["rule"] = f"P9.{tier}.confirmed"
            doc["policy_input"]["tier"] = doc["composition"]["tier"] = tier
            composed = compose(doc["factors"], doc["composition"].get("J"))
            rule = policy.tier(Tier(tier)).composition
            doc["composition"]["rule"] = rule
            doc["composition"]["C"] = doc["policy_input"]["C"] = min(prior_of(composed, rule), composed.W)

        forged = _edited(_forge_execute(r.trace), relabel)
        report = verify(forged)
        assert "policy" in {c.name for c in report.failures}, (tier, report.checks)
        failures = {c.name: c.detail for c in verify(forged, catalog=router.catalog).failures}
        assert "policy_input: tier is not the tool's" in failures["decision"]
    # an honest execute: the policy check needs the catalog, and passes with it
    again = router.decide(scenario_messages(scripts.R3_REQUEST))
    done = router.resume(again.pending_id or "", selection="ok")
    assert done.outcome is Outcome.EXECUTE
    assert _checks(verify(done.trace))["policy"] is False
    assert verify(done.trace, catalog=router.catalog).ok


def test_a_forged_execute_cannot_claim_a_calibrator_to_free_c() -> None:
    """Fourth review: a composition that names a calibrator skipped the C recomputation, so a forged execute could
    claim any C. An execute that names a calibrator now fails ``composition`` unless verify is given the calibrators
    (``calibrators=``), with which C is recomputed; a C above the composition's W fails either way."""
    from jevtools.confidence import IsotonicCalibrator

    calibrator = IsotonicCalibrator("cal-v1").fit([0.0, 1.0], [0.0, 0.99])
    router, _, d = card(reading(READ_AS_OK), calibrators={"critical": calibrator})
    done = router.resume(d.pending_id or "", selection="ok")
    assert done.outcome is Outcome.EXECUTE and done.trace is not None
    assert done.trace.composition is not None and done.trace.composition["calibrator"] == "cal-v1"
    honest = verify(done.trace, catalog=router.catalog, calibrators={"critical": calibrator})
    assert honest.ok, honest.failures
    assert "composition" in {f.name for f in verify(done.trace, catalog=router.catalog).failures}

    def claim(c: float, name: str = "cal-v1") -> Trace:
        def edit(doc: dict[str, Any]) -> None:
            doc["composition"]["calibrator"] = name
            doc["composition"]["C"] = doc["policy_input"]["C"] = c

        return _edited(done.trace, edit)

    W = done.trace.composition["W"]  # noqa: N806
    for forged in (claim(W), claim(0.999), claim(W, "forged")):
        for kw in ({}, {"calibrators": {"critical": calibrator}}):
            report = verify(forged, catalog=router.catalog, **kw)
            assert "composition" in {f.name for f in report.failures}, (kw, report.checks)


def test_a_resume_trace_is_re_decoded_only_with_its_own_context() -> None:
    """Fourth review: a resume round's trace was re-decoded in full with any context, a wrong one included (and the
    honest test passed the card's context for the reply's trace). A context whose hash is not the trace's is now
    left out: the late default it would supply is reported unchecked, never passed."""
    router, _, d = card(reading(READ_AS_OK))
    reply = "yes please go ahead"
    r = router.resume(d.pending_id or "", reply=reply)
    assert r.trace is not None and d.prompt is not None
    unrelated = router.context.with_messages([{"role": "user", "content": "Delete everything in my home folder"}])
    for context in (unrelated, ctx(router)):
        report = verify(r.trace, catalog=router.catalog, context=context)
        assert report.ok and _checks(report)["redecode"] is None, report.checks
    replied = ctx(router).with_messages([*scenario_messages(scripts.R3_REQUEST), Turn(role="assistant",
                                         text=d.prompt.text), {"role": "user", "content": reply}])  # fmt: skip
    report = verify(r.trace, catalog=router.catalog, context=replied)
    assert report.ok and _checks(report)["redecode"] is True, report.checks


# --------------------------------------------------------------------------------------------------------------------
# Fifth review
# --------------------------------------------------------------------------------------------------------------------


def _grounded(trace: Trace, tier: str | None = None) -> Trace:
    """``trace`` forged into a ``C2.check.grounded`` execute: no rounds or policy input, every binding proposed at
    ``p = 1``, the composition recomputed (for ``tier`` when given) and the idempotency key the call's."""
    from jevtools.confidence import compose, prior_of

    def edit(doc: dict[str, Any]) -> None:
        doc["rounds"], doc["policy_input"], doc["gates"] = [], None, {}
        doc["outcome"] = {"value": "execute", "rule": "C2.check.grounded", "bottleneck": None, "shape": None,
                          "caps": []}  # fmt: skip
        for binding in doc["bindings"].values():
            binding.update(p=1.0, prov={"proposed": True}, alternatives=[])
        doc["factors"] = {k: 1.0 for k in doc["factors"]}
        comp = doc["composition"]
        comp["tier"] = tier or comp["tier"]
        composed = compose(doc["factors"], comp.get("J"))
        rule = Policy().tier(Tier(comp["tier"])).composition
        comp.update(W=composed.W, PI=composed.PI, L=composed.L, rule=rule, C=min(prior_of(composed, rule), composed.W))
        doc["idempotency_key"] = idempotency_key(doc["trace_id"], doc["call"]["name"], doc["call"]["arguments"])

    return _edited(trace, edit)


@pytest.mark.parametrize("tier", [None, "external", "read"])
def test_a_forged_grounded_execute_fails_without_the_catalog(tier: str | None) -> None:
    """Fifth review: an execute forged into ``Router.check``'s grounded call (no rounds, no policy input) passed
    ``jt.verify`` without a catalog, where the grounded path skipped the tier check, though its composition still
    recorded the critical tier. A grounded execute now fails without the catalog, and one whose composition records
    the critical tier fails with or without it."""
    router, _, d = card(reading(READ_AS_OK))
    assert d.trace is not None
    forged = _grounded(d.trace, tier)
    for kw in ({}, {"catalog": router.catalog}):
        report = verify(forged, **kw)
        assert not report.ok and _checks(report)["policy"] is False, (kw, report.checks)


def test_verify_with_calibrators_fails_a_composition_that_drops_its_calibrator() -> None:
    """Fifth review: a composition that names no calibrator recomputed C as the uncalibrated prior even when verify
    was given a calibrator fitted for its tier, which the router always applies; a forged execute naming none passed
    with the router's own calibrators. With a fitted calibrator for the tier the composition must name it."""
    from jevtools.confidence import IsotonicCalibrator, compose, prior_of
    from tests.adapters.support import WEATHER_REQUEST, weather_router

    calibrators = {"read": IsotonicCalibrator("cal-read").fit([0.0, 1.0], [0.3, 0.3])}
    router, _ = weather_router(calibrators=calibrators)
    d = router.decide(WEATHER_REQUEST)
    assert d.trace is not None and d.trace.composition is not None and d.trace.composition["calibrator"] == "cal-read"
    context = router.context_for(WEATHER_REQUEST)
    assert verify(d.trace, catalog=router.catalog, context=context, calibrators=calibrators).ok

    def uncalibrated(name: str | None) -> Any:
        def edit(doc: dict[str, Any]) -> None:
            comp = doc["composition"]
            composed = compose(doc["factors"], comp.get("J"))
            c = min(prior_of(composed, Policy().tier(Tier(comp["tier"])).composition), composed.W)
            comp["calibrator"], comp["C"] = name, c
            doc["policy_input"]["C"] = c
            result = evaluate(PolicyInput.model_validate(doc["policy_input"]), Policy())
            doc["outcome"] = {**doc["outcome"], "value": result.outcome.value, "rule": result.rule}
            if result.outcome is Outcome.EXECUTE:
                doc["idempotency_key"] = idempotency_key(doc["trace_id"], doc["call"]["name"],
                                                         doc["call"]["arguments"])  # fmt: skip

        return edit

    for name in (None, "another"):
        forged = _edited(d.trace, uncalibrated(name))
        if name is None:
            assert forged.outcome["value"] == "execute"
        for kw in ({}, {"context": context}):
            report = verify(forged, catalog=router.catalog, calibrators=calibrators, **kw)
            assert "composition" in {c.name for c in report.failures}, (name, kw, report.checks)


@pytest.mark.parametrize("read", [{"Confirm": 0.02, "OTHER": 0.95, "CANCEL": 0.03},
                                  {"Confirm": 0.45, "OTHER": 0.50, "CANCEL": 0.05}])  # fmt: skip
def test_a_reply_read_as_neither_ok_nor_cancel_leaves_one_live_card(read: dict[str, float]) -> None:
    """Fifth review: only a ``click_required`` card spent the answered one; a free-text reply read as neither ok nor
    cancel brought the same critical call back as a new card while the answered card stayed live, and a click on each
    ran the transfer under two idempotency keys. A card a reply brings back for the same call spends the answered
    one."""
    router, _, d = card(reading(read))
    back = router.resume(d.pending_id or "", reply="hmm, let me think about it")
    assert back.outcome is Outcome.CONFIRM and back.call is not None and back.call.arguments == ARGS
    assert back.pending_id != d.pending_id and list(router.pendings) == [back.pending_id]
    with pytest.raises(KeyError):
        router.resume(d.pending_id or "", selection="ok")
    assert len(_executed_keys(router, [d.pending, back.pending, d.pending_id, back.pending_id])) == 1


def test_a_reply_turn_sent_again_through_a_pending_store_executes_once() -> None:
    """Fifth review: the reply turn sent again after its card came back (``click_required``) found the answered card
    consumed and decided the whole conversation afresh, so a second card of the same call stayed live beside the one
    the reply brought back, and "yes" on each ran the transfer twice. Answering one card of a call spends every
    other live card of it, so the second "yes" is refused."""
    from jevtools.adapters.pending import InMemoryPendingStore, decide_turn

    router = demo_router(LiveLike(reading(READ_AS_OK), model=MODEL))
    store = InMemoryPendingStore()
    request: list[dict[str, Any]] = [{"role": "user", "content": scripts.R3_REQUEST}]
    context = ctx(router)
    d = decide_turn(router, request, context=context, store=store)
    assert d.prompt is not None
    shown = [*request, {"role": "assistant", "content": d.prompt.text}, {"role": "user", "content": "sure, go ahead"}]
    first = decide_turn(router, shown, context=context, store=store)
    again = decide_turn(router, shown, context=context, store=store)
    assert first.rule == "P9.critical.click_required" and first.prompt is not None and again.prompt is not None
    assert first.pending_id != again.pending_id
    executed: list[str] = []
    yes = {"role": "user", "content": "yes"}
    for card_ in (first, again):
        assert card_.prompt is not None
        try:
            done = decide_turn(router, [*shown, {"role": "assistant", "content": card_.prompt.text}, yes],
                               context=context, store=store)  # fmt: skip
        except KeyError:
            continue
        executed += [call.idempotency_key or "" for call in done.tool_calls]
    assert len(executed) == 1, executed


# --------------------------------------------------------------------------------------------------------------------
# a str id is checked before it is claimed (DECISIONS "§7.2.4 a str id is checked before it is claimed")
# --------------------------------------------------------------------------------------------------------------------


class _Adds(set[str]):
    """``Router._resuming`` that records every id a resume claimed."""

    def __init__(self) -> None:
        super().__init__()
        self.added: list[str] = []

    def add(self, item: str) -> None:
        self.added.append(item)
        super().add(item)


def test_a_str_id_the_router_never_held_claims_nothing_in_its_memory() -> None:
    """Without a pending store the claims are the router's memory. A worker resuming X's kept handle (it never held
    the card: a restart) claims d while the resume runs; Mallory's resume of d's str id was refused there as
    ``PendingClaimedError`` ("being resumed"), and, when it came first, claimed d itself until the unknown id was
    refused, so X's resume meanwhile was refused. Now an id the router never held is refused before any claim, as an
    id never issued is."""
    from jevtools.errors import UnknownPendingError

    started, release, armed = threading.Event(), threading.Event(), threading.Event()
    script = reading(READ_AS_OK)

    def hold(req: Any) -> Any:
        if armed.is_set():
            started.set()
            release.wait(timeout=5)
        return script(req)

    _, _, d = card(script)
    assert d.pending is not None and d.pending_id
    restarted = demo_router(LiveLike(hold, model=MODEL))  # the same requester's worker after a restart
    resuming = _Adds()
    restarted._resuming = resuming
    mallory = ctx(restarted).model_copy(update={"user": {"name": "Mallory", "home_city": "Bern"}})
    never = "pnd_" + "0" * (len(d.pending_id) - 4)

    def refusal(pending_id: str) -> tuple[type[BaseException], str, Any]:
        with pytest.raises(KeyError) as raised:
            restarted.resume(pending_id, selection="ok", context=mallory)
        return type(raised.value), str(raised.value), getattr(raised.value, "pending_id", None)

    assert refusal(d.pending_id) == refusal(never) and refusal(never)[0] is UnknownPendingError
    assert resuming.added == []
    armed.set()
    results: list[Any] = []
    first = threading.Thread(target=lambda: results.append(restarted.resume(d.pending, reply="sure, go ahead")))
    first.start()
    assert started.wait(timeout=5)
    try:
        assert refusal(d.pending_id) == refusal(never)  # not "being resumed"
    finally:
        release.set()
        first.join(timeout=5)
    assert len(results) == 1 and resuming.added == [d.pending_id]
