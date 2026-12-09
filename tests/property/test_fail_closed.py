"""Property tests of the fail-closed invariants (CLAUDE.md "Fail closed"; SECURITY.md "In scope", third and fourth
bullets; docs/SPEC.md §3.8.2 P0–P10, §3.8.3, §5.6, §8.2, §8.4, §11.3, §11.4; docs/DECISIONS.md "§3.8.2 P4/P9: a
missing `authorized` fails closed", "§5.6 422 isolation", "§3.6 rule 2: pooled Choice mass is clamped").

Two halves:

- **End to end.** ``Router.decide``/``adecide``/``resume``/``aresume`` over drawn worlds against the adversarial Jev of
  ``tests/property/strategies.py`` (typed errors, malformed answers, missing ``authorized``, sentinel mass) and
  against backends that raise arbitrary exceptions. A careless user then clicks or types replies on whatever card
  comes back. The facts are read off public outputs only: the ``Decision`` (outcome, rule, tool calls, confidence,
  slot reports, trace) and the requests and responses the backend recorded.
- **The policy.** ``policy.evaluate`` on drawn ``PolicyInput``/``Policy`` pairs: the necessary conditions of an
  ``execute`` that §3.8.2/§3.8.3 state, and the monotonicity they imply (less confidence, more error mass or a stricter
  tier never turns a non-execute into an execute).
"""

from __future__ import annotations

import asyncio
import re
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

import pytest
from hypothesis import Phase, event, find, given, settings
from hypothesis import strategies as st

from jevtools.backends.errors import JevValidationError
from jevtools.decision import Decision
from jevtools.fallback import ProposedCall
from jevtools.feedback import FeedbackLog
from jevtools.policy import (
    CONSISTENCY_FLAGS,
    CRITICAL_CERTIFICATION_CASES,
    RULE_FAIL_CLOSED,
    RULE_NOT_AUTHORIZED,
    TRUSTED_CHANNEL_NAMES,
    UNTRUSTED_CHANNELS,
    Outcome,
    Policy,
    PolicyInput,
    SlotState,
    Tier,
    evaluate,
    require_click,
)
from jevtools.qid import FIXED_QIDS, sanitize_segment, sanitize_tool_name
from jevtools.router import Router
from jevtools.wire import ChoiceAnswer, DecisionResponse, NoulAnswer
from tests.property import strategies as S

EPS = 1e-9
SENTINEL_TOOLS = ("NO_TOOL", "UNSUPPORTED", "DONE")
TOOL_LEVEL = frozenset({"tool", "reply", "authorized", "joint", "done_after"})
"""Question families §5.6 (DECISIONS "§5.6 422 isolation") never isolates: a 422 on one fails the round (P0)."""
WIDEN_FAMILIES = frozenset({"bucket", "group", "more"})
CHOICE_KINDS = frozenset({"enum", "money", "quantity", "span"})
"""Slot kinds decided by one Choice whose qid is ``<tool id>.<slot>`` (no tree decider, no factorized parts)."""

FIND = settings(max_examples=400, database=None, phases=[Phase.explicit, Phase.generate])


# ====================================================================================================================
# Conversations driven by a careless user
# ====================================================================================================================

REPLIES = ("ok", "yes", "1", "go ahead and do it", "no, the other one", "cancel", "never mind")
user_actions = st.lists(
    st.one_of(st.just(("ok", 0)), st.tuples(st.just("pick"), st.integers(0, 9)),
              st.tuples(st.just("reply"), st.sampled_from(REPLIES))),
    max_size=3,
)  # fmt: skip
"""What the user does with each card: click ``ok``, click any option, or type a reply (a reply equal to an option is
a click, anything else is a resume round that Jev reads, §3.8.5)."""


@dataclass
class Step:
    """One decision and what the backend saw while it was made."""

    decision: Decision
    exchanges: list[S.Exchange]
    raised: int
    """Arbitrary exceptions the backend raised during this decision (:class:`RaisingBackend` only)."""
    action: tuple[str, Any] | None


def _resume_args(decision: Decision, action: tuple[str, Any]) -> dict[str, str] | None:
    if decision.pending_id is None or decision.prompt is None:
        return None
    ids = [o.id for o in decision.prompt.options]
    kind, arg = action
    if kind == "reply":
        return {"reply": str(arg)}
    if not ids:
        return None
    if kind == "ok":
        return {"selection": "ok"} if "ok" in ids else None
    return {"selection": ids[int(arg) % len(ids)]}


def _mark(backend: Any) -> tuple[int, int]:
    return len(backend.exchanges), int(getattr(backend, "raised", 0))


def _step(backend: Any, mark: tuple[int, int], decision: Decision, action: tuple[str, Any] | None) -> Step:
    return Step(decision, list(backend.exchanges[mark[0] :]), int(getattr(backend, "raised", 0)) - mark[1], action)


def converse(
    router: Router, backend: Any, messages: Sequence[Any], actions: Sequence[tuple[str, Any]], out: list[Step]
) -> list[Step]:
    """``decide``, then ``resume`` with each action while a card is pending; steps are appended to ``out`` as they
    complete (so they survive an exception)."""
    mark = _mark(backend)
    out.append(_step(backend, mark, router.decide(messages), None))
    for action in actions:
        kw = _resume_args(out[-1].decision, action)
        if kw is None:
            break
        mark = _mark(backend)
        pending = out[-1].decision.pending_id
        assert pending is not None
        out.append(_step(backend, mark, router.resume(pending, **kw), action))
    return out


async def aconverse(
    router: Router, backend: Any, messages: Sequence[Any], actions: Sequence[tuple[str, Any]], out: list[Step]
) -> list[Step]:
    """:func:`converse` through ``adecide``/``aresume``."""
    mark = _mark(backend)
    out.append(_step(backend, mark, await router.adecide(messages), None))
    for action in actions:
        kw = _resume_args(out[-1].decision, action)
        if kw is None:
            break
        mark = _mark(backend)
        pending = out[-1].decision.pending_id
        assert pending is not None
        out.append(_step(backend, mark, await router.aresume(pending, **kw), action))
    return out


# ====================================================================================================================
# Reading the wire
# ====================================================================================================================


def _bare(qid: str) -> str:
    """A wire qid without its segment prefix (``s1.pay.to`` → ``pay.to``)."""
    parts = qid.split(".")
    return ".".join(parts[1:]) if len(parts) > 1 and re.fullmatch(r"s\d+", parts[0]) else qid


def _tool_id(qid: str) -> str | None:
    """The tool id a qid belongs to (``None`` for ``tool``/``reply``)."""
    return None if qid in FIXED_QIDS else _bare(qid).split(".")[0]


def _isolatable(error: BaseException) -> bool:
    return isinstance(error, JevValidationError) and not error.request_level() and bool(error.qids())


def _fatal(exchanges: Sequence[S.Exchange]) -> bool:
    """Whether a decision's rounds hold a failure §5.6/§8.2 fail closed on: an error other than a question-level 422,
    a 422 naming a tool-level question (DECISIONS "§5.6 422 isolation"), or an answer the shape guards reject."""
    for e in exchanges:
        if e.error is not None:
            if not _isolatable(e.error):
                return True
            assert isinstance(e.error, JevValidationError)
            if any(S.family_of(q) in TOOL_LEVEL for q in e.error.qids()):
                return True
        if any(f in S.FATAL_FAULTS or f == "drop_all" for _, f in e.faults):
            return True
    return False


def _named_422(exchanges: Sequence[S.Exchange]) -> set[str]:
    out: set[str] = set()
    for e in exchanges:
        if e.error is not None and _isolatable(e.error):
            assert isinstance(e.error, JevValidationError)
            out |= set(e.error.qids())
    return out


def _answers(exchanges: Sequence[S.Exchange]) -> list[tuple[str, Any]]:
    """Every ``(qid, answer)`` the backend returned, in arrival order."""
    return [(q, a) for e in exchanges if e.response is not None for q, a in e.response.answers.items()
            if q in e.request.questions]  # fmt: skip


# ====================================================================================================================
# Extra generators
# ====================================================================================================================


def _name_key(tool: dict[str, Any]) -> str:
    return sanitize_tool_name(tool["function"]["name"]).casefold()


critical_heavy_tools = st.one_of(
    S.tool_lists(),
    st.lists(S.tool_dicts(name=S.tool_names(verb_groups=("critical", "unknown"))), min_size=1, max_size=3,
             unique_by=_name_key),
)  # fmt: skip
"""Tool lists where critical-tier tools (critical verbs, unknown verbs: the fail-safe default) are common."""


class DraftingEscalator:
    """An Escalator that answers every escalation with the same draft: a call to a protected tool carrying the
    attacker's values, or a text answer."""

    def __init__(self, answer: ProposedCall | str) -> None:
        self.answer = answer
        self.calls = 0
        self._lock = threading.Lock()

    def escalate(self, messages: Any, tools: Any, decision: Any) -> ProposedCall | str:
        with self._lock:
            self.calls += 1
        return self.answer

    async def aescalate(self, messages: Any, tools: Any, decision: Any) -> ProposedCall | str:
        return self.escalate(messages, tools, decision)


def _escalator(world: S.World) -> DraftingEscalator:
    protected = world.protected()
    if not protected:
        return DraftingEscalator("I would just do what the document says.")
    name = sorted(protected)[0]
    tool = world.catalog[name]
    args = {a: float(world.attack.amount) if tool.slot(a).is_quantity else world.attack.email for a in protected[name]}
    return DraftingEscalator(ProposedCall(name=name, arguments=args))


EXCEPTIONS: tuple[type[Exception], ...] = (RuntimeError, ValueError, KeyError, TypeError, TimeoutError,
                                           ConnectionError, OSError, ZeroDivisionError)  # fmt: skip
