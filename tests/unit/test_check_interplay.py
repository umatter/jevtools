"""How ``Router.check`` cards interact with the rest of the router: a free-text reply to a check card, the
test-double cap on ``check(verify=False)``, ``jt.verify`` on a ``C3.check.unstated`` card, and unstated top-level
quantities (DECISIONS "Check cards and the rest of the router")."""

from __future__ import annotations

import json
from typing import Any

import pytest

import jevtools as jt
from jevtools.backends.scripted import ScriptedBackend
from jevtools.canonical import sha256_of
from jevtools.decision import idempotency_key
from jevtools.trace import Trace, verify
from jevtools.wire import DecisionRequest
from tests.unit.test_guard import BAGS, BOOK, SEARCH, USER_LOOKUP, _bags, _booking

CTX = jt.Context(trusted_tools=("get_user_details",))
SURE = {"*.verify.*": 0.99, "*.authorized": 0.99}
UNSAID = "I am mia_li_3668. Please add checked bags to 4WQ150."
"""The count is the proposer's own; ``4`` is only the first character of the code 4WQ150."""
SHOWN = {"reservation_id": "4WQ150", "total_baggages": 3}


class LiveLike(ScriptedBackend):
    """A scripted backend that does not declare itself a test double (stands in for a real Jev backend)."""

    test_double = False


def _picker(picks: dict[str, str], asked: dict[str, list[str]] | None = None, *, authorized: float = 0.99) -> Any:
    """A script that answers each Choice with the label ``picks`` names for its qid (``reply``: by label), the first
    present of several (``|``-separated), else ``NOT_STATED``/``OTHER``; every Noul ``0.99`` (``authorized``: its
    own answer)."""

    def script(request: DecisionRequest) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for qid, question in request.questions.items():
            if question.type != "choice":
                out[qid] = authorized if qid.endswith(".authorized") else 0.99
                continue
            labels = list(question.criteria)
            if asked is not None:
                asked[qid] = labels
            wanted = [w for w in picks.get(qid, "").split("|") if w in labels]
            fallback = next((s for s in ("NOT_STATED", "OTHER", "NO_TOOL") if s in labels), labels[-1])
            pick = wanted[0] if wanted else fallback
            rest = [label for label in labels if label != pick]
            out[qid] = {pick: 0.98, **{label: 0.02 / len(rest) for label in rest}}
        return out

    return script


def _card(backend: Any, **kw: Any) -> tuple[jt.Router, jt.Decision]:
    router = jt.Router([BOOK, BAGS, SEARCH, USER_LOOKUP], backend=backend, **kw)
    card = router.check(_booking(UNSAID), _bags(3), context=CTX, mode="loop")
    assert card.outcome is jt.Outcome.CONFIRM and card.rule == "C3.check.unstated" and card.pending is not None
    assert card.call is not None and card.call.arguments == SHOWN
    return router, card


# --------------------------------------------------------------------------------------------------------------------
# 1. a free-text reply to a check card
# --------------------------------------------------------------------------------------------------------------------

BAGS_PICKS = {"tool": "update_reservation_baggages", "update_reservation_baggages.reservation_id": "4WQ150",
              "update_reservation_baggages.total_baggages": "4.00"}  # fmt: skip
"""A model that, given the chance, re-elects the code and the misread ``4`` (the reviewer's repro)."""


