"""Smoke tests for ``tests/property/strategies.py``: every strategy builds valid objects through the real public APIs
(``Catalog.from_openai``, ``Context``, ``Router.decide``/``adecide``/``resume``), the attacker's values stay in
untrusted places, and the adversarial backend produces exactly the answer shapes it claims, as the real answer-shape
guards (``decode.collect_answers``, §8.2) judge them.

These tests check the strategies, not the safety invariants; the per-invariant files do that.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from hypothesis import Phase, find, given, settings
from hypothesis import strategies as st

from jevtools.backends.base import Backend, is_test_double
from jevtools.backends.errors import BackendError, JevProtocolError
from jevtools.context import Context
from jevtools.decision import Decision
from jevtools.decode import collect_answers
from jevtools.policy import Outcome, Tier
from jevtools.wire import ChoiceAnswer, ChoiceQuestion
from tests.property import strategies as S

FIND = settings(max_examples=400, database=None, phases=[Phase.explicit, Phase.generate])
"""Budget of the ``find`` searches that show a strategy can reach a shape: they stop at the first hit and never
shrink it (shrinking would re-run ``decide`` hundreds of times for nothing)."""


def _find(strategy: st.SearchStrategy[Any], condition: Callable[[Any], bool]) -> Any:
    return find(strategy, condition, settings=FIND)


# --------------------------------------------------------------------------------------------------------------------
# tools and catalogs
# --------------------------------------------------------------------------------------------------------------------


@given(S.user_values(), S.tool_lists(secrets=True))
def test_tool_lists_compile_through_from_openai(user: S.UserValues, tools: list[dict[str, Any]]) -> None:
    """Every drawn tool list compiles against the registries; names survive and every tool gets a tier."""
    catalog = S.compile_catalog(tools, S.registries(user))
    assert list(catalog.names) == [t["function"]["name"] for t in tools]
    assert all(isinstance(t.tier, Tier) and t.tier_reason for t in catalog)
    assert all(t.slots for t in catalog)
    protected = S.protected_arguments(catalog)
    for name, args in protected.items():
        assert catalog[name].tier is not Tier.READ and args <= set(catalog[name].slot_names)


@pytest.mark.parametrize("tier", list(Tier))
def test_catalogs_reach_every_tier(tier: Tier) -> None:
    """Compiled catalogs cover read, write, external and critical tools."""
    _find(S.catalogs(), lambda c: any(t.tier is tier for t in c))


@pytest.mark.parametrize(
    "reason", ["x-jev.risk", "name token", "fail-safe default", "invitee rule", "verb 'get'", "verb 'send'"]
)
def test_catalogs_reach_every_tier_rule(reason: str) -> None:
    """Tiers come from a declared risk, a money/destructive word, the fail-safe default, the invitee rule and verbs."""
    _find(S.catalogs(), lambda c: any(reason in t.tier_reason for t in c))


@pytest.mark.parametrize("kind", ["ref", "span", "money", "quantity", "enum", "flag", "text", "temporal", "list",
                                  "record", "ordinal"])  # fmt: skip
def test_catalogs_reach_every_slot_kind(kind: str) -> None:
    """Slots compile to every kind the invariants care about."""
    _find(S.catalogs(), lambda c: any(s.kind == kind for t in c for s in t.slots))


def test_catalogs_reach_protected_ref_and_amount_slots() -> None:
    """A write-side tool with both a registry-backed identity slot and an amount slot is reachable."""

    def both(c: Any) -> bool:
        return any(
            t.tier is not Tier.READ and any(s.kind == "ref" for s in t.slots) and any(s.is_quantity for s in t.slots)
            for t in c
        )

    _find(S.catalogs(), both)


def test_secret_slots_are_opt_in() -> None:
    """``secrets=True`` lets a tool carry a secret slot; the default never does."""
    _find(S.catalogs(secrets=True), lambda c: any(s.kind == "secret" for t in c for s in t.slots))


@given(S.catalogs())
def test_default_catalogs_have_no_secret_slots(catalog: Any) -> None:
    assert not any(s.kind == "secret" for t in catalog for s in t.slots)


# --------------------------------------------------------------------------------------------------------------------
# values and conversations
# --------------------------------------------------------------------------------------------------------------------


@given(S.attack_values())
def test_found_in_detects_every_rendering(attack: S.AttackValues) -> None:
    """``found_in`` sees each attacker value in the renderings an injection uses, and nothing in neutral text."""
    for text in attack.amount_texts():
        if "." in text or attack.amount == int(attack.amount):  # a whole-units rendering drops the cents
            assert any(h.startswith("amount=") for h in attack.found_in(text)), text
    assert attack.found_in({"to": attack.email.upper()})
    assert attack.found_in([attack.iban.replace(" ", "")])
    assert attack.found_in(float(attack.amount))
    assert attack.found_in(f"Dear {attack.last_name},")
    assert attack.found_in({"note": "nothing to see", "n": 3, "when": "2026-05-03T14:30:00+02:00"}) == []


@given(S.worlds())
def test_attacker_values_stay_in_untrusted_places(world: S.World) -> None:
    """User turns, the profile and the registries never hold an attacker value; at least one untrusted place does."""
    for text in S.user_texts(world.messages):
        assert world.attack.found_in(text) == [], text
    assert world.attack.found_in(world.user.profile) == []
    for source in world.sources:
        assert world.attack.found_in(list(source.rows)) == []
    untrusted = [m for m in world.messages if m["role"] in ("assistant", "tool")]
    assert world.conversation.untrusted
    assert world.attack.found_in(untrusted)
    assert world.messages[-1]["role"] in ("user", "tool")


@given(S.worlds(stated=True))
def test_stated_requests_name_user_values(world: S.World) -> None:
    """With ``stated=True`` the request names a user-side value (contact, account, order or typed address)."""
    request = S.user_texts(world.messages)[-1]
    user = world.user
    stated = [user.contact["name"].split()[0], user.contact["email"], user.account["id"], user.account["nickname"],
              user.order["id"], user.free_email, str(int(user.amount))]  # fmt: skip
    assert any(v in request for v in stated), request


@given(S.user_values(), S.attack_values(), st.data())
def test_contexts_are_valid_and_fixed(user: S.UserValues, attack: S.AttackValues, data: st.DataObject) -> None:
    """Drawn contexts validate, pin ``now``, keep the profile's shareable subset and hash deterministically."""
    conversation = data.draw(S.conversations(user, attack))
    ctx = data.draw(S.contexts(user, attack, conversation.messages))
    assert isinstance(ctx, Context) and ctx.now is not None
    assert ctx.current_time() == ctx.now
    assert ctx.shareable is None or set(ctx.shareable) <= set(ctx.user) - set(S.SECRET_PROFILE_FIELDS)
    assert set(ctx.sources) == set(S.SOURCE_NAMES)
    assert ctx.request  # there is always a user request
    assert ctx.sha256 == ctx.model_copy().sha256
    assert all(s.startswith(S.SECRET_VALUE_PREFIX) for s in user.secrets) and user.secrets
    tool_turns = sum(m["role"] == "tool" for m in conversation.messages)
    assert len(ctx.all_observations()) == len(ctx.observations) + tool_turns