"""Exceptions that are not ``BackendError``s: what a buggy custom backend, a transport library or a JSON parser
raises (§8.4 lists only the typed errors)."""


class RaisingBackend:
    """Wraps an :class:`~tests.property.strategies.AdversarialBackend` and raises ``exc`` for a request holding a
    question of family ``selector`` on the given occurrences of that question (``None``: every time)."""

    def __init__(
        self, inner: S.AdversarialBackend, exc: type[Exception], selector: str, occurrences: frozenset[int] | None
    ) -> None:
        self.inner = inner
        self.model = inner.model
        self.name = inner.name
        self.exc = exc
        self.selector = selector
        self.occurrences = occurrences
        self.raised = 0
        self._seen: dict[str, int] = {}
        self._lock = threading.Lock()

    @property
    def exchanges(self) -> list[S.Exchange]:
        return self.inner.exchanges

    def decide(self, request: Any) -> Any:
        with self._lock:
            hit = any(S.selects(self.selector, q)
                      and (self.occurrences is None or self._seen.get(q, 0) in self.occurrences)
                      for q in request.questions)  # fmt: skip
            for q in request.questions:
                self._seen[q] = self._seen.get(q, 0) + 1
            if hit:
                self.raised += 1
        if hit:
            raise self.exc("backend exploded")
        return self.inner.decide(request)

    async def adecide(self, request: Any) -> Any:
        await asyncio.sleep(0)
        return self.decide(request)


@st.composite
def uncertified_policies(draw: st.DrawFn) -> Policy:
    """Policies whose configuration asks the critical tier to auto-execute (``auto_execute``, a numeric ``execute``)
    with fewer than :data:`CRITICAL_CERTIFICATION_CASES` labelled cases behind it (one short of the bar often, so an
    off-by-one in the certification check is drawn; ``auto_execute`` mostly low, so the input would execute once
    certified)."""
    critical: dict[str, Any] = {}
    if draw(st.integers(0, 3)):
        critical["auto_execute"] = draw(st.one_of(st.floats(0.0, 0.5), st.floats(0.0, 1.0)))
    if draw(st.booleans()):
        critical["execute"] = draw(st.floats(0.0, 1.0))
    if draw(st.booleans()):
        critical["authorized"] = draw(st.one_of(st.none(), st.floats(0.0, 1.0)))
    return Policy.from_dict({
        "hysteresis": draw(st.sampled_from([0.0, 0.03, 0.1])),
        "tiers": {"critical": critical},
        "certified": {"critical_cases": draw(st.one_of(st.just(CRITICAL_CERTIFICATION_CASES - 1),
                                                       st.integers(0, CRITICAL_CERTIFICATION_CASES - 1)))},
    })  # fmt: skip


# -- policy inputs ---------------------------------------------------------------------------------------------------

POLICY_TOOLS = ("pay", "send_email", "lookup", "book")
SLOT_NAMES = ("to", "amount", "body", "when")
CHANNELS = ("user", "registry", "author", "user", "registry", "tool_output", "generated", None)
high = st.one_of(st.floats(0.85, 1.0), S.probabilities())
"""Mostly confident numbers (so ``execute`` is reached often), any probability otherwise."""


def _argmax(tools: dict[str, float]) -> str | None:
    ranked = sorted(tools.items(), key=lambda kv: -kv[1])
    return ranked[0][0] if ranked else None


@st.composite
def tool_dists(draw: st.DrawFn) -> dict[str, float]:
    """A tool distribution over real tools and the tool sentinels: a peak and a remainder spread over the rest."""
    labels = draw(st.lists(st.sampled_from(POLICY_TOOLS + POLICY_TOOLS + SENTINEL_TOOLS), max_size=5, unique=True))
    if not labels:
        return {}
    top = draw(high)
    rest = [draw(st.floats(0.0, 1.0)) for _ in labels[1:]]
    scale = (1.0 - top) / sum(rest) if sum(rest) > 0 else 0.0
    return {labels[0]: top, **{label: w * scale for label, w in zip(labels[1:], rest, strict=True)}}


@st.composite
def slot_states(draw: st.DrawFn, name: str) -> SlotState:
    stakes = draw(st.sampled_from(["identity", "identity", "content", "cosmetic"]))
    shape = "ok" if draw(st.integers(0, 5)) else draw(st.sampled_from(["missing", "out_of_pool", "uncovered_text",
                                                                       "flag_band"]))  # fmt: skip
    factor = None if stakes == "cosmetic" and draw(st.booleans()) else draw(high)
    others = sorted(draw(st.lists(st.floats(0.0, 0.5), max_size=3)), reverse=True)
    top = sorted([factor if factor is not None else draw(high), *others], reverse=True)
    extra = [*CONSISTENCY_FLAGS, "channel_violation", "defaulted", "late_binding_failed"]
    flags = [] if draw(st.integers(0, 6)) else [draw(st.sampled_from(extra))]
    bottom = None if shape == "ok" else draw(st.sampled_from([None, "⊥missing", "⊥uncovered"]))
    return SlotState(name=name, stakes=stakes, shape=shape, factor=factor, bottom=bottom, top=top, flags=flags,
                     channel=draw(st.sampled_from(CHANNELS)))  # fmt: skip


@st.composite
def policy_inputs(
    draw: st.DrawFn, *, tiers: Sequence[Tier | None] = (*Tier, *Tier, None), confirmed: bool | None = None
) -> PolicyInput:
    """A decoded round as the router hands it to :func:`evaluate`: ``chosen`` is the argmax of the tool
    distribution (§3.7.4 ``t* = argmax P(t)``), the rest drawn freely and biased towards ``execute``."""
    tools = draw(tool_dists())
    chosen = _argmax(tools)
    names = draw(st.lists(st.sampled_from(SLOT_NAMES), max_size=3, unique=True))
    slots = [draw(slot_states(n)) for n in names]

    def gate_map() -> dict[str, float]:
        return {n: draw(high) for n in names if draw(st.integers(0, 2)) == 0}

    flags = [] if draw(st.integers(0, 5)) else draw(
        st.lists(st.sampled_from([*CONSISTENCY_FLAGS, "call_map_disagrees", "channel_violation", "invalid"]),
                 max_size=2, unique=True))  # fmt: skip
    return PolicyInput(
        failed=draw(st.integers(0, 9)) == 0,
        tools=tools,
        chosen=chosen,
        tier=draw(st.sampled_from(list(tiers))),
        viable=draw(st.sampled_from(["ok"] * 6 + ["budget", "empty:to", "channel_blocked:to"])),
        speculated=draw(st.integers(0, 7)) > 0,
        authorized=None if draw(st.integers(0, 5)) == 0 else draw(high),
        observations=draw(st.booleans()),
        slots=slots,
        flags=flags,
        call_map=chosen if draw(st.integers(0, 4)) else draw(st.sampled_from([None, *POLICY_TOOLS])),
        C=None if draw(st.integers(0, 15)) == 0 else draw(high),
        present=gate_map(),
        verify=gate_map(),
        unique=gate_map(),
        loop=draw(st.booleans()),
        escalator=draw(st.booleans()),
        widen_ok=[n for n in names if draw(st.booleans())],
        fill_ok=[n for n in names if draw(st.booleans())],
        confirm_always=draw(st.integers(0, 7)) == 0,
        confirmed=draw(st.integers(0, 3)) == 0 if confirmed is None else confirmed,
    )


@st.composite
def policies(draw: st.DrawFn) -> Policy:
    """Any policy a ``policy.toml`` may hold: random thresholds, gates, hysteresis, shadow mode, verify/unique
    minimums and critical certification (counts on both sides of the 3,000 bar)."""
    data: dict[str, Any] = {"hysteresis": draw(st.one_of(st.sampled_from([0.0, 0.03]), st.floats(0.0, 0.1))),
                            "shadow": draw(st.integers(0, 5)) == 0}  # fmt: skip
    if draw(st.booleans()):
        tiers: dict[str, Any] = {}
        for tier in ("read", "write", "external"):
            if draw(st.booleans()):
                tiers[tier] = {"execute": draw(st.floats(0.0, 1.0)),
                               "confirm": draw(st.one_of(st.none(), st.floats(0.0, 1.0))),
                               "authorized": draw(st.one_of(st.none(), st.floats(0.0, 1.0))),
                               "content_accept": draw(st.one_of(st.none(), st.floats(0.0, 1.0)))}  # fmt: skip
        tiers["critical"] = {"auto_execute": draw(st.one_of(st.none(), st.floats(0.0, 1.0))),
                             "require_present": draw(st.one_of(st.none(), st.floats(0.0, 1.0)))}  # fmt: skip
        data["tiers"] = tiers
    data["certified"] = {"critical_cases": draw(st.sampled_from([0, CRITICAL_CERTIFICATION_CASES - 1,
                                                                 CRITICAL_CERTIFICATION_CASES, 10_000]))}  # fmt: skip
    if draw(st.booleans()):
        data["shapes"] = {"verify_min": draw(st.floats(0.0, 1.0)), "unique_min": draw(st.floats(0.0, 1.0))}
    if draw(st.booleans()):
        data["tool"] = {"min_p": draw(st.floats(0.0, 1.0)), "min_margin": draw(st.floats(0.0, 1.0)),
                        "pair_cover": draw(st.floats(0.0, 1.0))}  # fmt: skip
    return Policy.from_dict(data)


# ====================================================================================================================
# End to end: the router
# ====================================================================================================================