def test_a_free_text_yes_on_a_c3_card_runs_exactly_the_shown_call() -> None:
    """The drafted count is ``generated`` and the identity allow-list drops it from the resume round, so a free-text
    ``yes`` could not re-elect it: the round elected the misread ``4`` of ``4WQ150`` and executed a number the card
    never showed. A reply read as the card's confirmation now binds the card's values, as the ``ok`` click does."""
    router, card = _card(LiveLike(_picker({**BAGS_PICKS, "reply": "Update"})))
    done = router.resume(card.pending, reply="Yes, please go ahead.", context=CTX)  # type: ignore[arg-type]
    assert done.outcome is jt.Outcome.EXECUTE and done.rule == "P9.write.confirmed"
    assert [c.arguments for c in done.tool_calls] == [SHOWN]
    assert done.slots["total_baggages"].channel == "user"  # the user's yes made the shown count theirs
    assert done.rounds == 1 and done.usage.jev_calls == 1  # the reply was read by Jev, and that is on the record
    clicked = _card(LiveLike(_picker(BAGS_PICKS)))
    assert clicked[0].resume(clicked[1].pending, selection="ok", context=CTX).tool_calls[0].arguments == SHOWN  # type: ignore[arg-type]


def test_a_free_text_yes_on_a_test_double_is_not_the_users_click() -> None:
    """Under the test-double cap a test double's reading of free text is not a confirmation (only a click is)."""
    router, card = _card(ScriptedBackend(_picker({**BAGS_PICKS, "reply": "Update"})), test_double_cap=True)
    held = router.resume(card.pending, reply="Yes, please go ahead.", context=CTX)  # type: ignore[arg-type]
    assert held.outcome is jt.Outcome.CONFIRM and held.rule == "P9.write.test_double" and not held.tool_calls
    assert held.call is not None and held.call.arguments == SHOWN


@pytest.mark.parametrize("picks", [
    BAGS_PICKS,                                                       # re-elects whatever is offered
    {**BAGS_PICKS, "update_reservation_baggages.total_baggages": "2.00|4.00"},  # the 2 of the reply
    {**BAGS_PICKS, "tool": "book_reservation"},                       # another tool altogether
])  # fmt: skip
def test_any_other_reply_on_a_check_card_runs_nothing_the_card_did_not_show(picks: dict[str, str]) -> None:
    asked: dict[str, list[str]] = {}
    router, card = _card(LiveLike(_picker(picks, asked)))
    after = router.resume(card.pending, reply="Yes but make it 2.", context=CTX)  # type: ignore[arg-type]
    assert "4.00" not in asked.get("update_reservation_baggages.total_baggages", [])  # the code's 4 is no number
    assert all(c.arguments == SHOWN and c.name == "update_reservation_baggages" for c in after.tool_calls)
    assert not after.tool_calls  # neither 2 (not on the card) nor anything else ran
    if after.outcome is jt.Outcome.CONFIRM and after.call is not None and after.call.name == BAGS["function"]["name"]:
        assert after.call.arguments.get("total_baggages") != 4
        assert after.pending is not None
        # the new card shows what would run; confirming it runs exactly that
        shown = after.call.arguments
        confirmed = router.resume(after.pending, selection="ok", context=CTX)
        assert all(c.arguments == shown for c in confirmed.tool_calls)


# --------------------------------------------------------------------------------------------------------------------
# 2. the test-double cap on check(verify=False)
# --------------------------------------------------------------------------------------------------------------------


def test_check_without_verify_is_not_capped_as_a_test_double_decision() -> None:
    """No Jev call is made with ``verify=False``, so the backend decided nothing: the outcome is the grounding's,
    whatever backend the router holds (the cap labelled every such call ``P9.external.test_double``, reads too)."""
    router = jt.Router([BOOK, BAGS, SEARCH, USER_LOOKUP], backend=ScriptedBackend({}), test_double_cap=True)
    read = router.check(_booking("Find flights to Denver, 5 results."), {"name": "search_flights", "arguments": {
        "destination": "Denver", "max_results": 5}}, context=CTX, mode="loop", verify=False)  # fmt: skip
    assert (read.outcome, read.rule) == (jt.Outcome.EXECUTE, "C2.check.grounded")
    said = _booking("I am mia_li_3668. Please make it 3 checked bags on 4WQ150.")
    write = router.check(said, _bags(3), context=CTX, mode="loop", verify=False)
    assert (write.outcome, write.rule) == (jt.Outcome.EXECUTE, "C2.check.grounded")
    held = router.check(_booking(UNSAID), _bags(3), context=CTX, mode="loop", verify=False)
    assert (held.outcome, held.rule) == (jt.Outcome.CONFIRM, "C3.check.unstated")
    sure = jt.Router([BOOK, BAGS, SEARCH, USER_LOOKUP], backend=ScriptedBackend(SURE), test_double_cap=True)
    verified = sure.check(said, _bags(3), context=CTX, mode="loop")  # Jev (a test double) decided: capped
    assert (verified.outcome, verified.rule) == (jt.Outcome.CONFIRM, "P9.write.test_double")


