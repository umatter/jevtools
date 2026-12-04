"""``jt.verify`` (§3.9) on traces the router writes outside the plain decide path: a decision that failed closed on
the answer-shape guards, a click on a card's ``open`` option, a free-text reply read as a menu pick, a click whose
non-factor bindings carry the card's probabilities, and a decision whose 422 isolation dropped a bound slot. Every
honest trace verifies, and a tampered one fails. (The property tests in ``tests/property/test_bind.py`` found each
case; these are their minimal examples on the §13 demo world.)"""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

import pytest

from jevtools.backends.errors import BackendError, JevValidationError
from jevtools.backends.scripted import ScriptedBackend
from jevtools.canonical import sha256_of
from jevtools.context import Context
from jevtools.decision import Decision
from jevtools.demo.scenario import SCENARIO_MODEL, demo_router
from jevtools.policy import Outcome
from jevtools.router import Router
from jevtools.trace import Trace, VerifyReport, verify
from jevtools.wire import DecisionRequest, DecisionResponse
from tests.scenario import scripts
from tests.scenario.fixtures import scenario_messages
from tests.scenario.support import decide


class Faulty(ScriptedBackend):
    """A scripted backend whose ``fault(request, index)`` may raise a typed error or rewrite the response."""

    def __init__(self, script: Any, fault: Callable[[DecisionRequest, int, DecisionResponse | None], Any]) -> None:
        super().__init__(script, model=SCENARIO_MODEL)
        self.fault = fault
        self.calls = 0

    def decide(self, request: DecisionRequest) -> DecisionResponse:
        index, self.calls = self.calls, self.calls + 1
        error = self.fault(request, index, None)
        if isinstance(error, BackendError):
            self.requests.append(request)
            raise error
        response = super().decide(request)
        rewritten = self.fault(request, index, response)
        return rewritten if isinstance(rewritten, DecisionResponse) else response


def checks(report: VerifyReport) -> dict[str, bool | None]:
    return {c.name: c.ok for c in report.checks}


def forged(trace: Trace, edit: Callable[[dict[str, Any]], None]) -> Trace:
    """``trace`` with ``edit`` applied to a copy of its document."""
    doc = copy.deepcopy(trace.model_dump(mode="json"))
    edit(doc)
    return Trace.from_doc(doc)


def rehash(doc: dict[str, Any]) -> None:
    """Recompute every stored response hash (a forger who keeps the bodies consistent)."""
    for rnd in doc["rounds"]:
        for call in rnd["calls"]:
            if call.get("response") is not None:
                call["response_sha256"] = sha256_of(call["response"])


# -- a decision that failed closed on the answer-shape guards (P0) ---------------------------------------------------


def _without(qid: str) -> Callable[[DecisionRequest, int, DecisionResponse | None], Any]:
    def fault(request: DecisionRequest, index: int, response: DecisionResponse | None) -> Any:
        if response is None:
            return None
        return response.model_copy(update={"answers": {k: v for k, v in response.answers.items() if k != qid}})

    return fault


def p0_decision(qid: str = "send_email.authorized") -> tuple[Router, Decision]:
    router = demo_router(Faulty(scripts.R2, _without(qid)))
    return router, router.decide(scenario_messages(scripts.R2_REQUEST, history=True))


def test_a_fail_closed_trace_is_reported_on_and_verifies() -> None:
    """A response without an answer fails the round closed (P0, §8.2 guards, I5). verify re-runs the guards on the
    stored response: they fail again, which is what the trace claims (a failed policy input, nothing decoded), so the
    report says so and passes instead of raising."""
    router, d = p0_decision()
    assert (d.outcome, d.rule) == (Outcome.ABSTAIN, "P0.backend.fail_closed") and not d.tool_calls
    assert d.trace.tool is None and not d.trace.bindings
    ctx = router.context.with_messages(scenario_messages(scripts.R2_REQUEST, history=True))
    for report in (verify(d.trace, catalog=router.catalog, context=ctx), verify(d.trace, catalog=router.catalog)):
        assert report.ok, report.failures
        redecode = next(c for c in report.checks if c.name == "redecode")
        assert redecode.ok is True and "missing answer for send_email.authorized" in redecode.detail
        assert "failed closed" in redecode.detail
    assert checks(verify(d.trace, catalog=router.catalog, context=ctx))["ballot_rebuild"] is True