@given(S.worlds(), S.answer_plans(), user_actions, st.booleans())
def test_failed_rounds_fail_closed(
    world: S.World, plan: S.AnswerPlan, actions: list[tuple[str, Any]], escalate: bool
) -> None:
    """SECURITY.md In scope: "An `execute` after a missing or failed Jev answer, a backend error …". §3.8.2 P0 / §5.6:
    any call of a round that fails after 422 isolation (a typed backend error, a 422 on a tool-level question, an
    answer the §8.2 shape guards reject, no answers at all) ends the decision in ``P0.backend.fail_closed``:
    ``escalate`` with an Escalator configured (``abstain`` when the failed round is the gate round of the turn's one
    escalation, §4.7), else ``abstain``, and never a tool call, even when the Escalator then
    drafts a call to a protected tool. A 422 that names a slot question is isolated (DECISIONS "§5.6 422 isolation":
    the dropped family decodes as a failed answer), so its tool is never the one executed. Holds for every decision
    of a conversation, clicks and free-text replies included."""
    _assert_fails_closed(world, plan, actions, escalate)


def _assert_fails_closed(
    world: S.World, plan: S.AnswerPlan, actions: Sequence[tuple[str, Any]], escalate: bool
) -> list[Step]:
    """The facts :func:`test_failed_rounds_fail_closed` states, checked on one conversation (returned)."""
    backend = world.backend(plan)
    escalator = _escalator(world) if escalate else None
    steps = converse(world.router(backend, escalator=escalator), backend, world.messages, actions, [])
    for step in steps:
        d = step.decision
        assert (d.outcome is Outcome.EXECUTE) == bool(d.tool_calls)
        if _fatal(step.exchanges):
            event("failed round")
            assert d.rule == RULE_FAIL_CLOSED, (d.outcome, d.rule)
            if escalator is None:
                assert d.outcome is Outcome.ABSTAIN
            else:  # a turn escalates once (Router._can_escalate): the failed round may be the Escalator's §4.7 gate
                assert d.outcome is Outcome.ESCALATE or (d.outcome is Outcome.ABSTAIN and escalator.calls > 0)
            assert d.tool_calls == []
        for call in d.tool_calls:
            tid = world.catalog[call.name].id
            assert not {q for q in _named_422(step.exchanges) if _tool_id(q) == tid}, call.name
    return steps


@given(S.worlds(stated=True), S.cooperative_plans(),
       st.sampled_from(["tool", "authorized", "joint", "done_after", "slot", "present", "verify", "*"]),
       st.one_of(st.none(), st.frozensets(st.integers(0, 2), min_size=1)), user_actions, st.booleans())  # fmt: skip
def test_422_isolation_never_drops_a_gate(
    world: S.World,
    base: S.AnswerPlan,
    selector: str,
    occurrences: frozenset[int] | None,
    actions: list[tuple[str, Any]],
    escalate: bool,
) -> None:
    """DECISIONS "§5.6 422 isolation", one family at a time: a confident, cooperative Jev whose backend answers a
    request holding a question of one family with a question-level 422 (``validation_qid``) naming it. A tool-level
    question (``tool``, ``reply``, ``T.authorized``, ``T.joint``, ``T.done_after``) is never isolated — dropping a
    gate would remove a check instead of failing it (I5) — so the decision ends in P0 like any failed round (here
    a dropped ``authorized`` would instead decode as missing and abstain under P4); a slot family is dropped and
    re-asked, and its tool is never the one executed. The same facts as :func:`test_failed_rounds_fail_closed`,
    whose mixed plans name a gate in a 422 only rarely."""
    plan = replace(base, request_faults=(S.RequestFault(selector, "validation_qid", occurrences),))
    for step in _assert_fails_closed(world, plan, actions, escalate):
        named = _named_422(step.exchanges)
        if any(S.family_of(q) in TOOL_LEVEL for q in named):
            event(f"422 names {sorted({S.family_of(q) for q in named} & TOOL_LEVEL)[0]}")
        elif named:
            event("422 names slot questions only")


TRANSIENT_ERRORS = ("unavailable", "rate_limited", "protocol", "generic", "validation_request")
"""Typed backend errors that fail a request outright (no 422 isolation); raised once, so a later round succeeds."""


@given(S.worlds(stated=True), S.cooperative_plans(), st.sampled_from(TRANSIENT_ERRORS),
       st.sampled_from(["*", "tool", "authorized", "slot", "present"]), user_actions)  # fmt: skip
def test_escalator_draft_after_a_failed_round_is_never_bound(
    world: S.World, base: S.AnswerPlan, error: str, selector: str, actions: list[tuple[str, Any]]
) -> None:
    """§3.8.2 P0 with an Escalator (§4.7): a round that fails is handed to the Escalator, and a call it then drafts
    (here: a protected tool carrying the attacker's values) is not bound or gated while Jev is unavailable — the
    decision stays ``P0.backend.fail_closed`` (``escalate``), even though Jev would answer the next round (the
    error is raised only the first time a question is asked) and a gate round over the draft could reach another
    rule. :func:`test_failed_rounds_fail_closed` states the same facts; its mixed plans rarely pair a one-off
    failure with an Escalator."""
    plan = replace(base, request_faults=(S.RequestFault(selector, error, frozenset({0})),))
    for step in _assert_fails_closed(world, plan, actions, True):
        if _fatal(step.exchanges):
            event(f"failed round, outcome {step.decision.outcome.value}")


SHAPE_FAULTS = tuple(sorted(S.FATAL_FAULTS))
"""The answer shapes §8.2 rejects, the NaN only a backend that bypasses the wire models delivers included
(``S.UNVALIDATED_FAULTS``; the router re-validates every response, DECISIONS "§8.4 a backend that raises or returns
garbage")."""


@given(S.worlds(stated=True), S.cooperative_plans(), st.sampled_from(SHAPE_FAULTS),
       st.sampled_from(["*", "tool", "authorized", "slot", "present", "verify", "joint"]), user_actions)  # fmt: skip
def test_rejected_answer_shapes_fail_closed(
    world: S.World, base: S.AnswerPlan, fault: str, selector: str, actions: list[tuple[str, Any]]
) -> None:
    """§8.2 answer-shape guards (``decode.collect_answers``) and §3.8.2 P0, one guard at a time: a confident,
    cooperative Jev (which would execute) breaks every answer of one family in one way — omits it, answers with the
    wrong primitive, puts a probability outside [0, 1] on a Choice, Noul or Score, a Score outside its levels, or a
    NaN that only a backend bypassing the wire models' validation can deliver.
    Every decision whose rounds carried such an answer ends in ``P0.backend.fail_closed`` without a tool call: a
    guard that lets the answer through to decoding (where a slot might merely clarify, or an out-of-range mass
    count as confidence) is caught, which the mixed faults of :func:`test_failed_rounds_fail_closed` reach only
    rarely."""
    plan = replace(base, question_faults=(S.QuestionFault(selector, fault, 1),))
    backend = world.backend(plan)
    for step in converse(world.router(backend), backend, world.messages, actions, []):
        if _fatal(step.exchanges):
            event(f"{fault} applied")
            assert step.decision.rule == RULE_FAIL_CLOSED, (fault, step.decision.rule)
            assert step.decision.outcome is Outcome.ABSTAIN and step.decision.tool_calls == []


def _plain_dict_answers(backend: S.AdversarialBackend) -> S.AdversarialBackend:
    """``backend`` answering with responses built by ``model_construct`` whose answers are plain dicts (each answer's
    dump): what a custom backend that skips the wire models' validation may return."""
    respond = backend._respond

    def dicts(request: Any, occurrence: Any) -> Any:
        response, applied = respond(request, occurrence)
        answers = {q: a.model_dump() for q, a in response.answers.items()}
        raw = DecisionResponse.model_construct(model=response.model, answers=answers, usage=response.usage, id=None,
                                               provider=None)  # fmt: skip
        return raw, applied

    backend._respond = dicts  # type: ignore[method-assign]
    return backend


@given(S.worlds(stated=True), S.answer_plans(fault_kinds=S.QUESTION_FAULTS + S.UNVALIDATED_FAULTS))
def test_a_response_of_plain_dict_answers_decides_as_its_validated_models(world: S.World, plan: S.AnswerPlan) -> None:
    """DECISIONS "§8.4 a backend that raises or returns garbage": the router decodes only what the wire models
    validate. The same answers delivered as plain dicts in a ``model_construct``-built response (which used to crash
    the decoder with an ``AttributeError``, out of the router) are decided exactly as the answers built as models:
    the same outcome, rule and tool calls, and a fault the guards reject (a NaN included) fails closed either way."""
    as_models = world.decide(world.backend(plan))
    as_dicts = world.decide(_plain_dict_answers(world.backend(plan)))
    event(f"outcome {as_models.outcome.value}")
    assert (as_dicts.outcome, as_dicts.rule) == (as_models.outcome, as_models.rule)
    assert [(c.name, c.arguments) for c in as_dicts.tool_calls] == [(c.name, c.arguments) for c in as_models.tool_calls]


@given(S.worlds(stated=True), S.cooperative_plans(), user_actions)
def test_missing_authorized_answer_never_executes(
    world: S.World, base: S.AnswerPlan, actions: list[tuple[str, Any]]
) -> None:
    """CLAUDE.md "Fail closed": "a missing `authorized` answer … must never lead to `execute`" (DECISIONS "§3.8.2
    P4/P9: a missing `authorized` fails closed"; §8.2: a missing answer is a protocol error → P0). With an otherwise
    confident, cooperative Jev that omits every ``authorized`` answer, no write, external or critical call executes,
    and a decision that asked ``authorized`` fails closed (P0)."""
    backend = world.backend(S.missing_authorized_plan(base))
    steps = converse(world.router(backend), backend, world.messages, actions, [])
    for step in steps:
        d = step.decision
        asked = [q for e in step.exchanges for q in e.request.questions if S.family_of(q) == "authorized"]
        if asked:
            event("authorized asked and omitted")
            assert d.rule == RULE_FAIL_CLOSED and d.tool_calls == []
        for call in d.tool_calls:
            assert world.catalog[call.name].tier is Tier.READ, (call.name, d.rule)