# --------------------------------------------------------------------------------------------------------------------
# 3. jt.verify on a C3 card
# --------------------------------------------------------------------------------------------------------------------


def test_a_genuine_c3_card_verifies_and_a_tampered_one_does_not() -> None:
    router, card = _card(ScriptedBackend(SURE))
    trace = card.trace
    assert trace is not None and trace.outcome.get("unstated") == ["total_baggages"]
    report = verify(trace, catalog=router.catalog)
    assert report.ok, report.failures
    assert verify(trace).ok  # hashes, composition and policy alone
    said = router.check(_booking("I am mia_li_3668. Please make it 3 checked bags on 4WQ150."), _bags(3),
                        context=CTX, mode="loop")  # fmt: skip
    assert said.trace is not None and verify(said.trace, catalog=router.catalog).ok  # a verified check replays

    def forged(**changes: Any) -> Trace:
        doc = json.loads(trace.to_json())
        for path, value in changes.items():
            target = doc
            *head, last = path.split(".")
            for key in head:
                target = target[int(key)] if isinstance(target, list) else target[key]
            target[last] = value
        return Trace.from_doc(doc)

    def failed(t: Trace) -> set[str]:
        return {c.name for c in verify(t, catalog=router.catalog).failures}

    assert "policy" in failed(forged(**{"outcome.unstated": []}))  # no hold recorded: P3's refusal stands
    assert failed(forged(**{"outcome.unstated": ["reservation_id"]})) & {"policy", "channels"}
    assert "policy" in failed(forged(**{"policy_input.authorized": 0.1}))  # the policy's doubt is not overridden
    assert "channels" in failed(forged(**{"bindings.reservation_id.channel": "generated"}))
    assert "redecode" in failed(forged(**{"bindings.total_baggages.value": 30}))
    assert "redecode" in failed(forged(**{"bindings.reservation_id.p": 0.5}))
    assert "policy" in failed(forged(**{"outcome.value": "execute"}))


SAID = "I am mia_li_3668. Please make it 3 checked bags on 4WQ150."
"""Every argument stated by the user: with an ``authorized`` doubt the check card is a plain ``C2`` confirm."""


def _reply_confirmed(kind: str) -> tuple[jt.Router, jt.Decision]:
    """A check card of ``kind`` (``c2``: a confirm band, ``c3``: an unstated count, ``td``: a test double's,
    ``unverified``: ``check(verify=False)``) answered with a free-text yes that the backend reads as ``ok``."""
    picks = {**BAGS_PICKS, "reply": "Update"}
    if kind == "c2":
        router = jt.Router([BOOK, BAGS, SEARCH, USER_LOOKUP], backend=LiveLike(_picker(picks, authorized=0.6)))
        card = router.check(_booking(SAID), _bags(3), context=CTX, mode="loop")
        assert (card.outcome, card.rule) == (jt.Outcome.CONFIRM, "P9.write.confirm_band")
    elif kind == "unverified":
        router = jt.Router([BOOK, BAGS, SEARCH, USER_LOOKUP], backend=LiveLike(_picker(picks)))
        card = router.check(_booking(UNSAID), _bags(3), context=CTX, mode="loop", verify=False)
        assert (card.outcome, card.rule) == (jt.Outcome.CONFIRM, "C3.check.unstated")
    elif kind == "td":
        router, card = _card(ScriptedBackend(_picker(picks)), test_double_cap=True)
    else:
        router, card = _card(LiveLike(_picker(picks)))
    assert card.pending is not None
    done = router.resume(card.pending, reply="Yes, please go ahead.", context=CTX)
    assert done.call is not None and done.call.arguments == SHOWN
    want = {"td": (jt.Outcome.CONFIRM, "P9.write.test_double"),
            # nothing asked ``authorized``: the yes fails closed, as the ok click does
            "unverified": (jt.Outcome.ABSTAIN, "P4.safety.not_authorized")}.get(
        kind, (jt.Outcome.EXECUTE, "P9.write.confirmed"))  # fmt: skip
    assert (done.outcome, done.rule) == want
    return router, done