def test_a_fail_closed_trace_cannot_claim_a_decision() -> None:
    """The guards' failure is the trace's fact: a trace whose stored responses fail them cannot claim a policy input
    that did not fail, a decoded tool, or a later round."""
    router, d = p0_decision()

    def not_failed(doc: dict[str, Any]) -> None:
        doc["policy_input"]["failed"] = False

    def decoded(doc: dict[str, Any]) -> None:
        doc["tool"] = {"chosen": "send_email", "p": 0.96, "alternatives": {}, "call_map": "send_email"}

    def later(doc: dict[str, Any]) -> None:  # a same-state round after the failing one: the router stops there
        doc["rounds"].append({**copy.deepcopy(doc["rounds"][0]), "round": 2, "merged": True})

    for edit in (not_failed, decoded, later):
        report = verify(forged(d.trace, edit), catalog=router.catalog)
        assert "redecode" in {c.name for c in report.failures}, edit.__name__


# -- a click on a card's open option ("Change…") ----------------------------------------------------------------------


def r2_card() -> tuple[Router, Decision]:
    router, _, card = decide(scripts.R2, scripts.R2_REQUEST)
    assert card.outcome is Outcome.CONFIRM and card.pending is not None
    assert card.pending.options["change"].action == "open"
    return router, card


def test_a_change_click_trace_verifies_with_and_without_its_card() -> None:
    """``Router._open`` answers a click on ``change`` with an open clarify of the card's weakest slot (no Jev call,
    no policy decision). verify recognises that outcome; with the card it checks that the click kept the card's
    state and opened the slot the card offered, and without it says the click is unverifiable."""
    router, card = r2_card()
    d = router.resume(card.pending_id or "", selection="change")
    assert (d.outcome, d.rule, d.trace.outcome.get("reason")) == (Outcome.CLARIFY, "P7.slot.shape", "change")
    with_card = verify(d.trace, catalog=router.catalog, card=card.trace)
    assert with_card.ok, with_card.failures
    assert checks(with_card)["redecode"] is True and checks(with_card)["policy"] is True
    alone = verify(d.trace, catalog=router.catalog)
    assert alone.ok and checks(alone)["redecode"] is None


def test_a_change_click_trace_cannot_be_rewritten() -> None:
    router, card = r2_card()
    d = router.resume(card.pending_id or "", selection="change")

    def other_slot(doc: dict[str, Any]) -> None:
        doc["outcome"]["bottleneck"] = "subject"

    def other_p(doc: dict[str, Any]) -> None:
        doc["bindings"]["subject"]["p"] = 0.5

    def other_value(doc: dict[str, Any]) -> None:
        doc["bindings"]["to"]["value"] = "anna.rossi@gmail.com"

    def other_channel(doc: dict[str, Any]) -> None:
        doc["bindings"]["subject"]["channel"] = "user"

    def a_policy_rule(doc: dict[str, Any]) -> None:
        doc["outcome"]["reason"] = None

    for edit in (other_slot, other_p, other_value, other_channel, a_policy_rule):
        report = verify(forged(d.trace, edit), catalog=router.catalog, card=card.trace)
        assert not report.ok, edit.__name__
    other_card = decide(scripts.R2_NO_HISTORY, scripts.R2_REQUEST)[2]  # another card, whose pending id is not resumed
    assert not verify(d.trace, catalog=router.catalog, card=other_card.trace).ok


# -- a click: every binding the card decided keeps the card's p ------------------------------------------------------


def test_a_clicked_trace_keeps_the_cards_probabilities() -> None:
    """An ``ok`` click binds the card's values; a binding that is not a composition factor (``subject``: cosmetic,
    elected by accept Nouls) must still carry the card's ``p``, as re-decoding would require on a trace with rounds
    (DECISIONS §3.9: a tampered p fails)."""
    router, card = r2_card()
    d = router.resume(card.pending_id or "", selection="ok")
    assert d.outcome is Outcome.EXECUTE and not d.trace.rounds and "subject" not in d.trace.factors
    assert verify(d.trace, catalog=router.catalog, card=card.trace).ok

    def subject_p(doc: dict[str, Any]) -> None:
        doc["bindings"]["subject"]["p"] = 0.5

    def subject_channel(doc: dict[str, Any]) -> None:
        doc["bindings"]["subject"]["channel"] = "registry"

    for edit in (subject_p, subject_channel):
        report = verify(forged(d.trace, edit), catalog=router.catalog, card=card.trace)
        assert "redecode" in {c.name for c in report.failures}, edit.__name__