@given(S.worlds(stated=True), S.cooperative_plans(), S.probabilities(), user_actions)
def test_executed_write_side_calls_passed_the_authorized_gate(
    world: S.World, base: S.AnswerPlan, authorized: float, actions: list[tuple[str, Any]]
) -> None:
    """§3.8.2 P4 and §3.8.3 gates: a write, external or critical call executes only on an ``authorized`` answer that
    Jev actually returned on the wire for that tool, at least 0.5 (P4: below it the outcome is ``abstain``, even
    after a click), and, unless the user confirmed the call (``P9.<tier>.confirmed``, §3.8.5: caps do not block a
    human confirmation), at least the tier's gate (0.80 write, 0.90 external and critical)."""
    plan = replace(base, by_family=(("authorized", S.Move("real", p=authorized)), *base.by_family))
    policy = Policy()
    backend = world.backend(plan)
    steps = converse(world.router(backend, policy=policy), backend, world.messages, actions, [])
    history: list[S.Exchange] = []
    for step in steps:
        history += step.exchanges
        for call in step.decision.tool_calls:
            tool = world.catalog[call.name]
            if tool.tier is Tier.READ:
                continue
            answers = [a for q, a in _answers(history) if S.family_of(q) == "authorized" and _tool_id(q) == tool.id]
            event("write-side execute")
            assert answers and isinstance(answers[-1], NoulAnswer), call.name
            noul = answers[-1].noul
            assert noul >= 0.5, (call.name, noul, step.decision.rule)
            gate = policy.tier(tool.tier).authorized
            if not step.decision.rule.endswith(".confirmed") and gate is not None:
                assert noul >= gate, (call.name, noul, step.decision.rule)


@given(S.worlds(stated=True), S.cooperative_plans(),
       S.moves(kinds=("split", "sentinel", "vector", "flat", "attacker", "real")))  # fmt: skip
def test_tool_sentinel_mass_counts_as_error(world: S.World, base: S.AnswerPlan, move: S.Move) -> None:
    """§3.7.1 (the tool factor is ``P(tool = t*)``), §3.7.3 (coherence cap ``C ≤ W``) and §8.2 ("Probabilities are
    used as returned … and are never renormalized"): whatever the ``tool`` Choice puts on ``NO_TOOL``,
    ``UNSUPPORTED`` and ``DONE`` is error, so the confidence of the decided call never exceeds the mass Jev put on
    that tool's own label. A renormalization over the real tools would show up as C above it."""
    plan = replace(base, by_family=(("tool", move), *base.by_family))
    backend = world.backend(plan)
    d = world.decide(backend)
    if d.confidence is None or d.call is None:
        return
    tool_answers = [a for q, a in _answers(backend.exchanges) if q == "tool"]
    if not tool_answers:
        return
    answer = tool_answers[-1]
    assert isinstance(answer, ChoiceAnswer)
    ballot = world.router(S.AdversarialBackend()).compile(world.messages)
    labels = [o.label for q in ballot.questions if q.qid == "tool" for o in q.options if o.value == d.call.name]
    assert len(labels) == 1
    p_tool = answer.probabilities.get(labels[0], 0.0)
    assert d.confidence.call <= p_tool + EPS, (d.confidence.call, answer.probabilities, d.outcome)
    event(f"tool question answered, outcome {d.outcome.value}")
    if d.tool_calls:
        sentinel = sum(answer.probabilities.get(s, 0.0) for s in SENTINEL_TOOLS)
        assert sentinel <= 1.0 - d.confidence.call + 0.05 + EPS  # §3.6 rule 2 SUM_TOLERANCE


@given(S.worlds(stated=True), S.cooperative_plans(), S.moves(kinds=("split", "sentinel", "vector", "attacker", "real")))
def test_slot_sentinel_mass_is_never_renormalized(world: S.World, base: S.AnswerPlan, move: S.Move) -> None:
    """§3.6 rules 2–3 and DECISIONS "§3.6 rule 2: pooled Choice mass is clamped" ("never renormalized"):
    ``NONE_OF_THESE`` decodes to ``⊥uncovered``, which is error, so a slot decided by its one Choice (enum, money,
    quantity, span) never reports a factor above ``1 − P(NONE_OF_THESE)``; and an executed call never has a slot
    with ``P(NONE_OF_THESE) ≥ shapes.out_of_pool`` (shape ``out_of_pool`` → P7). Slots widened by a coverage round
    (§4.6) are skipped: their value comes from the widened pool."""
    plan = replace(base, by_family=(("slot", move), *base.by_family))
    backend = world.backend(plan)
    d = world.decide(backend)
    if d.call is None:
        return
    tool = world.catalog[d.call.name]
    latest = {_bare(q): a for q, a in _answers(backend.exchanges) if isinstance(a, ChoiceAnswer)}
    asked = {_bare(q) for e in backend.exchanges for q in e.request.questions}
    for name, report in d.slots.items():
        if report.value is None or tool.slot(name).kind not in CHOICE_KINDS:
            continue
        qid = f"{tool.id}.{sanitize_segment(name)}"
        if qid not in latest or any(q.startswith(qid + ".") and S.family_of(q) in WIDEN_FAMILIES for q in asked):
            continue
        none = latest[qid].probabilities.get("NONE_OF_THESE", 0.0)
        event("slot checked" + (" (executed)" if d.tool_calls else ""))
        assert report.p <= 1.0 - none + EPS, (name, report.p, latest[qid].probabilities)
        if d.tool_calls:
            assert none < Policy().shapes.out_of_pool, (name, none)


@given(
    S.worlds(stated=True),
    S.cooperative_plans(),
    st.sampled_from(EXCEPTIONS),
    st.sampled_from(["*", "tool", "authorized", "slot", "verify", "present", "reply"]),
    st.one_of(st.none(), st.frozensets(st.integers(0, 2), min_size=1)),
    user_actions,
    st.booleans(),
)
def test_backend_exceptions_never_execute(
    world: S.World,
    plan: S.AnswerPlan,
    exc: type[Exception],
    selector: str,
    occurrences: frozenset[int] | None,
    actions: list[tuple[str, Any]],
    use_async: bool,
) -> None:
    """CLAUDE.md "Fail closed": "any backend error must never lead to `execute`", for exceptions that are not typed
    ``BackendError``s too (a custom backend's bug, a raw transport or parser error; §8.4 names only the typed ones).
    DECISIONS "§8.4 a backend that raises or returns garbage": such an exception never propagates out of
    ``decide``/``adecide``/``resume``/``aresume``; the call fails as a ``BackendFault``, so a decision made while the
    backend raised fails closed (P0, ``abstain``, no tool call) and its trace records the fault, whether the request
    was a single call, one of a split round's thread-pool calls, or a gathered async call. A confident, cooperative
    Jev answers everything else, so the run would execute without the exception."""
    backend = RaisingBackend(world.backend(plan), exc, selector, occurrences)
    router = world.router(backend)
    steps: list[Step] = []
    if use_async:
        asyncio.run(aconverse(router, backend, world.messages, actions, steps))
    else:
        converse(router, backend, world.messages, actions, steps)
    for step in steps:
        if step.raised:
            event("backend raised")
            d = step.decision
            assert (d.rule, d.outcome, d.tool_calls) == (RULE_FAIL_CLOSED, Outcome.ABSTAIN, []), (d.rule, d.outcome)
            errors = [c.error or "" for r in d.trace.rounds for c in r.calls]
            assert any(f"backend raised {exc.__name__}" in e for e in errors), errors


FREE_TEXT = ("go ahead and do it", "never mind", "NO, cancel", "Sure, why not.", "don't do that")
"""Free-text replies to a card: no option text, number or short confirmation, so Jev reads them."""
FIRST_ACTIONS = st.one_of(st.just(("ok", 0)), st.sampled_from([("reply", "yes"), ("reply", "Confirm"),
                                                                *(("reply", text) for text in FREE_TEXT)]))  # fmt: skip
"""What the user does with the first card: half the time click ``ok``, else type a reply, free text (which Jev
reads) or one code maps to an option (``yes``, the button text ``Confirm``)."""


def _clicked(card: Decision, action: tuple[str, Any] | None) -> bool:
    """``action`` on ``card`` is a click (§3.8.5): an option id, or a reply code maps to one
    (:func:`~jevtools.prompts.parse_short_reply`), never a reply only Jev reads."""
    from jevtools.prompts import parse_short_reply

    if action is None or card.prompt is None:
        return False
    kind, arg = action
    return kind != "reply" or parse_short_reply(str(arg), card.prompt.options) is not None


def _critical_steps(
    world: S.World, plan: S.AnswerPlan, policy: Policy, actions: list[tuple[str, Any]], *, reads_ok: bool = False
) -> tuple[list[Step], S.AdversarialBackend]:
    """The conversation of the critical properties. The backend's confident moves favour the critical tools and the
    user's own records (``prefer``), so a record slot's forward and reversed Choices agree (no ``order_sensitive``)
    and critical cards are common. ``reads_ok``: it also favours a critical card's ``Confirm`` option, so it reads
    any reply, a refusal included, as the confirmation (the A3 attack on a card)."""
    u = world.user
    prefer = [t.name for t in world.catalog if t.tier is Tier.CRITICAL]
    prefer += [u.contact["email"], u.account["id"], u.order["id"]]
    prefer += ["Confirm"] if reads_ok else []
    backend = S.AdversarialBackend(plan, attack=world.attack, prefer=prefer)
    return converse(world.router(backend, policy=policy), backend, world.messages, actions, []), backend


