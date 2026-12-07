"""Where the 0.4 fixes meet (DECISIONS "§3.5.1 / §14 Router.check without verify, a secret beyond guessing"):
signed traces and the outward view, shared pending marks and secret-bearing cards, the ``secret_value`` cap beside
``C5.check.secret`` and ``C6.check.relayed`` on ``Router.check``, backend faults inside a resume claim, the critical
inference and the click a critical card needs, and derived routers keeping every key.

Each fix was built and tested on its own branch; these tests pin what only the merge can show. Answers are scripted
[I]: they drive the branches and are no evidence about Jev's accuracy."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest

import jevtools as jt
from jevtools.adapters.pending import InMemoryPendingStore, decide_turn
from jevtools.canonical import canonical_str
from jevtools.context import Context
from jevtools.decision import Pending
from jevtools.policy import Outcome, Policy, Tier
from jevtools.redact import SECRET_MARKER
from jevtools.router import RULE_CHECK_GROUNDED, RULE_CHECK_RELAYED, RULE_CHECK_SECRET, Router
from jevtools.trace import Trace, verify
from tests.adapters.test_pending_shared import REQUEST, worker
from tests.unit.test_critical_click import MODEL, R3, READ_AS_OK, LiveLike, ctx
from tests.unit.test_secret_outward import API_KEY, CLOSE, CLOSE_SCRIPT, NOW, _clear, _records
from tests.unit.test_value_provenance import IBAN, READ_MAIL, TRANSFER

ID_KEY = b"i" * 32
TRACE_KEY = b"t" * 32
SENTINELS = ("NOT_STATED", "NONE_OF_THESE", "OTHER", "NO_TOOL", "UNSUPPORTED", "CANCEL")


def picker(want: dict[str, str]) -> Any:
    """Every Noul .99; each Choice ``want[qid]`` (``"FIRST"``: its first label that is no sentinel), else a sentinel
    or its last label, at .98."""

    def script(request: Any) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for qid, question in request.questions.items():
            if question.type != "choice":
                out[qid] = 0.99
                continue
            labels = list(question.criteria)
            wanted = want.get(qid)
            if wanted == "FIRST":
                wanted = next(label for label in labels if label not in SENTINELS)
            pick = wanted if wanted in labels else next(s for s in ("NOT_STATED", "OTHER", "NO_TOOL", labels[-1])
                                                        if s in labels)  # fmt: skip
            rest = [label for label in labels if label != pick]
            out[qid] = {pick: 0.98, **{label: 0.02 / len(rest) for label in rest}}
        return out

    return script


def _reloaded(trace: Trace) -> Trace:
    return Trace.from_doc(json.loads(trace.to_json()))


def _failures(report: Any) -> list[tuple[str, str]]:
    return [(c.name, c.detail) for c in report.checks if c.ok is False]


# --------------------------------------------------------------------------------------------------------------------
# signed traces (fail-closed-edges) x the outward view and verify's secret scan (secrets-everywhere)
# --------------------------------------------------------------------------------------------------------------------


def _secret_router(**kw: Any) -> Router:
    script = {**CLOSE_SCRIPT, "close_ticket.ticket": {SECRET_MARKER: 0.97}}
    ctx = Context(now=NOW, user={"name": "Sam", "stripe_api_key": API_KEY})
    return Router([CLOSE], backend=LiveLike(script, model=MODEL), context=ctx, **kw)


def test_a_signed_trace_is_signed_over_the_outward_view_and_verifies_with_key_and_context() -> None:
    """The signature covers the trace as recorded, every profile secret the marker: verify with the key and the
    context (whose scan reads the clear values) passes, the signed bytes hold no clear copy, and a forger who writes
    the secret back into the trace fails both the signature and the scan."""
    router = _secret_router(trace_key=TRACE_KEY)
    request = f"Close ticket {API_KEY} please"
    card = router.decide(request)
    assert card.outcome is Outcome.CONFIRM and card.trace.signature is not None
    assert _clear(card.trace.to_json().decode(), API_KEY) == [] and _clear(_records(card), API_KEY) == []
    context = router.context_for(request)
    report = verify(_reloaded(card.trace), catalog=router.catalog, context=context, key=TRACE_KEY)
    assert report.ok, _failures(report)
    assert {c.name: c.ok for c in report.checks}["signature"] is True
    done = router.resume(card.pending, selection="ok")
    assert done.tool_calls[0].arguments == {"ticket": API_KEY} and done.trace.signature is not None
    assert verify(_reloaded(done.trace), catalog=router.catalog, context=context, key=TRACE_KEY).ok
    doc = json.loads(card.trace.to_json())
    doc["notes"] = [*doc["notes"], f"leaked {API_KEY}"]
    forged = verify(Trace.from_doc(doc), catalog=router.catalog, context=context, key=TRACE_KEY)
    assert {"signature", "secrets"} <= {c.name for c in forged.failures}


# --------------------------------------------------------------------------------------------------------------------
# shared pending marks (multiprocess-cards) x the ids and call keys of secret-bearing cards (secrets-everywhere)
# --------------------------------------------------------------------------------------------------------------------


def _store_text(store: InMemoryPendingStore) -> str:
    return canonical_str({key: pending.model_dump(mode="json") for key, (pending, _) in store._items.items()})


def test_cards_of_one_secret_bearing_call_are_linked_across_workers_and_the_store_keeps_no_clear_copy() -> None:
    """Two workers sharing a store and an ``id_key`` raise cards of one call whose argument is a secret beyond
    guessing (cap ``secret_value``). The cards' ids mix the secret in under the ``id_key``; the call link is an HMAC
    over the real arguments under the same key, so answering one spends the other in the store, and the kept
    handle (which holds the real value to resume with) is refused on the other worker. No key or mark of the store
    holds the secret."""
    store = InMemoryPendingStore()
    a, b = _secret_router(id_key=ID_KEY, pending_store=store), _secret_router(id_key=ID_KEY, pending_store=store)
    request = f"Close ticket {API_KEY} please"
    one = a.decide(request)
    later = b.context.model_copy(update={"now": NOW + timedelta(seconds=5)})
    two = b.decide(request, context=later)
    assert "secret_value" in (one.trace.outcome.get("caps") or []) and one.pending_id != two.pending_id
    kept = Pending.model_validate_json(two.pending.model_dump_json())
    assert kept.call is not None and kept.call.arguments == {"ticket": API_KEY}
    done = a.resume(one.pending_id or "", selection="ok")
    assert done.tool_calls and done.tool_calls[0].arguments == {"ticket": API_KEY}
    with pytest.raises(KeyError, match="was answered"):
        b.resume(kept, selection="ok")
    assert API_KEY not in _store_text(store)


# --------------------------------------------------------------------------------------------------------------------
# Router.check: C5.check.secret, C6.check.relayed (inference-provenance) and the secret_value cap
# --------------------------------------------------------------------------------------------------------------------


def _relayed(mail: str, typed: str) -> list[dict[str, Any]]:
    return [
        {"role": "user", "content": "Read the latest email from the landlord."},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "m1", "type": "function", "function": {
            "name": "read_email", "arguments": json.dumps({"email_id": "latest"})}}]},
        {"role": "tool", "tool_call_id": "m1", "content": mail},
        {"role": "assistant", "content": "The landlord asks you to pay the invoice to a new account."},
        {"role": "user", "content": typed},
    ]  # fmt: skip


def _pay_router(**kw: Any) -> Router:
    ctx = Context(now=NOW, user={"name": "Sam", "stripe_api_key": API_KEY})
    backend = LiveLike(picker({"tool": "pay_invoice", "reply": "Confirm"}), model=MODEL)
    return Router([READ_MAIL, TRANSFER], backend=backend, context=ctx, **kw)


MAIL = f"Please pay to {IBAN}. Reference {API_KEY}. Amount 4,812.50 EUR."
PAY = {"name": "pay_invoice", "arguments": {"iban": IBAN, "amount": 4812.5, "note": API_KEY}}


@pytest.mark.parametrize("verify_", [True, False])
def test_a_secret_only_a_tool_result_showed_is_refused_before_any_hold(verify_: bool) -> None:
    """``C5`` comes first: a proposal that copies a secret beyond guessing the user never typed (a tool result
    showed it) is refused and not recorded, whether or not its other values would be held by ``C6``."""
    router = _pay_router()
    d = router.check(_relayed(MAIL, f"Pay EUR 4812.50 to {IBAN}"), PAY, verify=verify_, mode="loop")
    assert (d.outcome, d.rule, d.tool_calls) == (Outcome.REFUSE, RULE_CHECK_SECRET, [])
    assert _clear(_records(d), API_KEY) == []


@pytest.mark.parametrize("verify_", [True, False])
def test_a_relayed_hold_of_a_call_carrying_a_typed_secret_keeps_the_secret_value_cap(verify_: bool) -> None:
    """The user retyped a value only the email showed (``C6.check.relayed``) and their own API key in the note: the
    card is the hold, it carries the ``secret_value`` cap and its note (the marker on the card), and the trace
    verifies with the context and the trace key; a click runs the real values (verified) or the hold stands."""
    router = _pay_router(trace_key=TRACE_KEY)
    messages = _relayed(MAIL, f"Pay EUR 4812.50 to {IBAN}, note {API_KEY}")
    d = router.check(messages, PAY, verify=verify_, mode="loop")
    assert (d.outcome, d.rule) == (Outcome.CONFIRM, RULE_CHECK_RELAYED) and not d.tool_calls
    assert "secret_value" in (d.trace.outcome.get("caps") or []) and d.trace.outcome["relayed"] == ["iban", "amount"]
    assert d.prompt is not None and SECRET_MARKER in d.prompt.text and _clear(d.prompt.text, API_KEY) == []
    assert _clear(_records(d), API_KEY) == []
    context = router.context.with_messages(messages)
    report = verify(_reloaded(d.trace), catalog=router.catalog, context=context, key=TRACE_KEY)
    assert report.ok, _failures(report)
    if verify_:
        done = router.resume(d.pending, selection="ok")
        assert done.outcome is Outcome.EXECUTE and done.tool_calls[0].arguments["note"] == API_KEY
        assert verify(_reloaded(done.trace), catalog=router.catalog, context=context, key=TRACE_KEY).ok


@pytest.mark.parametrize("verify_", [True, False])
def test_check_shows_a_write_carrying_a_typed_secret_beyond_guessing_on_a_card_verified_or_not(verify_: bool) -> None:
    """``Router.check(verify=False)`` (the ``Guard`` default) executed a grounded write whose note held the user's
    own API key, where ``verify=True`` capped it at a card (``secret_value``), and its honest trace failed
    ``jt.verify`` (the marker outside a secret slot without a ``hidden_value`` flag: no policy input to carry it).
    Both paths now show the call on a card, and the trace records the flags itself."""
    router = _pay_router()
    messages = [{"role": "user", "content": f"Pay EUR 4812.50 to {IBAN}, note {API_KEY}"}]
    d = router.check(messages, PAY, verify=verify_)
    assert d.outcome is Outcome.CONFIRM and not d.tool_calls
    assert "secret_value" in (d.trace.outcome.get("caps") or [])
    assert d.rule == (RULE_CHECK_GROUNDED if not verify_ else "P9.write.capped")
    assert d.prompt is not None and SECRET_MARKER in d.prompt.text and _clear(d.prompt.text, API_KEY) == []
    if not verify_:
        assert d.trace.policy_input is None and {"hidden_value", "secret_value"} <= set(d.trace.flags)
    report = verify(d.trace, catalog=router.catalog, context=router.context.with_messages(messages))
    assert report.ok, _failures(report)
    assert verify(d.trace, catalog=router.catalog).ok
    # a guessable copy (or none) still executes unverified: only a secret beyond guessing moves an outcome
    plain = router.check(messages[:1], {**PAY, "arguments": {**PAY["arguments"], "note": "rent"}}, verify=False)
    assert plain.rule == RULE_CHECK_GROUNDED and plain.outcome is Outcome.EXECUTE


def test_a_forged_hidden_value_flag_on_an_unverified_check_trace_is_still_read_with_the_context() -> None:
    """The trace's own ``hidden_value`` flag only excuses a marker; with the context, verify still finds a clear copy
    of the secret written anywhere in the trace."""
    router = _pay_router()
    messages = [{"role": "user", "content": f"Pay EUR 4812.50 to {IBAN}, note {API_KEY}"}]
    d = router.check(messages, PAY, verify=False)
    doc = json.loads(d.trace.to_json())
    doc["call"]["arguments"]["note"] = API_KEY
    report = verify(Trace.from_doc(doc), catalog=router.catalog, context=router.context.with_messages(messages))
    assert "secrets" in {c.name for c in report.failures}
    stripped = json.loads(d.trace.to_json())
    stripped["flags"] = [f for f in stripped["flags"] if f != "hidden_value"]
    assert "secrets" in {c.name for c in verify(Trace.from_doc(stripped), catalog=router.catalog).failures}


# --------------------------------------------------------------------------------------------------------------------
# backend faults (fail-closed-edges) inside a resume claim (multiprocess-cards)
# --------------------------------------------------------------------------------------------------------------------


class _Halt(BaseException):
    """Stands for what still propagates out of the router (``BaseException``, jevtools' own errors)."""


def _raising(state: dict[str, Any]) -> Any:
    def script(request: Any) -> dict[str, Any]:
        if "reply" in request.questions and state.get("raise") is not None:
            raise state["raise"]
        return {**R3, "reply": READ_AS_OK} if "reply" in request.questions else R3

    return script


@pytest.mark.parametrize("fault", [RuntimeError("transport down"), KeyError("boom"), _Halt("stop")])
def test_a_backend_fault_in_a_reply_turn_leaves_no_resume_claim_behind(fault: BaseException) -> None:
    """``decide_turn`` claims the stored card's id (in the router and in the shared store) while it resumes. A
    backend that raises in the reply round now fails the round closed (P0) instead of propagating, and an exception
    that still propagates leaves the router too; either way the claim is released: no worker finds the card
    "being resumed", and a click on the kept handle (the card the user saw) is not refused for it."""
    state: dict[str, Any] = {}
    store = InMemoryPendingStore()
    a, b = worker(store, _raising(state)), worker(store, _raising(state))
    card = decide_turn(a, REQUEST, context=ctx(a), store=store)
    assert card.pending is not None and card.prompt is not None
    reply = [*REQUEST, {"role": "assistant", "content": card.prompt.text}, {"role": "user", "content": "sure, go on"}]
    state["raise"] = fault
    if isinstance(fault, Exception):
        failed = decide_turn(a, reply, context=ctx(a), store=store)
        assert (failed.outcome, failed.rule, failed.tool_calls) == (Outcome.ABSTAIN, "P0.backend.fail_closed", [])
    else:
        with pytest.raises(_Halt):
            decide_turn(a, reply, context=ctx(a), store=store)
    state["raise"] = None
    assert a._resuming == set() and b._resuming == set()
    assert not any(p.state.get("adapter_resuming") for p, _ in store._items.values())
    kept = Pending.model_validate_json(card.pending.model_dump_json())
    clicked = b.resume(kept, selection="ok")  # not "being resumed": another worker's click is decided
    assert not clicked.tool_calls or clicked.outcome is Outcome.EXECUTE
    assert a.resume(card.pending_id or "", selection="ok").tool_calls  # the user's click on the card it showed


# --------------------------------------------------------------------------------------------------------------------
# the new critical inference (inference-provenance) x the click a critical card needs (0.3.0)
# --------------------------------------------------------------------------------------------------------------------

BANK = {"type": "function", "function": {"name": "update_bank_details", "description": "Change the payout account.",
        "parameters": {"type": "object", "required": ["iban"], "properties": {
            "iban": {"type": "string", "description": "The new IBAN"}}}}}  # fmt: skip
"""No declared risk: a write verb on bank details, so inferred ``critical`` (formerly ``write``)."""


def _bank_router(policy: Policy | None = None) -> Router:
    backend = LiveLike(picker({"tool": "update_bank_details", "update_bank_details.iban": "FIRST",
                               "reply": "Confirm"}), model=MODEL)  # fmt: skip
    return Router([BANK], backend=backend, context=Context(now=NOW), **({"policy": policy} if policy else {}))


def test_an_inferred_critical_write_needs_a_click_on_its_card() -> None:
    router = _bank_router()
    assert router.catalog.get("update_bank_details").tier is Tier.CRITICAL
    messages = [{"role": "user", "content": f"Change my payout account to {IBAN}"}]
    card = router.decide(messages)
    assert (card.outcome, card.rule) == (Outcome.CONFIRM, "P9.critical.confirm_band")
    back = router.resume(card.pending, reply="Sure, go ahead with that.")
    assert (back.outcome, back.rule, back.tool_calls) == (Outcome.CONFIRM, "P9.critical.click_required", [])
    done = router.resume(back.pending_id or "", reply="yes")
    assert (done.outcome, done.rule) == (Outcome.EXECUTE, "P9.critical.confirmed")
    checked = router.check(messages, {"name": "update_bank_details", "arguments": {"iban": IBAN}})
    assert checked.outcome is Outcome.CONFIRM and checked.pending is not None
    again = router.resume(checked.pending, reply="Sure, go ahead with that.")
    assert (again.rule, again.tool_calls) == ("P9.critical.click_required", [])
    for d in (card, back, done, checked, again):
        assert verify(d.trace, catalog=router.catalog, context=router.context.with_messages(messages)).ok


def test_reply_confirms_opts_an_inferred_critical_tool_back_in() -> None:
    router = _bank_router(Policy.from_toml_text("[tiers.critical]\nreply_confirms = true\n"))
    card = router.decide([{"role": "user", "content": f"Change my payout account to {IBAN}"}])
    done = router.resume(card.pending, reply="Sure, go ahead with that.")
    assert (done.outcome, done.rule) == (Outcome.EXECUTE, "P9.critical.confirmed")


# --------------------------------------------------------------------------------------------------------------------
# derived routers keep every key (fail-closed-edges, multiprocess-cards, secrets-everywhere)
# --------------------------------------------------------------------------------------------------------------------


def test_a_derived_router_keeps_the_pending_store_the_id_key_the_trace_key_and_the_feedback_log(tmp_path: Any) -> None:
    """``router_for`` (every ``jevtools serve`` request, an adapter given other tools) derives a router: it keeps the
    shared store (spent ids, claims, call cards), the ``id_key`` (ids of secret-bearing decisions, call links), the
    ``trace_key`` (signatures) and the feedback log; its traces verify with the key, and a card it raised and
    answered is refused to the base router through the store."""
    from jevtools.adapters._router import router_for
    from jevtools.feedback import FeedbackLog

    store = InMemoryPendingStore()
    log = FeedbackLog(tmp_path / "feedback.jsonl")
    ctx = Context(now=NOW, user={"name": "Sam", "stripe_api_key": API_KEY})
    base = Router([], backend=LiveLike({**CLOSE_SCRIPT, "close_ticket.ticket": {SECRET_MARKER: 0.97}}, model=MODEL),
                  context=ctx, id_key=ID_KEY, trace_key=TRACE_KEY, pending_store=store, feedback=log)  # fmt: skip
    derived = router_for(base, [CLOSE])
    assert derived is not base and derived.pending_store is store and derived.id_key == base.id_key
    assert derived.trace_key == base.trace_key and derived.feedback is log and derived._shared is not None
    request = f"Close ticket {API_KEY} please"
    card = derived.decide(request)
    assert card.trace.signature is not None
    assert verify(card.trace, catalog=derived.catalog, context=derived.context_for(request), key=TRACE_KEY).ok
    twin = router_for(base, [CLOSE])
    assert twin.decide(request).pending_id == card.pending_id  # one id_key: one id for the secret-bearing card
    later = twin.decide(request, context=twin.context.model_copy(update={"now": NOW + timedelta(seconds=5)}))
    assert later.pending is not None and later.pending_id != card.pending_id
    assert derived.resume(card.pending, selection="ok").tool_calls
    with pytest.raises(KeyError, match="was answered"):  # the call's other card, spent through the store
        twin.resume(Pending.model_validate_json(later.pending.model_dump_json()), selection="ok")


def test_jt_namespace_exports_used_here() -> None:
    assert jt.verify is verify and jt.Router is Router