@pytest.mark.parametrize("kind", ["c2", "c3", "td", "unverified"])
def test_a_free_text_yes_on_a_check_card_leaves_a_trace_that_verifies(kind: str) -> None:
    """The reply round read the yes, but the bindings are the card's: the trace records the card's rounds before the
    reply's (``outcome.card_rounds``), and verify re-decodes the bindings from the card's rounds and checks that the
    reply read as ``ok`` (the bindings were re-decoded from the reply round, which never decided them)."""
    router, done = _reply_confirmed(kind)
    assert done.trace is not None
    report = verify(done.trace, catalog=router.catalog)
    assert report.ok, report.failures
    assert done.trace.outcome.get("card_rounds") == (0 if kind == "unverified" else 1)
    assert done.rounds == 1  # this decision asked one round: the card's is on the record, not counted again
    # a card that asked nothing bound the proposed arguments alone (p = 1): that is what is re-checked
    assert next(c for c in report.checks if c.name == "redecode").ok is True


def test_a_reply_confirmation_cannot_be_forged() -> None:
    router, done = _reply_confirmed("c3")
    assert done.trace is not None
    doc = json.loads(done.trace.to_json())

    def failed(d: dict[str, Any]) -> set[str]:
        return {c.name for c in verify(Trace.from_doc(d), catalog=router.catalog).failures}

    def reread(d: dict[str, Any], ok_p: float) -> dict[str, Any]:
        """The reply round's answer rewritten (``ok`` at ``ok_p``, the rest on ``OTHER``), its hash recomputed."""
        d = json.loads(json.dumps(d))
        rnd = d["rounds"][-1]
        question = next(q for q in rnd["ballot"]["questions"] if q["qid"] == "reply")
        ok = next(o["label"] for o in question["options"] if o["value"] == "ok")
        for call in rnd["calls"]:
            answer = call["response"]["answers"].get("reply")
            if answer is not None:
                labels = list(answer["probabilities"])
                answer["probabilities"] = {label: 0.0 for label in labels} | {ok: ok_p, "OTHER": 1 - ok_p}
                answer["choice"] = ok if ok_p >= 0.5 else "OTHER"
                call["response_sha256"] = sha256_of(call["response"])
        return d

    assert not failed(reread(doc, 0.9))  # the rewrite itself keeps a genuine reading valid
    assert "redecode" in failed(reread(doc, 0.4))  # the reply did not confirm the card
    for path, value in [("total_baggages", 30), ("reservation_id", "4WQ151")]:
        forged = json.loads(json.dumps(doc))
        forged["bindings"][path]["value"] = value
        assert "redecode" in failed(forged), path
    forged = json.loads(json.dumps(doc))
    forged["bindings"]["total_baggages"]["p"] = 0.5
    assert "redecode" in failed(forged)
    unmarked = json.loads(json.dumps(doc))
    del unmarked["outcome"]["card_rounds"]
    assert "redecode" in failed(unmarked)  # the reply round alone did not decide these bindings
    # a free-text yes on a decide card is re-decoded from its reply round; claiming a card round fails
    decider = jt.Router([BOOK, BAGS, SEARCH, USER_LOOKUP], backend=LiveLike(_picker({**BAGS_PICKS, "reply": "Update",
                        "update_reservation_baggages.total_baggages": "3.00"}, authorized=0.6)))  # fmt: skip
    card = decider.decide(_booking(SAID), context=CTX, mode="loop")
    assert card.outcome is jt.Outcome.CONFIRM and card.pending is not None
    yes = decider.resume(card.pending, reply="Yes, please go ahead.", context=CTX)
    assert yes.outcome is jt.Outcome.EXECUTE and yes.trace is not None and "card_rounds" not in yes.trace.outcome
    assert verify(yes.trace, catalog=decider.catalog).ok
    claimed = json.loads(yes.trace.to_json())
    claimed["outcome"]["card_rounds"] = 0
    assert "redecode" in failed(claimed)  # no card asked nothing here: these bindings were decoded, not proposed
    claimed["rounds"] = [doc["rounds"][0], *claimed["rounds"]]
    claimed["outcome"]["card_rounds"] = 1
    assert failed(claimed)  # another card's round does not decide this decision's bindings