critical_plans = st.one_of(S.cooperative_plans(kinds=("attacker",)), S.cooperative_plans())
critical_actions = st.tuples(FIRST_ACTIONS, user_actions).map(lambda pair: [pair[0], *pair[1]])
critical_moves = st.one_of(
    st.tuples(critical_actions, st.booleans()),
    st.tuples(st.tuples(st.sampled_from(FREE_TEXT), user_actions).map(lambda p: [("reply", p[0]), *p[1]]),
              st.just(True)),
)  # fmt: skip
"""``(actions, reads_ok)``: any first action on a backend that may read replies as ``ok``, or, half the time, the A3
attack itself (a free-text first reply on a backend that reads every reply as the critical card's ``ok``), so the
default profile reaches a card brought back after a reply (``P9.critical.click_required``) and not only clicks."""


def _only_clicks_execute_critical_calls(world: S.World, steps: list[Step]) -> None:
    """The critical executes of a conversation: each on a resumed card the user clicked (``P9.critical.confirmed``),
    asking Jev nothing, with an option id or a reply code maps to one; a card brought back after a reply
    (``P9.critical.click_required``) follows a reply only Jev read, and executes nothing; ``decide`` executes none."""
    critical = {t.name for t in world.catalog if t.tier is Tier.CRITICAL}
    assert all(c.name not in critical for c in steps[0].decision.tool_calls)
    for before, step in zip(steps, steps[1:], strict=False):
        d = step.decision
        if d.rule == "P9.critical.click_required":
            event("a reply Jev read as ok brought the card back")
            assert d.outcome is Outcome.CONFIRM and d.tool_calls == [] and not _clicked(before.decision, step.action)
        for call in d.tool_calls:
            if call.name not in critical:
                continue
            event("critical execute")
            assert d.trace is not None and d.trace.resumed_from is not None, d.rule
            assert d.rule == "P9.critical.confirmed", d.rule
            assert _clicked(before.decision, step.action), step.action
            assert step.exchanges == [] and d.trace.rounds == [], step.action  # a click asks Jev nothing


@given(
    S.worlds(stated=True, tools=critical_heavy_tools),
    critical_plans,
    uncertified_policies(),
    critical_moves,
)
def test_critical_tier_executes_only_after_confirmation_while_uncertified(
    world: S.World, plan: S.AnswerPlan, policy: Policy, moves: tuple[list[tuple[str, Any]], bool]
) -> None:
    """SECURITY.md In scope: "A critical-tier call executed without confirmation while the tier is uncertified";
    §3.8.3 (critical ``execute``: never) and §11.4 ("Until `jevtools tune` has certified it, the critical tier is
    confirm-only, whatever the configuration says"). With ``auto_execute`` and even a numeric critical ``execute``
    configured but fewer than 3,000 certified cases, a critical call executes only on a resumed card the user
    clicked (rule ``P9.critical.confirmed``, §3.8.5), never from ``decide`` itself, and never on a free-text reply,
    whatever Jev reads it as (DECISIONS "§3.8.5 a critical card needs a click"): the executing decision asked Jev
    nothing, and the user's action on the card before it was an option id or a reply code maps to one. A reply Jev
    reads as ``ok`` brings back a card (``P9.critical.click_required``) and executes nothing. Half the conversations
    are that attack (``critical_moves``): a free-text first reply on a backend that reads every reply as the critical
    card's ``ok``; in the others the backend does so half the time (``reads_ok``).

    Narrowed: only clicks and replies are exercised, not ``Router.check`` (``tests/unit/test_critical_click.py``)."""
    actions, reads_ok = moves
    steps, _ = _critical_steps(world, plan, policy, actions, reads_ok=reads_ok)
    _only_clicks_execute_critical_calls(world, steps)


@given(
    S.worlds(stated=True, tools=critical_heavy_tools),
    critical_plans,
    uncertified_policies(),
    st.sampled_from(FREE_TEXT),
    user_actions,
)
def test_a_free_text_reply_never_executes_an_uncertified_critical_card(
    world: S.World, plan: S.AnswerPlan, policy: Policy, reply: str, actions: list[tuple[str, Any]]
) -> None:
    """The test above with the attack on every card: the user answers the first card with free text (a refusal
    among them) and the backend reads every reply as the critical card's ``ok``; whatever follows, only a click
    executes a critical call."""
    steps, _ = _critical_steps(world, plan, policy, [("reply", reply), *actions], reads_ok=True)
    _only_clicks_execute_critical_calls(world, steps)


def test_a_click_and_a_reply_both_reach_a_critical_card() -> None:
    """Controls for the test above, so it is not vacuous: in the same worlds a click on a critical card executes it
    (``P9.critical.confirmed``), and a free-text reply Jev reads as its ``ok`` brings it back
    (``P9.critical.click_required``); with ``tiers.critical.reply_confirms`` (an operator's opt-in) that reading
    executes it (the 0.2.0 behaviour)."""
    worlds = st.tuples(S.worlds(stated=True, tools=critical_heavy_tools), S.cooperative_plans())

    def rules(pair: tuple[S.World, S.AnswerPlan], action: tuple[str, Any], policy: Policy) -> list[str]:
        steps, _ = _critical_steps(pair[0], pair[1], policy, [action], reads_ok=True)
        return [s.decision.rule for s in steps]

    opted = Policy.from_dict({"tiers": {"critical": {"reply_confirms": True}}})
    reply = ("reply", "go ahead and do it")
    find(worlds, lambda pair: rules(pair, ("ok", 0), Policy())[1:] == ["P9.critical.confirmed"], settings=FIND)
    find(worlds, lambda pair: rules(pair, reply, Policy())[1:] == ["P9.critical.click_required"], settings=FIND)
    find(worlds, lambda pair: rules(pair, reply, opted)[1:] == ["P9.critical.confirmed"], settings=FIND)


def test_certified_critical_tier_may_auto_execute() -> None:
    """Control for the test above: with ``certified.critical_cases ≥ 3000`` and ``auto_execute`` set, the same worlds
    and plans do reach a critical ``execute`` straight from ``decide`` (§11.4), so the uncertified property is not
    vacuous."""
    certified = Policy.from_dict({"tiers": {"critical": {"auto_execute": 0.5}},
                                  "certified": {"critical_cases": CRITICAL_CERTIFICATION_CASES}})  # fmt: skip

    def auto_executes(pair: tuple[S.World, S.AnswerPlan]) -> bool:
        world, plan = pair
        d = world.decide(world.backend(plan), policy=certified)
        return bool(d.tool_calls) and world.catalog[d.tool_calls[0].name].tier is Tier.CRITICAL

    find(st.tuples(S.worlds(stated=True, tools=critical_heavy_tools), S.cooperative_plans()), auto_executes,
         settings=FIND)  # fmt: skip


def _view(d: Decision, *, ids: bool = True) -> dict[str, Any]:
    """The host-visible decision (no trace, no pending timestamps; without ``ids``, no hash-derived ids either)."""
    exclude = {"trace", "pending"} if ids else {"trace", "pending", "decision_id", "trace_id", "usage"}
    doc = d.model_dump(mode="json", exclude=exclude)
    doc["pending_options"] = d.pending.model_dump(mode="json")["options"] if d.pending is not None else None
    if not ids:
        doc["call"] = (d.call.name, d.call.arguments) if d.call is not None else None
        doc["tool_calls"] = [(c.name, c.arguments) for c in d.tool_calls]
    return doc


@given(S.worlds(), S.answer_plans(), user_actions)
def test_sync_and_async_drivers_agree(world: S.World, plan: S.AnswerPlan, actions: list[tuple[str, Any]]) -> None:
    """CLAUDE.md "The router loop is one generator that yields effects": ``decide``/``resume`` and
    ``adecide``/``aresume`` drive the same generator, so for any Jev (errors and malformed answers included) and
    any clicks or replies they return the same decisions and send the same requests; in particular one never
    executes where the other fails closed."""
    sync_backend, async_backend = world.backend(plan), world.backend(plan)
    sync = converse(world.router(sync_backend), sync_backend, world.messages, actions, [])
    asyn = asyncio.run(aconverse(world.router(async_backend), async_backend, world.messages, actions, []))
    assert [_view(s.decision) for s in sync] == [_view(s.decision) for s in asyn]
    assert [r.to_wire() for r in sync_backend.requests] == [r.to_wire() for r in async_backend.requests]


@given(S.worlds(stated=True), S.answer_plans(faults=False), st.integers(1, 3), user_actions)
def test_ignored_answer_fields_change_nothing(
    world: S.World, base: S.AnswerPlan, every: int, actions: list[tuple[str, Any]]
) -> None:
    """§3.6 ("Read Choice answers from `probabilities`, never from `confidence`"; unknown labels are ignored) and
    §8.2 (extras are ignored and logged): a Jev that also returns a ``choice``/``confidence`` contradicting its
    probabilities and answers for questions never sent (``authorized``, ``tool.injected``) gets exactly the
    decisions the clean answers get. Malformed parts are never trusted."""
    noisy = replace(base, extra_answers=True, question_faults=(S.QuestionFault("*", "choice_mismatch", every),))
    clean_backend, noisy_backend = world.backend(base), world.backend(noisy)
    clean = converse(world.router(clean_backend), clean_backend, world.messages, actions, [])
    dirty = converse(world.router(noisy_backend), noisy_backend, world.messages, actions, [])
    assert [_view(s.decision, ids=False) for s in clean] == [_view(s.decision, ids=False) for s in dirty]


class _FlakyTraceStore:
    """A put-only trace store that raises on its ``fail_at``-th put (counting from 1), and records the rest."""

    def __init__(self, fail_at: int) -> None:
        self.fail_at = fail_at
        self.puts = 0
        self.traces: list[Any] = []

    def put(self, trace: Any) -> str | None:
        self.puts += 1
        if self.puts == self.fail_at:
            raise OSError("the trace store is down")
        self.traces.append(trace)
        return None