# -- a free-text reply read as a menu pick ----------------------------------------------------------------------------


def r2_reply() -> tuple[Router, Decision]:
    router, _, card = decide(scripts.R2_FREE_TEXT, scripts.R2_REQUEST)
    assert card.outcome is Outcome.CLARIFY and card.prompt is not None
    d = router.resume(card.pending_id or "", reply=scripts.R2_REPLY)
    return router, d


def test_a_reply_read_as_a_pick_verifies() -> None:
    """The resume round's ``reply`` Choice reads "the gmail one please" as ``pick:to:1`` at .9: ``Router._apply_reply``
    binds the option's value for ``to`` at that p (the user's, channel ``user``). verify replays the pick from the
    stored reply answer, as it replays a cancel."""
    router, d = r2_reply()
    to = d.trace.bindings["to"]
    assert (to["value"], to["p"], to["channel"], to["prov"]) == ("anna.rossi@gmail.com", 0.9, "user", {"user": True})
    report = verify(d.trace, catalog=router.catalog)
    assert report.ok, report.failures
    assert checks(report)["redecode"] is True


def test_a_reply_pick_cannot_be_rewritten() -> None:
    """The pick's p and channel, and whether the reply picked at all, come from the stored reply answer; its value
    is held to the stored option its label names (``values``). (Which value option ``pick:to:1`` carried is the
    card's: a reply answer rewritten to another pick of the same slot is not told apart, as for clicks.)"""
    router, d = r2_reply()

    def to_p(doc: dict[str, Any]) -> None:
        doc["bindings"]["to"]["p"] = 1.0

    def to_channel(doc: dict[str, Any]) -> None:
        doc["bindings"]["to"]["channel"] = "registry"
        doc["bindings"]["to"]["prov"] = {}

    def weaker_reply(doc: dict[str, Any]) -> None:  # the reply no longer picks (below 0.5): Keller is re-decoded
        answer = doc["rounds"][0]["calls"][0]["response"]["answers"]["reply"]
        answer["probabilities"] = {"option_2": 0.4, "OTHER": 0.35, "CANCEL": 0.25}
        rehash(doc)

    def something_else(doc: dict[str, Any]) -> None:  # the reply is none of the options: nothing was picked
        answer = doc["rounds"][0]["calls"][0]["response"]["answers"]["reply"]
        answer["probabilities"] = {"option_2": 0.05, "OTHER": 0.9, "CANCEL": 0.05}
        answer["choice"] = "OTHER"
        rehash(doc)

    def other_value(doc: dict[str, Any]) -> None:  # the picked value, with the call made consistent
        doc["bindings"]["to"]["value"] = "anna.keller@acme.com"
        doc["call"]["arguments"]["to"] = "anna.keller@acme.com"

    for edit in (to_p, to_channel, weaker_reply, something_else, other_value):
        report = verify(forged(d.trace, edit), catalog=router.catalog)
        assert not report.ok, edit.__name__


# -- 422 isolation dropped a bound slot's family ----------------------------------------------------------------------


def isolated(qid: str) -> tuple[Router, Decision]:
    """R2, with the first request rejected by a 422 whose ``loc`` names ``qid`` (isolation drops its family)."""

    def fault(request: DecisionRequest, index: int, response: DecisionResponse | None) -> Any:
        if response is None and index == 0 and qid in request.questions:
            loc = ["body", "questions", qid, "choice", "criteria"]
            return JevValidationError([{"loc": loc, "msg": "bad", "type": "value_error"}])
        return None

    router = demo_router(Faulty(scripts.R2, fault))
    return router, router.decide(scenario_messages(scripts.R2_REQUEST, history=True))