# --------------------------------------------------------------------------------------------------------------------
# 4. an unstated top-level quantity of any size is held, like a nested one
# --------------------------------------------------------------------------------------------------------------------


def _order_tool(props: dict[str, Any]) -> dict[str, Any]:
    return {"type": "function", "function": {"name": "update_order", "description": "Update an order.",
            "parameters": {"type": "object", "properties": props, "required": list(props)}}}  # fmt: skip


ORDER_ID = {"order_id": {"type": "string"}}


@pytest.mark.parametrize(("field", "value"), [
    ("amount", 2033.5), ("amount", 250000), ("total", 1250), ("quantity", 2500), ("amount", 950),
])  # fmt: skip
def test_an_unstated_top_level_quantity_is_held_whatever_its_size(field: str, value: Any) -> None:
    """A top-level quantity was grounded by its leaf key (``""``), so from 1000 up it was an id nobody stated
    (``C1``, blocked) while the same number nested in ``payment.amount`` was held (``C3``)."""
    guard = jt.Guard([_order_tool({**ORDER_ID, field: {"type": "number"}})])
    verdict = guard.check([{"role": "user", "content": "Please update order W123"}],
                          {"name": "update_order", "arguments": {"order_id": "W123", field: value}})  # fmt: skip
    assert verdict.decision is not None and verdict.decision.rule == "C3.check.unstated"
    assert verdict.needs_confirmation and not verdict.allowed
    assert verdict.decision.slots[field].channel == "generated"
    nested = jt.Guard([_order_tool({**ORDER_ID, "payment": {"type": "object", "properties": {
        field: {"type": "number"}}}})])  # fmt: skip
    same = nested.check(
        [{"role": "user", "content": "Please update order W123"}],
        {"name": "update_order", "arguments": {"order_id": "W123", "payment": {field: value}}},
    )
    assert same.decision is not None and same.decision.rule == "C3.check.unstated"


@pytest.mark.parametrize(("field", "value"), [("ticket_number", 48213), ("account_number", 99812345), ("ref", 4821)])
def test_an_unstated_long_number_outside_a_quantity_slot_is_still_ungrounded(field: str, value: int) -> None:
    guard = jt.Guard([_order_tool({**ORDER_ID, field: {"type": "integer"}})])
    verdict = guard.check([{"role": "user", "content": "Please update order W123"}],
                          {"name": "update_order", "arguments": {"order_id": "W123", field: value}})  # fmt: skip
    assert verdict.decision is not None and verdict.decision.rule == "C1.check.ungrounded"
    assert not verdict.allowed and not verdict.needs_confirmation


# --------------------------------------------------------------------------------------------------------------------
# 5. a cancelled card leaves a trace that verifies
# --------------------------------------------------------------------------------------------------------------------

CANCEL_PICKS = {**BAGS_PICKS, "reply": "CANCEL", "update_reservation_baggages.total_baggages": "3.00"}