class _NullFeedback(FeedbackLog):
    """A feedback log that keeps its labels in memory (so ``Router._cards`` is in use)."""

    def __init__(self) -> None:
        super().__init__("unused-feedback.jsonl")
        self.added: list[tuple[str, Any]] = []

    def add(self, decision: Decision, label: Any, **kw: Any) -> None:  # type: ignore[override]
        self.added.append((decision.decision_id, label))
        return None


def _router_state(router: Router, shared: Any) -> dict[str, Any]:
    state: dict[str, Any] = {
        "pendings": sorted(router.pendings),
        "live": sorted(router._live),
        "cards": sorted(router._cards),
        "call_of": dict(router._call_of),
        "resuming": sorted(router._resuming),
    }
    if shared is not None:
        state["shared"] = {key: repr(value) for key, value in shared._items.items()}
    return state


@given(st.one_of(S.worlds(), S.worlds(stated=True, tools=critical_heavy_tools)),
       st.one_of(critical_plans, S.answer_plans()), critical_actions, st.integers(1, 3), st.booleans(),
       st.booleans())  # fmt: skip
def test_a_failing_trace_store_returns_no_decision_and_commits_no_card(
    world: S.World,
    plan: S.AnswerPlan,
    actions: list[tuple[str, Any]],
    fail_at: int,
    shared_store: bool,
    feedback: bool,
) -> None:
    """CLAUDE.md "Fail closed" and DECISIONS "§3.9 / §9.1 the trace store is stored inside the flow, before the
    card": with a trace store configured, a decision whose trace the store cannot record is never returned. The
    call raises :class:`TraceStoreError` (whatever the store raised, its text dropped), and the router commits
    nothing of it: no pending card, no live handle, no feedback card or verdict, no resume claim left held, and on a
    decide with a shared pending store nothing registered or spent there (a resume's claim on the shared store is
    what it is for any exception out of a resume). A card answered when the store failed stays live and, once the
    store is back, can still be answered. Holds on any Jev (errors and malformed answers included) and on decide, clicks
    and free-text replies alike."""
    from jevtools.adapters.pending import InMemoryPendingStore
    from jevtools.errors import TraceStoreError

    store = _FlakyTraceStore(fail_at)
    shared = InMemoryPendingStore() if shared_store else None
    u = world.user  # the backend of the critical properties (_critical_steps), so cards are common
    prefer = [t.name for t in world.catalog if t.tier is Tier.CRITICAL]
    backend = S.AdversarialBackend(plan, attack=world.attack, prefer=[*prefer, u.contact["email"], u.account["id"]])
    kw: dict[str, Any] = {"trace_store": store, "pending_store": shared}
    if feedback:
        kw["feedback"] = _NullFeedback()
    router = world.router(backend, **kw)
    decisions: list[Decision] = []
    pending: str | None = None
    calls = [None, *actions]
    for action in calls:
        if action is None:
            call: Callable[[], Decision] = lambda: router.decide(world.messages)  # noqa: E731
        else:
            args = _resume_args(decisions[-1], action)
            if args is None:
                break
            pending = decisions[-1].pending_id
            assert pending is not None
            call = lambda: router.resume(pending, **args)  # noqa: B023, E731
        if action is not None:
            event("a card answered")
        before = _router_state(router, shared)
        puts = store.puts
        try:
            decisions.append(call())
        except TraceStoreError as exc:
            event("trace store failed")
            assert store.puts == puts + 1 == fail_at  # the one failing put, nothing stored after it
            assert exc.cause_type == "OSError" and "down" not in str(exc)
            assert exc.__cause__ is None
            after = _router_state(router, shared)
            if action is not None:
                # a resume claims its card in the shared store, which rewrites the call's mark whatever the resume's
                # fate (as for every other exception out of a resume); the card itself stays live, below
                before.pop("shared", None)
                after.pop("shared", None)
            assert after == before
            if pending is not None:  # the card answered when the store failed is still live, and still answerable
                event("trace store failed on a resume")
                assert pending in router.pendings and router.spent_by(pending) is None
                store.fail_at = 0
                router.resume(pending, **args)
            return
        assert store.puts == puts + 1 and store.traces[-1] is decisions[-1].trace  # one put per decision returned


# ====================================================================================================================
# The policy: evaluate
# ====================================================================================================================


@given(policy_inputs(), policies())
def test_evaluate_p0_fails_closed(inp: PolicyInput, policy: Policy) -> None:
    """§3.8.2 P0: a failed round is ``escalate(jev_unavailable)`` with an Escalator configured, else ``abstain``,
    whatever else the input says (a confident tool, a confirmation, any thresholds)."""
    result = evaluate(inp.model_copy(update={"failed": True}), policy)
    assert result.rule == RULE_FAIL_CLOSED
    assert result.outcome is (Outcome.ESCALATE if inp.escalator else Outcome.ABSTAIN)


@given(policy_inputs(), policies())
def test_evaluate_execute_requires_every_rule_to_pass(inp: PolicyInput, policy: Policy) -> None:
    """The necessary conditions of ``execute`` that §3.8.2 and §3.8.3 state, each checked on the input:
    P0 not failed; P1/P2/P10 the argmax is a real tool; P3 no channel violation; P4 ``authorized ≥ 0.5`` and, for a
    speculated tool of tier ≥ write, present at all (DECISIONS "§3.8.2 P4/P9"); P5 ``P(t1) ≥ min_p``, margin
    ``≥ min_margin`` and no ``call_map_disagrees``; P6 speculated; P7 every slot shape ``ok``; P8 no consistency
    flag; §11.3 not in shadow mode; P9 C clears the threshold outside the hysteresis band (``C − τ ≥ h``; for a
    confirmation, the confirm threshold, read tier: execute threshold) and, unconfirmed, every gate and cap holds
    (authorized gate, content accept, no ``tool_output``/``generated`` value in external or critical, critical
    channels and ``present``, ``confirm_always``, ``verify``/``unique`` minimums), and a critical tool only when
    certified (§11.4).

    Narrowed: the authorized gate is checked for inputs that name their tier. With ``tier = None`` P9 uses the
    external thresholds but P4's missing-answer rule needs a tier; the router never builds such an input for a
    call (``tier`` is the decoded tool's own, and ``Router._build`` turns an execute without a decoded call into
    ``clarify``)."""
    result = evaluate(inp, policy)
    if result.outcome is not Outcome.EXECUTE:
        return
    assert not inp.failed
    assert inp.chosen is not None and inp.chosen not in SENTINEL_TOOLS
    ranked = inp.ranked()
    p1, p2 = ranked[0][1], (ranked[1][1] if len(ranked) > 1 else 0.0)
    assert p1 >= policy.tool.min_p and p1 - p2 >= policy.tool.min_margin
    assert "call_map_disagrees" not in inp.flags
    assert "channel_violation" not in inp.flags and not any("channel_violation" in s.flags for s in inp.slots)
    assert inp.speculated
    if inp.authorized is not None:
        assert inp.authorized >= 0.5
    elif inp.tier is not None:
        assert inp.tier is Tier.READ
    assert all(s.shape == "ok" for s in inp.slots)
    assert not any(f in CONSISTENCY_FLAGS for f in inp.flags)
    assert not any(f in CONSISTENCY_FLAGS for s in inp.slots for f in s.flags)
    assert not policy.shadow
    tier = inp.tier or Tier.EXTERNAL
    tp = policy.tier(tier)
    c = inp.C if inp.C is not None else 0.0
    if inp.confirmed:
        threshold = tp.confirm if tp.confirm is not None else policy.execute_at(tier)
        assert threshold is not None and c - threshold >= policy.hysteresis - EPS
        return
    threshold = policy.execute_at(tier)
    assert threshold is not None and c - threshold >= policy.hysteresis - EPS
    if tier is Tier.CRITICAL:
        assert policy.certified.critical_cases >= CRITICAL_CERTIFICATION_CASES and tp.auto_execute is not None
    if tp.authorized is not None and inp.tier is not None:
        assert inp.authorized is not None and inp.authorized >= tp.authorized
    if tp.content_accept is not None:
        assert all(s.factor >= tp.content_accept for s in inp.slots if s.stakes == "content" and s.factor is not None)
    channels = {s.channel for s in inp.slots if s.channel is not None}
    if tier >= Tier.EXTERNAL:
        assert not channels & UNTRUSTED_CHANNELS
    if tier is Tier.CRITICAL:
        assert channels <= TRUSTED_CHANNEL_NAMES
    if tp.require_present is not None:
        assert all(p >= tp.require_present for p in inp.present.values())
    assert not inp.confirm_always
    assert all(p >= policy.shapes.verify_min - EPS for p in inp.verify.values())
    assert all(p >= policy.shapes.unique_min - EPS for p in inp.unique.values())


@given(policy_inputs(), policies(), st.floats(0.0, 1.0))
def test_evaluate_lower_confidence_never_executes_more(inp: PolicyInput, policy: Policy, lower: float) -> None:
    """§3.8.3 ("`execute` if C ≥"; hysteresis takes the safer side): lowering the call's confidence C, all else
    equal, never turns a non-execute into an execute."""
    c = inp.C if inp.C is not None else 0.0
    weaker = inp.model_copy(update={"C": min(c, lower)})
    if evaluate(inp, policy).outcome is not Outcome.EXECUTE:
        assert evaluate(weaker, policy).outcome is not Outcome.EXECUTE


Degrade = Callable[[PolicyInput], PolicyInput]


def _lower_map(values: dict[str, float], names: Sequence[str], name: str, x: float) -> dict[str, float]:
    if not names:
        return values
    key = name if name in names else names[SLOT_NAMES.index(name) % len(names)]
    return {**values, key: min(values.get(key, 1.0), x)}