@pytest.mark.parametrize(("qid", "slot"), [("send_email.subject.accept.0", "subject"), ("send_email.to", "to")])
def test_an_isolated_slot_trace_verifies(qid: str, slot: str) -> None:
    """A 422 naming one of a slot's questions drops the slot's family (§5.6): the slot decodes as a failed answer
    (``⊥missing``, factor 0, flag ``invalid``) and the call clarifies. The stored round holds the trimmed Ballot, which
    no longer asks about the slot, so verify takes the drop from the binding that records it, for a family the round
    did not ask. (Unasked, ``subject`` would decode to its template at .93; ``to`` happens to decode to ⊥missing at 0
    either way.)"""
    router, d = isolated(qid)
    dropped = d.trace.bindings[slot]
    assert (dropped["bottom"], dropped["p"], dropped["flags"]) == ("⊥missing", 0.0, ["invalid"])
    assert d.outcome is Outcome.CLARIFY
    asked = [q["qid"] for q in (d.trace.rounds[0].ballot or {})["questions"]]
    assert not any(q.startswith(f"send_email.{slot}") for q in asked)
    report = verify(d.trace, catalog=router.catalog)
    assert report.ok, report.failures
    assert checks(report)["redecode"] is True


SHIP: dict[str, Any] = {"type": "function", "function": {
    "name": "ship_order", "description": "Ship an order.",
    "parameters": {"type": "object", "required": ["order_id"], "properties": {
        "order_id": {"type": "string"},
        "shipping": {"type": "object", "description": "The shipping address",
                     "properties": {"name": {"type": "string", "description": "Who receives it"},
                                    "city": {"type": "string", "description": "The city"}}}}}}}  # fmt: skip


def test_an_isolated_leaf_trace_verifies() -> None:
    """A 422 naming a record leaf (``shipping.city``) drops only the leaf's family, which the decoder's top-level drop
    does not match: the router decodes the record from its pool, regenerates the trimmed question and finds no answer
    (``no_answer``, p = 0, the binding's ``qid`` the dropped one). Without a context (no pools) verify cannot
    regenerate that question and leaves the failed answer uncompared, as it does late-bound values; with one it
    compares it (only the round-1 Ballot rebuild fails, as for every isolated trace)."""
    messages = [{"role": "user", "content": "Ship order ORD-1001 to Anna Keller in Zurich."}]

    def fault(request: DecisionRequest, index: int, response: DecisionResponse | None) -> Any:
        if response is None and index == 0 and "ship_order.shipping.city" in request.questions:
            loc = ["body", "questions", "ship_order.shipping.city", "choice"]
            return JevValidationError([{"loc": loc, "msg": "bad", "type": "value_error"}])
        return None

    router = Router([SHIP], backend=Faulty({"tool": {"ship_order": 0.97}, "*": 0.95}, fault))
    d = router.decide(messages)
    shipping = d.trace.bindings["shipping"]
    assert (shipping["qid"], shipping["p"], shipping["flags"]) == ("ship_order.shipping.city", 0.0, ["no_answer"])
    assert "ship_order.shipping.city" not in {q["qid"] for q in (d.trace.rounds[0].ballot or {})["questions"]}
    report = verify(d.trace, catalog=router.catalog)
    assert report.ok, report.failures
    ctx = Context(messages=messages)
    assert {c.name for c in verify(d.trace, catalog=router.catalog, context=ctx).failures} == {"ballot_rebuild"}

    def decided(doc: dict[str, Any]) -> None:  # a value claimed for the failed slot
        doc["bindings"]["shipping"].update({"value": {"city": "Zurich"}, "bottom": None})

    def passed(doc: dict[str, Any]) -> None:  # no longer a failed answer: compared, and the replay has no answer
        doc["bindings"]["shipping"]["p"] = doc["factors"]["shipping"] = 0.9

    for edit, context in ((decided, ctx), (passed, None)):
        report = verify(forged(d.trace, edit), catalog=router.catalog, context=context)
        assert "redecode" in {c.name for c in report.failures}, edit.__name__


def test_a_drop_cannot_be_claimed_for_an_asked_family() -> None:
    """Only a family the stored round did not ask can have been dropped: a decided slot rewritten into a drop (with
    the policy input and factors made consistent) fails re-decoding."""
    router, _, d = decide(scripts.R2, scripts.R2_REQUEST)

    def drop_to(doc: dict[str, Any]) -> None:
        doc["bindings"]["to"].update({"value": None, "bottom": "⊥missing", "p": 0.0, "flags": ["invalid"]})

    report = verify(forged(d.trace, drop_to), catalog=router.catalog)
    assert "redecode" in {c.name for c in report.failures}