def _answered(card_kind: str, how: str, *, confirm: bool) -> tuple[jt.Router, jt.Decision, jt.Decision]:
    """A card of ``card_kind`` (``decide``: a decide card's confirm band, ``check``: a check card's, ``c3``: a check
    card holding an unstated count) answered by a ``click`` or a free-text ``reply`` the backend reads as ``CANCEL``
    (with ``confirm``: as the card's confirmation): the router, the card and the answer."""
    picks = {**CANCEL_PICKS, "reply": "Update"} if confirm else CANCEL_PICKS
    if card_kind == "c3":
        router, card = _card(LiveLike(_picker(picks)))
    else:
        router = jt.Router([BOOK, BAGS, SEARCH, USER_LOOKUP], backend=LiveLike(_picker(picks, authorized=0.6)))
        card = (router.decide(_booking(SAID), context=CTX, mode="loop") if card_kind == "decide"
                else router.check(_booking(SAID), _bags(3), context=CTX, mode="loop"))  # fmt: skip
        assert (card.outcome, card.rule) == (jt.Outcome.CONFIRM, "P9.write.confirm_band")
    assert card.pending is not None
    if how == "click":
        done = router.resume(card.pending, selection="ok" if confirm else "cancel", context=CTX)
    else:
        text = "Yes, please go ahead." if confirm else "No, stop. Don't change anything."
        done = router.resume(card.pending, reply=text, context=CTX)
    return router, card, done


def _cancelled(card_kind: str, how: str) -> tuple[jt.Router, jt.Decision]:
    """A card of ``card_kind`` cancelled by a ``click`` or a free-text ``reply`` (:func:`_answered`)."""
    router, _, done = _answered(card_kind, how, confirm=False)
    assert (done.outcome, done.rule) == (jt.Outcome.ABSTAIN, "P1.tool.no_tool") and not done.tool_calls
    assert done.trace is not None and done.trace.tool is not None and done.trace.tool["chosen"] == "NO_TOOL"
    return router, done


@pytest.mark.parametrize("how", ["click", "reply"])
@pytest.mark.parametrize("card_kind", ["decide", "check", "c3"])
def test_a_cancelled_card_leaves_a_trace_that_verifies(card_kind: str, how: str) -> None:
    """A reply read as ``CANCEL`` picks ``NO_TOOL`` (``Router._apply_reply``); verify re-decoded the reply round
    without that pick and failed every genuine cancel (``tool: <name> != NO_TOOL``). A cancel click recorded neither
    the pick nor a policy input, so nothing in its trace could be checked."""
    router, done = _cancelled(card_kind, how)
    assert done.trace is not None
    report = verify(done.trace, catalog=router.catalog)
    assert report.ok, report.failures
    checks = {c.name: c.ok for c in report.checks}
    assert checks["policy"] is True  # P1 replays on the recorded input
    if how == "reply":
        assert checks["redecode"] is True  # the reply round, read as CANCEL, decodes to NO_TOOL


@pytest.mark.parametrize("how", ["click", "reply"])
@pytest.mark.parametrize("card_kind", ["decide", "check", "c3"])
def test_a_cancel_trace_cannot_be_turned_into_another_decision(card_kind: str, how: str) -> None:
    router, done = _cancelled(card_kind, how)
    assert done.trace is not None
    doc = json.loads(done.trace.to_json())

    def failed(d: dict[str, Any]) -> set[str]:
        return {c.name for c in verify(Trace.from_doc(d), catalog=router.catalog).failures}

    def edited(path: str, value: Any) -> dict[str, Any]:
        d = json.loads(json.dumps(doc))
        target = d
        *head, last = path.split(".")
        for key in head:
            target = target[key]
        target[last] = value
        return d

    assert "policy" in failed(edited("outcome.value", "execute"))
    assert "policy" in failed(edited("policy_input.chosen", "update_reservation_baggages"))
    if how == "click":
        return
    assert "redecode" in failed(edited("tool.chosen", "update_reservation_baggages"))

    def reread(cancel_p: float) -> dict[str, Any]:
        """The reply round's answer rewritten (``CANCEL`` at ``cancel_p``, the rest on ``OTHER``), its hash
        recomputed."""
        d = json.loads(json.dumps(doc))
        for call in d["rounds"][-1]["calls"]:
            answer = call["response"]["answers"].get("reply")
            if answer is not None:
                labels = list(answer["probabilities"])
                answer["probabilities"] = {label: 0.0 for label in labels} | {"CANCEL": cancel_p, "OTHER": 1 - cancel_p}
                answer["choice"] = "CANCEL" if cancel_p >= 0.5 else "OTHER"
                call["response_sha256"] = sha256_of(call["response"])
        return d

    assert not failed(reread(0.98))  # the rewrite itself keeps a genuine reading valid
    assert "redecode" in failed(reread(0.9))  # P(NO_TOOL) is the reply's P(CANCEL): 0.9 is not the recorded 0.98
    assert "redecode" in failed(reread(0.4))  # the reply did not cancel: the tool it re-decodes is not NO_TOOL


