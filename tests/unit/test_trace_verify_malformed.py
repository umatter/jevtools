"""``verify`` on forged and malformed traces: regressions from the round-4 review (a relabelled proposed channel, an
unrowed default, long card chains, fields of the wrong type or range, check rounds verified with their context)."""

from __future__ import annotations

import copy
from typing import Any

import pytest

import jevtools as jt
from jevtools.backends.scripted import ScriptedBackend
from jevtools.decision import idempotency_key
from jevtools.demo.scenario import default_sources, scenario_context
from jevtools.policy import PolicyInput, evaluate
from jevtools.spec.catalog import Catalog
from jevtools.trace import Trace, verify
from tests.scenario import scripts
from tests.scenario.support import decide
from tests.unit.test_check_interplay import SURE, LiveLike, _card
from tests.unit.test_trace_verify import forged, transfer_card


def _replayed(doc: dict[str, Any]) -> None:
    """The outcome and idempotency key a forger recomputes from an edited policy input."""
    res = evaluate(PolicyInput.model_validate(doc["policy_input"]))
    doc["outcome"] = {"value": res.outcome.value, "rule": res.rule, "bottleneck": res.bottleneck, "shape": res.shape}
    if res.caps:
        doc["outcome"]["caps"] = list(res.caps)
    if res.reason:
        doc["outcome"]["reason"] = res.reason
    if res.outcome.value == "execute":
        doc["idempotency_key"] = idempotency_key(doc["trace_id"], doc["call"]["name"], doc["call"]["arguments"])


def test_a_held_unstated_number_relabelled_as_the_users_does_not_pass() -> None:
    """A ``C3.check.unstated`` card's number (channel ``generated``) relabelled ``user`` replayed to
    ``P9.write.execute`` passed every check: the proposed branch compared only value and ``p``."""
    router, card = _card(LiveLike(SURE))
    assert card.trace.outcome["rule"] == "C3.check.unstated"

    def edit(doc: dict[str, Any]) -> None:
        doc["bindings"]["total_baggages"]["channel"] = "user"
        for slot in doc["policy_input"]["slots"]:
            if slot["name"] == "total_baggages":
                slot["channel"] = "user"
                slot["flags"] = [f for f in slot.get("flags") or [] if f != "channel_violation"]
        doc["policy_input"]["flags"] = [f for f in doc["policy_input"].get("flags") or [] if f != "channel_violation"]
        _replayed(doc)

    forgery = forged(card.trace, edit)
    assert forgery.outcome["value"] == "execute"
    report = verify(forgery, catalog=router.catalog)
    redecode = next(c for c in report.checks if c.name == "redecode")
    assert redecode.ok is not True and "total_baggages" in redecode.detail
    honest = verify(card.trace, catalog=router.catalog)
    assert honest.ok


def _summarize(sibling: str) -> tuple[Catalog, jt.Context, jt.Decision]:
    head, attr, value = ("from_account", "currency", "acc_7731") if sibling == "row" else ("folder", "color", "Work")
    derived = {"type": "string", "description": "The derived value", "x-jev": {"default_from": f"{head}.{attr}"}}
    tool = {"type": "function", "function": {"name": "summarize", "description": "Summarize something.",
            "x-jev": {"risk": "write"}, "parameters": {"type": "object", "required": [], "properties": {
                head: {"type": "string", "description": "The account" if sibling == "row" else "The folder"},
                "value": derived}}}}  # fmt: skip
    catalog = Catalog.from_openai([tool], sources=list(default_sources()))
    context = scenario_context("Summarize my Savings account, folder Work, color red.")
    backend = ScriptedBackend({f"summarize.{head}.verify.*": 0.99, "summarize.authorized": 0.99})
    router = jt.Router(catalog, context=context, backend=backend)
    decision = router.check(context.messages, {"name": "summarize", "arguments": {head: value}}, verify=True)
    assert decision.trace.bindings["value"]["prov"].get("omitted")
    return catalog, context, decision


@pytest.mark.parametrize(("channel", "p"), [("user", 1.0), ("registry", 0.5)])
def test_an_unrowed_default_still_compares_its_p_and_channel(channel: str, p: float) -> None:
    """An omitted argument whose default needs the sibling's row was skipped before any comparison: a consistent
    rewrite of its channel or ``p`` went unseen (still SKIP, never a pass)."""
    catalog, context, decision = _summarize("row")

    def edit(doc: dict[str, Any]) -> None:
        doc["bindings"]["value"].update({"channel": channel, "p": p})
        for slot in doc["policy_input"]["slots"]:
            if slot["name"] == "value":
                slot["channel"] = channel

    report = verify(forged(decision.trace, edit), catalog=catalog)
    redecode = next(c for c in report.checks if c.name == "redecode")
    assert redecode.ok is False and "value" in redecode.detail


@pytest.mark.parametrize("sibling", ["row", "plain"])
def test_a_check_trace_verifies_with_its_context(sibling: str) -> None:
    """Every ``Router.check`` trace failed ``ballot_rebuild`` with its context: round 1 was rebuilt as a plain
    compile, but a check round asks only the ``authorized`` and ``verify`` Nouls."""
    catalog, context, decision = _summarize(sibling)
    report = verify(decision.trace, catalog=catalog, context=context)
    assert report.ok, report.failures
    rebuild = next(c for c in report.checks if c.name == "ballot_rebuild")
    assert rebuild.ok is None and "check" in rebuild.detail


def test_a_long_card_chain_is_reported_not_raised() -> None:
    router, card, ctx = transfer_card("critical")
    first = router.resume(card.pending_id or "", selection="pick:amount:0")
    second = router.resume(first.pending_id or "", selection=next(iter(first.pending.options)))
    assert verify(second.trace, catalog=router.catalog, card=[card.trace, first.trace], context=ctx).ok
    report = verify(second.trace, catalog=router.catalog, card=[card.trace] + [first.trace] * 400, context=ctx)
    assert not report.ok and [c.name for c in report.failures] == ["shape"]
    assert "chain" in report.failures[0].detail


def _r1() -> tuple[Any, dict[str, Any]]:
    router, _, decision = decide(scripts.R1, scripts.R1_REQUEST)
    return router, decision.trace.model_dump(mode="json")


EDITS = {
    "tier list": lambda doc: doc["composition"].update(tier=[]),
    "tier object": lambda doc: doc["composition"].update(tier={}),
    "response NaN": lambda doc: doc["rounds"][0]["calls"][0]["response"].update(x=float("nan")),
    "request inf": lambda doc: doc["rounds"][0]["calls"][0]["request"].update(x=float("inf")),
    "question int": lambda doc: doc["rounds"][0]["ballot"]["questions"].append(1),
    "questions float": lambda doc: doc["rounds"][0]["ballot"].update(questions=1e-9),
    "now too early": lambda doc: doc["context"].update(now="0001-01-01T00:00:00+23:59", tz="UTC"),
    "now too late": lambda doc: doc["context"].update(now="9999-12-31T23:59:59-05:00", tz=None),
}


@pytest.mark.parametrize("name", list(EDITS))
def test_a_malformed_field_is_reported_never_raised(name: str) -> None:
    router, base = _r1()
    doc = copy.deepcopy(base)
    EDITS[name](doc)
    report = verify(Trace.from_doc(doc), catalog=router.catalog)
    assert not report.ok