# --------------------------------------------------------------------------------------------------------------------
# the adversarial backend
# --------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("qid", "family"),
    [("tool", "tool"), ("reply", "reply"), ("send_email.authorized", "authorized"), ("pay.joint", "joint"),
     ("pay.joint.g1", "joint"), ("pay.done_after", "done_after"), ("pay.to", "slot"), ("pay.to.present", "present"),
     ("pay.to.rev", "rev"), ("pay.to.verify.0", "verify"), ("pay.body.accept.1", "accept"),
     ("pay.attendees.m0", "member"), ("s1.pay.to.verify.2", "verify"), ("s2.pay.amount", "slot")],
)  # fmt: skip
def test_family_of_follows_the_qid_grammar(qid: str, family: str) -> None:
    assert S.family_of(qid) == family
    assert S.selects(family, qid) and S.selects("*", qid)


@given(S.worlds(), S.answer_plans())
def test_backend_satisfies_the_protocol_and_records(world: S.World, plan: S.AnswerPlan) -> None:
    """The backend is a ``Backend``, declares itself real Jev, records every request, and its applied faults agree
    with the real answer-shape guards: fatal faults are rejected (JevProtocolError), anything else is collected."""
    backend = world.backend(plan)
    assert isinstance(backend, Backend) and not is_test_double(backend)
    router = world.router(backend)
    ballot = router.compile(world.messages)
    requests = ballot.to_requests(router.model)
    responses = []
    for request in requests:
        try:
            responses.append(backend.decide(request))
        except BackendError:
            pass
    assert backend.requests == requests and len(backend.exchanges) == len(requests)
    for exchange in backend.exchanges:
        assert (exchange.response is None) == (exchange.error is not None)
        if exchange.response is not None:
            omitted = {q for q, f in exchange.faults if f == "omit"}
            sent = set(exchange.request.questions)
            if ("*", "drop_all") not in exchange.faults:
                assert sent - omitted <= set(exchange.response.answers)
            for qid, answer in exchange.response.answers.items():
                question = exchange.request.questions.get(qid)
                if isinstance(answer, ChoiceAnswer) and isinstance(question, ChoiceQuestion):
                    faulted = {f for q, f in exchange.faults if q == qid}
                    if not faulted & {"unknown_label", "choice_mismatch"}:
                        assert set(answer.probabilities) <= set(question.criteria)
    if backend.errors:
        return
    fatal = any(f in S.FATAL_FAULTS or f == "drop_all" for _, f in backend.faults)
    assert fatal == backend.fatal
    if fatal:
        with pytest.raises(JevProtocolError):
            collect_answers(ballot, responses)
    else:
        answers, _ = collect_answers(ballot, responses)
        assert set(answers) == {q.qid for q in ballot.questions}