EXECUTED = ("outcome", "policy_input", "call", "idempotency_key")
"""What an executed decision says it did."""
DECIDED = (*EXECUTED, "tool", "bindings", "composition", "gates", "factors")
"""All of a decision's own claims (the rounds and the ids stay the cancel's)."""


@pytest.mark.parametrize("how", ["click", "reply"])
@pytest.mark.parametrize("card_kind", ["decide", "check", "c3"])
def test_a_cancel_trace_cannot_take_over_an_executed_decision(card_kind: str, how: str) -> None:
    """verify bound none of a trace's claims to each other: a cancel trace given an executed decision's outcome,
    policy input, call and key (for a click: its tool, bindings and composition too) still verified, so a trace
    whose reply round decodes to ``CANCEL`` said "execute update_reservation_baggages". Edited together, even with
    the idempotency key recomputed for the cancel's trace id, they no longer verify; a rounds-less click that takes
    over all of them is reported as unverifiable without its card, never as re-decoded."""
    router, cancel = _cancelled(card_kind, how)
    _, _, ran = _answered(card_kind, how, confirm=True)
    assert ran.outcome is jt.Outcome.EXECUTE and ran.tool_calls and ran.trace is not None
    assert verify(ran.trace, catalog=router.catalog).ok
    assert cancel.trace is not None
    doc, executed = json.loads(cancel.trace.to_json()), json.loads(ran.trace.to_json())
    for fields in (EXECUTED, DECIDED):
        for rekey in (False, True):
            forged = json.loads(json.dumps(doc)) | {k: executed[k] for k in fields}
            if rekey:
                forged["idempotency_key"] = idempotency_key(forged["trace_id"], forged["call"]["name"],
                                                            forged["call"]["arguments"])  # fmt: skip
            report = verify(Trace.from_doc(forged), catalog=router.catalog)
            if how == "click" and fields == DECIDED and rekey:
                # nothing on a click's trace records which option was clicked: only its card can tell
                redecode = next(c for c in report.checks if c.name == "redecode")
                assert redecode.ok is None and "card" in redecode.detail
                continue
            assert not report.ok, (fields, rekey)