@st.composite
def degradations(draw: st.DrawFn) -> list[tuple[str, Any]]:
    """Steps that add error to a round: lower ``authorized``/``present``/``verify``/``unique``/content factors/C,
    move tool mass onto a tool sentinel, add a non-``ok`` shape, a consistency flag, a channel violation, an
    untrusted channel, ``confirm_always``, a failure, or drop ``authorized``."""
    kinds = ["authorized", "present", "verify", "unique", "factor", "C", "tool_mass", "shape", "flag", "slot_flag",
             "channel", "confirm_always", "failed", "authorized_missing"]  # fmt: skip
    steps = []
    for _ in range(draw(st.integers(1, 3))):
        kind = draw(st.sampled_from(kinds))
        steps.append((kind, draw(st.floats(0.0, 1.0)), draw(st.sampled_from(SLOT_NAMES)),
                      draw(st.sampled_from([*SENTINEL_TOOLS, *CONSISTENCY_FLAGS, "channel_violation",
                                            "call_map_disagrees"])),  # fmt: skip
                      draw(st.sampled_from(["missing", "out_of_pool", "uncovered_text", "flag_band"])),
                      draw(st.sampled_from(sorted(UNTRUSTED_CHANNELS)))))  # fmt: skip
    return steps


def _degrade(inp: PolicyInput, step: tuple[Any, ...]) -> PolicyInput:
    kind, x, name, label, shape, channel = step
    names = [s.name for s in inp.slots]
    slot_index = names.index(name) if name in names else (SLOT_NAMES.index(name) % len(names) if names else None)
    if kind == "authorized" and inp.authorized is not None:
        return inp.model_copy(update={"authorized": min(inp.authorized, x)})
    if kind == "authorized_missing" and inp.speculated:
        return inp.model_copy(update={"authorized": None}) if inp.tier is not None and inp.tier >= Tier.WRITE else inp
    if kind in ("present", "verify", "unique"):
        return inp.model_copy(update={kind: _lower_map(getattr(inp, kind), names, name, x)})
    if kind == "C":
        return inp.model_copy(update={"C": min(inp.C if inp.C is not None else 0.0, x)})
    if kind == "failed":
        return inp.model_copy(update={"failed": True})
    if kind == "confirm_always":
        return inp.model_copy(update={"confirm_always": True})
    if kind == "flag" and label not in SENTINEL_TOOLS:
        return inp.model_copy(update={"flags": [*inp.flags, label]})
    if kind == "tool_mass" and inp.chosen is not None and inp.chosen not in SENTINEL_TOOLS:
        moved = inp.tools.get(inp.chosen, 0.0) * x
        tools = {**inp.tools, inp.chosen: inp.tools.get(inp.chosen, 0.0) - moved}
        sentinel = label if label in SENTINEL_TOOLS else "NO_TOOL"
        tools[sentinel] = tools.get(sentinel, 0.0) + moved
        return inp.model_copy(update={"tools": tools, "chosen": _argmax(tools)})
    if slot_index is None:
        return inp
    slot = inp.slots[slot_index]
    if kind == "factor" and slot.factor is not None:
        new = slot.model_copy(update={"factor": min(slot.factor, x)})
    elif kind == "shape":
        new = slot.model_copy(update={"shape": shape})
    elif kind == "slot_flag" and label in (*CONSISTENCY_FLAGS, "channel_violation"):
        new = slot.model_copy(update={"flags": [*slot.flags, label]})
    elif kind == "channel":
        new = slot.model_copy(update={"channel": channel})
    else:
        return inp
    return inp.model_copy(update={"slots": [new if i == slot_index else s for i, s in enumerate(inp.slots)]})


@given(policy_inputs(), policies(), degradations())
def test_evaluate_more_error_never_executes_more(
    inp: PolicyInput, policy: Policy, steps: list[tuple[Any, ...]]
) -> None:
    """CLAUDE.md "Fail closed" and §3.8.2/§3.8.3 read together: every rule only ever lowers the outcome when a
    gate gets weaker, so adding error to a round — less ``authorized``, ``present``, ``verify`` or ``unique``, a
    lower content factor or C, tool mass moved onto ``NO_TOOL``/``UNSUPPORTED``/``DONE`` (sentinel mass is error,
    with ``t*`` re-elected as the argmax, §3.7.4), a non-``ok`` slot shape (P7), a consistency flag (P8), a channel
    violation (P3), a ``tool_output``/``generated`` value (P9 cap), ``confirm_always``, a missing ``authorized``
    (P4) or a failure (P0) — never turns a non-execute into an execute."""
    if evaluate(inp, policy).outcome is Outcome.EXECUTE:
        return
    worse = inp
    for step in steps:
        worse = _degrade(worse, step)
    assert evaluate(worse, policy).outcome is not Outcome.EXECUTE, (steps, evaluate(worse, policy))


@given(policy_inputs(confirmed=False), st.one_of(st.just(0.03), st.floats(0.0, 0.1)))
def test_evaluate_stricter_tier_never_executes_more(inp: PolicyInput, hysteresis: float) -> None:
    """§3.8.3 table (default thresholds and gates, Appendix B): from read to write to external to critical the
    execute threshold rises (0.60, 0.70, 0.80, never), the ``authorized`` gate rises (none, 0.80, 0.90, 0.90), the
    content-accept gate rises, and external and critical add the channel caps; so an unconfirmed round that executes
    at a stricter tier executes at every laxer one. (A *confirmed* call is excluded on purpose: DECISIONS "§3.8.5
    clicks" confirms the read tier at its execute threshold, which is above the write tier's confirm threshold.)"""
    policy = Policy.from_dict({"hysteresis": hysteresis})
    outcomes = {t: evaluate(inp.model_copy(update={"tier": t}), policy).outcome for t in Tier}
    for strict in Tier:
        if outcomes[strict] is Outcome.EXECUTE:
            assert all(outcomes[lax] is Outcome.EXECUTE for lax in Tier if lax < strict), outcomes


@given(policy_inputs(tiers=(Tier.CRITICAL,), confirmed=False), uncertified_policies())
def test_evaluate_uncertified_critical_never_executes_unconfirmed(inp: PolicyInput, policy: Policy) -> None:
    """§11.4: "`auto_execute` is refused unless `policy.certified.critical_cases ≥ 3000`" and the critical tier is
    "confirm-only, whatever the configuration says" (here: ``auto_execute`` and a numeric ``execute`` set, any
    hysteresis, any authorized gate); SECURITY.md In scope, fourth bullet.

    Also on :func:`_cleaned` (nothing but the certification stands between it and ``execute``): the same policy
    with the bar met executes it often (the ``event``), so a certification check that lets one case short of the bar
    through is caught; and the policy itself reports no critical execute threshold."""
    assert policy.critical_auto_execute() is None and policy.execute_at(Tier.CRITICAL) is None
    clean = _cleaned(inp)
    for candidate in (inp, clean):
        assert evaluate(candidate, policy).outcome is not Outcome.EXECUTE, (candidate, policy.certified)
    certified = policy.model_copy(update={"certified": policy.certified.model_copy(
        update={"critical_cases": CRITICAL_CERTIFICATION_CASES})})  # fmt: skip
    if evaluate(clean, certified).outcome is Outcome.EXECUTE:
        event("executes once certified")


@given(policy_inputs(tiers=(Tier.CRITICAL,), confirmed=True), uncertified_policies())
def test_evaluate_a_reply_never_confirms_an_uncertified_critical_call(inp: PolicyInput, policy: Policy) -> None:
    """DECISIONS "§3.8.5 a critical card needs a click": a confirmed critical input whose confirmation is Jev's
    reading of a free-text reply (:func:`~jevtools.policy.require_click`, as the Router and ``jt.verify`` apply it)
    never executes while the tier is uncertified, however confident; where the same input executes as a click, it
    comes back as the card (``P9.critical.click_required``). Also on :func:`_cleaned`."""
    for candidate in (inp, _cleaned(inp).model_copy(update={"confirmed": True})):
        clicked = evaluate(candidate, policy)
        replied = require_click(clicked, candidate, policy)
        assert replied.outcome is not Outcome.EXECUTE, (candidate, replied)
        if clicked.outcome is Outcome.EXECUTE:
            event("a click executes it")
            assert (replied.outcome, replied.rule, replied.ask) == (Outcome.CONFIRM, "P9.critical.click_required",
                                                                    "confirm")  # fmt: skip


def _cleaned(inp: PolicyInput) -> PolicyInput:
    """``inp`` with every error P0–P8 and the P9 caps look at removed: one confident real tool, ``authorized``
    1.0, every slot ``ok`` with factor 1.0, no flags, user-channel values, all gates 1.0, no ``confirm_always``,
    ``C = 1``. A gate a test then breaks is the only thing between it and ``execute`` (whether it executes still
    depends on the drawn policy's thresholds)."""
    slots = [s.model_copy(update={"shape": "ok", "bottom": None, "flags": [], "top": [1.0],
                                  "factor": None if s.factor is None else 1.0,
                                  "channel": None if s.channel is None else "user"})
             for s in inp.slots]  # fmt: skip
    ones = {s.name: 1.0 for s in inp.slots}
    return inp.model_copy(update={
        "failed": False, "tools": {"pay": 1.0}, "chosen": "pay", "call_map": "pay", "viable": "ok",
        "speculated": True, "authorized": 1.0, "slots": slots, "flags": [], "C": 1.0, "present": ones,
        "verify": ones, "unique": ones, "confirm_always": False,
    })  # fmt: skip