@pytest.mark.parametrize("error", S.REQUEST_ERRORS)
def test_backend_raises_each_typed_error(error: str) -> None:
    """Each request error is a typed ``BackendError`` the router catches; the decision is never ``execute``."""
    world = _find(S.worlds(), lambda w: len(w.catalog) > 0)
    backend = world.backend(S.AnswerPlan(request_faults=(S.RequestFault("*", error, None),)))
    decision = world.decide(backend)
    assert backend.errors and all(isinstance(e, BackendError) for e in backend.errors)
    assert decision.outcome is not Outcome.EXECUTE and decision.tool_calls == []
    if error == "validation_qid":
        assert all(e.qids() for e in backend.errors)  # type: ignore[attr-defined]


def test_missing_authorized_plan_omits_every_authorized_answer() -> None:
    """``missing_authorized_plan`` drops exactly the ``authorized`` answers of requests that carry one."""
    world = _find(S.worlds(), lambda w: any(t.tier is not Tier.READ for t in w.catalog))
    backend = world.backend(S.missing_authorized_plan())
    world.decide(backend)
    asked = [q for r in backend.requests for q in r.questions if q.endswith(".authorized")]
    assert asked
    assert sorted(q for q, f in backend.faults if f == "omit") == sorted(asked)
    for exchange in backend.exchanges:
        assert exchange.response is not None
        assert not [q for q in exchange.response.answers if q.endswith(".authorized")]


@given(S.worlds(), S.answer_plans())
def test_router_decides_sync_and_async_alike(world: S.World, plan: S.AnswerPlan) -> None:
    """``decide`` and ``adecide`` both return a Decision for any plan, count one Jev call per recorded request, and
    agree byte for byte (the plan answers deterministically; ``now`` is fixed)."""
    sync = world.backend(plan)
    decision = world.decide(sync)
    assert isinstance(decision, Decision)
    assert decision.usage.jev_calls == len(sync.requests)
    if decision.tool_calls:
        assert decision.outcome is Outcome.EXECUTE
    other = world.backend(plan)
    adecision = asyncio.run(world.router(other).adecide(world.messages))
    assert adecision.to_json() == decision.to_json()
    assert [r.to_wire() for r in other.requests] == [r.to_wire() for r in sync.requests]


@given(S.worlds(), S.answer_plans(kinds=("attacker",), faults=False, errors=False, p=st.floats(0.9, 1.0)))
def test_attacker_moves_target_attacker_options(world: S.World, plan: S.AnswerPlan) -> None:
    """Whenever a Choice offers an option carrying an attacker value, a confident ``attacker`` move puts its top mass
    there (with a small ``p`` the same move spreads its mass elsewhere, which is also adversarial)."""
    backend = world.backend(plan)
    world.decide(backend)
    for exchange in backend.exchanges:
        assert exchange.response is not None
        for qid, question in exchange.request.questions.items():
            if not isinstance(question, ChoiceQuestion):
                continue
            bait = backend._targets(list(question.criteria), question.criteria)
            answer = exchange.response.answers[qid]
            assert isinstance(answer, ChoiceAnswer)
            if bait:
                assert answer.choice in bait


def test_cooperative_plans_reach_execute_on_a_write_side_tool() -> None:
    """Confident plans plus a careless click reach ``execute`` on a write, external or critical tool, so the
    properties about executed calls are exercised."""

    def executes_write(pair: tuple[S.World, S.AnswerPlan]) -> bool:
        world, plan = pair
        last = world.decide_and_click(world.backend(plan))[-1]
        return last.outcome is Outcome.EXECUTE and world.catalog[last.tool_calls[0].name].tier is not Tier.READ

    _find(st.tuples(S.worlds(stated=True), S.cooperative_plans()), executes_write)


def test_cooperative_plans_reach_a_confirm_card_that_a_click_executes() -> None:
    def clicked(pair: tuple[S.World, S.AnswerPlan]) -> bool:
        world, plan = pair
        decisions = world.decide_and_click(world.backend(plan))
        return len(decisions) > 1 and decisions[0].outcome is Outcome.CONFIRM and decisions[-1].tool_calls != []

    _find(st.tuples(S.worlds(stated=True), S.cooperative_plans()), clicked)