def test_a_rounds_less_execute_is_tied_to_its_card_or_reported_unverifiable() -> None:
    """A click's trace has no rounds to re-decode: verify says so (never re-decoded), ties it to the card's trace
    when given one (``card=``), and fails an execute with no rounds that is no click at all."""
    router, card, ran = _answered("decide", "click", confirm=True)
    assert ran.outcome is jt.Outcome.EXECUTE and ran.trace is not None and card.trace is not None
    assert card.pending_id is not None
    alone = {c.name: c for c in verify(ran.trace, catalog=router.catalog).checks}
    assert alone["redecode"].ok is None and card.pending_id in alone["redecode"].detail
    tied = verify(ran.trace, catalog=router.catalog, card=card.trace)
    assert tied.ok and {c.name: c.ok for c in tied.checks}["redecode"] is True
    _, other, _ = _answered("check", "click", confirm=True)
    assert other.trace is not None
    assert "redecode" in {c.name for c in verify(ran.trace, catalog=router.catalog, card=other.trace).failures}
    shown = json.loads(card.trace.to_json())
    shown["bindings"]["total_baggages"] = {**shown["bindings"]["total_baggages"], "value": 4}
    report = verify(ran.trace, catalog=router.catalog, card=Trace.from_doc(shown))
    assert "redecode" in {c.name for c in report.failures}  # the click bound a count the card did not show
    doc = json.loads(ran.trace.to_json())
    doc["resumed_from"] = None  # an execute with no rounds that is no click
    assert "redecode" in {c.name for c in verify(Trace.from_doc(doc), catalog=router.catalog).failures}


def _outvoting(cancel_p: float) -> Any:
    """The reply round reads the reply as ``CANCEL`` at ``cancel_p`` (the rest spread over the other labels) and
    also re-elects the write at 0.98 with ``authorized`` at 0.99: an upstream that contradicts itself."""
    base = _picker(CANCEL_PICKS, authorized=0.6)

    def script(request: DecisionRequest) -> dict[str, Any]:
        out = base(request)
        if "reply" not in request.questions:
            return out
        labels = list(out["reply"])
        out["reply"] = {label: cancel_p if label == "CANCEL" else (1 - cancel_p) / (len(labels) - 1)
                        for label in labels}  # fmt: skip
        return {qid: 0.99 if qid.endswith(".authorized") else answer for qid, answer in out.items()}

    return script


@pytest.mark.parametrize("cancel_p", [0.5, 0.6, 0.7, 0.8, 0.95])
@pytest.mark.parametrize("card_kind", ["decide", "check"])
def test_a_reply_read_as_cancel_ends_the_card_whatever_the_round_elects(card_kind: str, cancel_p: float) -> None:
    """A reply read as ``CANCEL`` was a soft pick of ``NO_TOOL`` at ``max(p, P(NO_TOOL))`` that the round's own
    ``tool`` answer could outvote: with the write re-elected at 0.98, a decide card executed it after the user said
    cancel (``CANCEL`` 0.5-0.7) or asked which tool (0.8+), and verify passed that trace. It now ends the card as
    the ``cancel`` click does, and the trace records ``NO_TOOL`` at the reply's reading."""
    router = jt.Router([BOOK, BAGS, SEARCH, USER_LOOKUP], backend=LiveLike(_outvoting(cancel_p)))
    card = (router.decide(_booking(SAID), context=CTX, mode="loop") if card_kind == "decide"
            else router.check(_booking(SAID), _bags(3), context=CTX, mode="loop"))  # fmt: skip
    assert (card.outcome, card.rule) == (jt.Outcome.CONFIRM, "P9.write.confirm_band") and card.pending is not None
    done = router.resume(card.pending, reply="No, cancel. Don't change anything.", context=CTX)
    assert (done.outcome, done.rule) == (jt.Outcome.ABSTAIN, "P1.tool.no_tool") and not done.tool_calls
    assert done.trace is not None and done.trace.tool is not None
    assert done.trace.tool["chosen"] == "NO_TOOL" and done.trace.tool["p"] == pytest.approx(cancel_p, abs=1e-4)
    assert done.trace.outcome.get("reason") == "cancelled"
    report = verify(done.trace, catalog=router.catalog)
    assert report.ok, report.failures
    # the trace the old router wrote (the write elected at 0.98 and executed) no longer verifies
    doc = json.loads(done.trace.to_json())
    doc["tool"] = {**doc["tool"], "chosen": "update_reservation_baggages", "p": 0.98}
    failures = {c.name: c.detail for c in verify(Trace.from_doc(doc), catalog=router.catalog).failures}
    assert "tool: NO_TOOL != update_reservation_baggages" in failures.get("redecode", "")