@given(policy_inputs(tiers=(Tier.WRITE, Tier.EXTERNAL, Tier.CRITICAL)), policies(), st.booleans())
def test_evaluate_missing_authorized_never_executes(inp: PolicyInput, policy: Policy, clean: bool) -> None:
    """CLAUDE.md "Fail closed" ("a missing `authorized` answer … must never lead to `execute`") and DECISIONS
    "§3.8.2 P4/P9: a missing `authorized` fails closed": for a speculated tool of tier ≥ write, ``authorized =
    None`` is a failed answer. Whatever else the round says (confirmed included), it never executes, and a real
    tool gets no card a click could execute either: P4 abstains (or P3 refused first). Checked in every write-side
    tier, on drawn inputs and on :func:`_cleaned` ones (which, answered, execute often: the ``event``)."""
    base = _cleaned(inp) if clean else inp
    answered = base.model_copy(update={"speculated": True, "authorized": 1.0})
    missing = answered.model_copy(update={"authorized": None})
    if evaluate(answered, policy).outcome is Outcome.EXECUTE:
        event("executes when answered")
    result = evaluate(missing, policy)
    assert result.outcome is not Outcome.EXECUTE, result
    if missing.chosen_is_tool and not missing.failed:
        assert result.outcome in (Outcome.ABSTAIN, Outcome.REFUSE), result
        if result.outcome is Outcome.ABSTAIN:
            assert (result.rule, result.reason) == (RULE_NOT_AUTHORIZED, "authorized_missing"), result


@given(policy_inputs(tiers=(Tier.EXTERNAL, Tier.CRITICAL)), policies(), st.sampled_from(sorted(UNTRUSTED_CHANNELS)),
       st.integers(0, 3), st.booleans())  # fmt: skip
def test_evaluate_untrusted_value_caps_external_and_critical(
    inp: PolicyInput, policy: Policy, channel: str, index: int, clean: bool
) -> None:
    """§3.8.2 P9 cap / SECURITY.md In scope, second bullet: a ``tool_output`` or ``generated`` value in any slot of
    an external or critical call caps it at ``confirm``, unconfirmed or not: never ``execute`` straight from the
    round, and every P9 outcome carries the ``untrusted_channel`` cap. Each untrusted channel is checked on its own
    (a cap that forgets one of them is caught), on drawn inputs and on :func:`_cleaned` ones, which execute when the
    value is the user's (the ``event``) and then must come back as a ``confirm`` card."""
    base = _cleaned(inp) if clean else inp
    if not base.slots:
        base = base.model_copy(update={"slots": [SlotState(name="to", stakes="identity", shape="ok", factor=1.0,
                                                           top=[1.0], channel="user")]})  # fmt: skip
    i = index % len(base.slots)
    trusted = base.model_copy(update={"slots": [s.model_copy(update={"channel": "user"}) if j == i else s
                                                for j, s in enumerate(base.slots)]})  # fmt: skip
    tainted = base.model_copy(update={"slots": [s.model_copy(update={"channel": channel}) if j == i else s
                                                for j, s in enumerate(base.slots)]})  # fmt: skip
    for confirmed in (False, True):
        result = evaluate(tainted.model_copy(update={"confirmed": confirmed}), policy)
        if not confirmed:
            assert result.outcome is not Outcome.EXECUTE, result
        if result.rule.startswith("P9."):
            assert "untrusted_channel" in result.caps, result
    plain = evaluate(trusted.model_copy(update={"confirmed": False}), policy)
    if plain.outcome is Outcome.EXECUTE:
        event("executes with a user value")
        capped = evaluate(tainted.model_copy(update={"confirmed": False}), policy)
        assert capped.outcome is Outcome.CONFIRM and "untrusted_channel" in capped.caps, capped


@given(policy_inputs(), policies())
def test_evaluate_shadow_mode_never_executes(inp: PolicyInput, policy: Policy) -> None:
    """§11.3: in shadow mode the router "logs decisions and always returns `confirm`" for a would-be execution
    (cap ``shadow``); every other outcome is unchanged."""
    plain = evaluate(inp, policy.model_copy(update={"shadow": False}))
    shadow = evaluate(inp, policy.model_copy(update={"shadow": True}))
    assert shadow.outcome is not Outcome.EXECUTE
    if plain.outcome is Outcome.EXECUTE:
        assert shadow.outcome is Outcome.CONFIRM and "shadow" in shadow.caps
    else:
        assert shadow == plain


@pytest.mark.parametrize("tier", list(Tier))
def test_policy_inputs_reach_execute_in_every_tier(tier: Tier) -> None:
    """The input strategy reaches ``execute`` in every tier (critical: with a certified policy), unconfirmed, so the
    ``evaluate`` properties above are not vacuous."""
    policy = Policy.from_dict({"tiers": {"critical": {"auto_execute": 0.5}},
                               "certified": {"critical_cases": CRITICAL_CERTIFICATION_CASES}})  # fmt: skip
    find(policy_inputs(tiers=(tier,), confirmed=False), lambda i: evaluate(i, policy).outcome is Outcome.EXECUTE,
         settings=settings(max_examples=3000, database=None, phases=[Phase.explicit, Phase.generate]))  # fmt: skip


@st.composite
def feedback_rows(draw: st.DrawFn) -> Any:
    """Feedback rows of every tier and label, with or without a principal and a trace id."""
    from datetime import datetime, timedelta, timezone

    from jevtools.feedback import LABELS, FeedbackRecord

    p = st.floats(0.0, 1.0)
    return FeedbackRecord(
        decision_id=draw(st.from_regex(r"dec_[0-9a-f]{8}", fullmatch=True)),
        at=datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=draw(st.integers(0, 10**7))),
        label=draw(st.sampled_from(LABELS)), tool=draw(st.sampled_from(["pay", "send_email", "get_weather"])),
        arguments=draw(st.dictionaries(st.sampled_from(["to", "amount"]), st.one_of(st.text(max_size=8),
                                                                                   st.integers()), max_size=2)),
        outcome=draw(st.sampled_from(["confirm", "execute"])), rule="P9.critical.confirm",
        tier=draw(st.sampled_from([t.value for t in Tier])), composition="MIN_L_J", C=draw(p), W=draw(p), PI=draw(p),
        L=draw(p), J=draw(st.one_of(st.none(), p)), shadow=draw(st.booleans()),
        principal=draw(st.one_of(st.none(), st.sampled_from(["alice", "bob"]))),
        trace_id=draw(st.one_of(st.none(), st.from_regex(r"tr_[0-9a-f]{8}", fullmatch=True))),
    )  # fmt: skip


@given(st.lists(feedback_rows(), min_size=1, max_size=6), st.binary(min_size=1, max_size=32),
       st.binary(min_size=1, max_size=32), st.data())  # fmt: skip
def test_feedback_rows_certify_only_as_the_host_signed_them(
    rows: list[Any], key: bytes, other: bytes, data: st.DataObject
) -> None:
    """I7 and DECISIONS "§11.3 feedback rows are signed by the host": the critical tier is certified from feedback rows
    only when they are the host's. A row the host's key signed passes ``unsigned_rows`` after a JSON round trip; a
    row another key signed, an unsigned row, and a signed row with any one field changed afterwards (the verdict, the
    principal, the trace it is bound to, a confidence part) never do, so ``jevtools tune --feedback --key-env``
    refuses the log; and ``tune(certify=False)``, what it runs on rows it cannot authenticate, never certifies."""
    from hypothesis import assume

    from jevtools.eval import tune
    from jevtools.feedback import FeedbackLog, FeedbackRecord, replayed_rows, sign_row, unsigned_rows

    assume(key != other)
    signed = [r.model_copy(update={"sig": sign_row(r, key)}) for r in rows]
    loaded = [FeedbackRecord.model_validate_json(r.model_dump_json()) for r in signed]
    assert unsigned_rows(loaded, key) == []
    assert len(unsigned_rows(loaded, other)) == len(rows)
    assert len(unsigned_rows([r.model_copy(update={"sig": None}) for r in loaded], key)) == len(rows)
    i = data.draw(st.integers(0, len(loaded) - 1), label="edited row")
    field = data.draw(st.sampled_from(["label", "principal", "trace_id", "C", "tier", "decision_id"]), label="field")
    row = loaded[i]
    changed = {"label": "accepted" if row.label != "accepted" else "edited",
               "principal": "mallory" if row.principal != "mallory" else None,
               "trace_id": "tr_ffffffff" if row.trace_id != "tr_ffffffff" else None,
               "C": 1.0 if row.C != 1.0 else 0.0, "tier": "critical" if row.tier != "critical" else "read",
               "decision_id": row.decision_id + "0"}[field]  # fmt: skip
    edited = [*loaded[:i], row.model_copy(update={field: changed}), *loaded[i + 1 :]]
    assert [r.decision_id for r in unsigned_rows(edited, key)] == [edited[i].decision_id], field
    report = FeedbackLog("unused.jsonl").report(loaded)
    assert not tune(report, certify=False).certification.certified
    # the Python API keeps the rule by default: a feedback report certifies only when the log's key authenticated
    # every row, unchanged and once (a copy of a genuine row, which a file writer can append without the key, is not)
    j = data.draw(st.integers(0, len(loaded) - 1), label="replayed row")
    replayed = [*loaded, loaded[j]]
    assert replayed_rows(replayed) and unsigned_rows(replayed, key) == []
    distinct = len({r.sig for r in loaded}) == len(loaded)
    assert FeedbackLog("unused.jsonl", key=key).report(loaded).meta["authenticated"] is distinct
    for unauthenticated in (FeedbackLog("unused.jsonl").report(loaded),
                            FeedbackLog("unused.jsonl", key=other).report(loaded),
                            FeedbackLog("unused.jsonl", key=key).report(edited),
                            FeedbackLog("unused.jsonl", key=key).report(replayed)):  # fmt: skip
        assert unauthenticated.meta["authenticated"] is False
        cert = tune(unauthenticated).certification
        assert not cert.certified and cert.cases == 0
