"""Property tests for "bind, don't write" (docs/SPEC.md §1 I1, §3.4, §3.6; SECURITY.md "In scope", first bullet) and
for the resolution trace that warrants it (§3.9).

I1: every argument value of a call is ``normalize(candidate.value)`` for an elected candidate, a default or derived
value computed by code from bound values and context, or a user click. "No other value can be emitted." The tests
check this on the public outputs of ``Router.decide`` / ``adecide`` / ``resume``, ``Agent.run`` and
``jt.verify``, whatever the adversarial backend (tests/property/strategies.py) answers.

**The oracle.** A call's argument is *admissible* when the decision's trace (and, for a click, the trace of the card
that was clicked) recorded it as offered for that tool and slot: a Choice option, a Score level, an accept/verify
Noul's candidate, a flag's true/false, a sentinel's default, or the slot's schema default. A late-bound option
(template, ``obs:<step>`` handle, ``derive``, ``default_from``; §3.6 rule 5, kinds/late.py) is admissible when the
value is that template with every placeholder filled by data the context holds (registry rows, the profile, an
observation's full text). A click binds the value a card option carried (``Pending.options``), and a passthrough
slot the user's reply (§4.7). Lists and records are admissible element by element (mention/item families, record
leaves). The Ballots the oracle reads are tied to the wire: each recorded request must be one the backend
received, so an "offered" value is one Jev actually saw.

No I1 violation was found: every executed or carded value was offered. Bugs found in the trace/verify pair, fixed since
(the tests stay, no longer xfail): ``verify(trace, catalog=…)`` never returned on a trace that decoded an ordinal
(Score) slot; ``verify`` raised ``JevProtocolError`` on a P0 trace whose stored response lacks answers; the trace of a
click on a card's ``open`` option ("Change…") failed the policy replay; the trace of a free-text reply read as a menu
pick, and of a decision whose 422 isolation dropped a bound slot's family, failed ``redecode``; on a click trace, a non-
factor binding's ``p`` could be changed unnoticed. Found by review since and covered here: a binding relabelled the
user's (channel and policy input made consistent) and a reply pick rewritten to a value no option offered passed.

Mutation testing (one safety check disabled at a time in decode.py, router.py, plan.py, candidates.py and trace.py)
added the checks at the enforcement sites themselves: the Escalator's drafts are never *offered* for a guarded slot
(whether or not the adversary elects them), ``late_bind`` never binds a value outside the slot's pool, a template
never emits its placeholder, a draft after a backend failure is not bound, and verify catches a forged clicked value,
a forged confirm-card argument and a laundered late-bound value. Fixed since (no longer xfail): verify failed the
honest trace of an escalated decision, and passed a late-bound observation text relabelled the user's when the slot's
first accept rung was the user's own clause; a third review found a value labelled as a late-bound offer its answers
did not elect skipped the comparison (:func:`test_claiming_late_does_not_hide_a_rewritten_value`).
"""

from __future__ import annotations

import asyncio
import json
import re
import signal
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from typing import Any

import pytest
from hypothesis import assume, event, given, settings
from hypothesis import strategies as st

from jevtools.backends.errors import JevValidationError
from jevtools.ballot import Ballot
from jevtools.candidates import Channel, value_key
from jevtools.canonical import canonical_str, sha256_of
from jevtools.context import Context
from jevtools.decision import Decision, ToolCall, idempotency_key
from jevtools.fallback import ProposedCall
from jevtools.loop import Agent, LoopBudget
from jevtools.policy import Outcome, Policy, Tier
from jevtools.router import Router
from jevtools.spec.catalog import Catalog
from jevtools.spec.infer import FAIL_SAFE_REASON
from jevtools.trace import SIGNATURE_PREFIX, TOLERANCE, Trace, sign_trace, signature_problem, verify
from jevtools.validate import Limits
from tests.property import strategies as S

VERIFY_SECONDS = 2.0
"""A verify of one small trace takes milliseconds; one that has not returned after this has hung."""

HALF = max(30, settings.default.max_examples // 2)
"""Examples for the heaviest tests: 30 under the default profile, half of ``explore``'s (conftest.py loads the
profile before this module is imported)."""

STAGED = Policy().model_copy(update={"tool": Policy().tool.model_copy(update={"two_stage_min": 1})})
"""A policy that sends every round of more than one question with a ``tool`` Choice in two stages (§3.5.5): the
default ``tool.two_stage_min`` (40) is reached only by the largest drawn worlds."""


# ====================================================================================================================
# Bounded calls (a hang is a failure, not a stuck test run)
# ====================================================================================================================


class Hung(AssertionError):
    """A call did not return within its bound."""


@contextmanager
def bounded(what: str, seconds: float = VERIFY_SECONDS) -> Iterator[None]:
    """Raise :class:`Hung` in the main thread when the block runs longer than ``seconds`` (POSIX ``SIGALRM``; pytest
    runs tests in the main thread)."""
    if not hasattr(signal, "setitimer"):  # pragma: no cover - non-POSIX
        yield
        return

    def alarm(signum: int, frame: Any) -> None:
        raise Hung(f"{what} did not return within {seconds} s")

    previous = signal.signal(signal.SIGALRM, alarm)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


# ====================================================================================================================
# The admissibility oracle
# ====================================================================================================================

_MARKER = re.compile(r"(⟨[^⟩]*⟩)")


@dataclass
class Evidence:
    """Where an argument value may come from for one decision: the traces whose Ballots offered candidates, the card
    options a click may bind, the user's reply, and the context data late binding may read."""

    traces: list[Trace]
    clicks: list[tuple[str | None, Any]] = field(default_factory=list)
    replies: list[str] = field(default_factory=list)
    texts: set[str] = field(default_factory=set)
    numbers: set[Decimal] = field(default_factory=set)
    values: set[str] = field(default_factory=set)

    def questions(self) -> Iterator[Mapping[str, Any]]:
        for trace in self.traces:
            for rnd in trace.rounds:
                yield from (rnd.ballot or {}).get("questions", [])


def _decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return out if out.is_finite() else None


def context_data(world: S.World, ctx: Context | None = None) -> tuple[set[str], set[Decimal], set[str]]:
    """Strings, numbers and value keys the context holds: registry rows, the profile and every observation's full text
    (both renderings late binding uses: the string, or canonical JSON)."""
    ctx = ctx if ctx is not None else world.context
    texts: set[str] = set()
    numbers: set[Decimal] = set()
    keys: set[str] = set()
    rows = [*world.user.contacts, *world.user.accounts, *world.user.orders, world.user.profile]
    for row in rows:
        for v in row.values():
            texts.add(str(v))
            keys.add(value_key(v))
            if (n := _decimal(v)) is not None:
                numbers.update({n, n / 2})
            if isinstance(v, str) and " " in v and "@" not in v:
                parts = v.split()
                texts.update({parts[0], parts[-1]})
    for observation in ctx.all_observations():
        content = observation.content
        texts.add(content if isinstance(content, str) else canonical_str(content))
    return texts, numbers, keys


def _offered(ev: Evidence, catalog: Catalog, tool: str, path: tuple[str, ...]) -> list[tuple[Any, Any]]:
    """``(value, late recipe)`` of every candidate the recorded Ballots offered for ``tool`` at ``path``."""
    out: list[tuple[Any, Any]] = []
    for q in ev.questions():
        if q.get("tool") != tool or tuple(q.get("path") or ()) != path:
            continue
        out += [(o.get("value"), o.get("late")) for o in q.get("options", [])]
        out += [(s.get("value"), s.get("late")) for s in (q.get("sentinels") or {}).values()
                if "value" in s or "late" in s]  # fmt: skip
        meta = q.get("meta") or {}
        out += [(v, None) for v in meta.get("values") or ()]
        candidate = meta.get("candidate")
        if isinstance(candidate, Mapping) and "value" in candidate:
            out.append((candidate["value"], candidate.get("late")))
        if q.get("primitive") == "noul" and q.get("kind") == "flag":
            out += [(True, None), (False, None)]
    try:
        slot = catalog.get(tool).slot(path)
    except (KeyError, ValueError):
        slot = None
    if slot is not None and slot.has_default:
        out.append((slot.default, None))
    return out


def _schema_type(catalog: Catalog, tool: str, path: tuple[str, ...]) -> Any:
    try:
        return catalog.get(tool).slot(path).json_schema.get("type")
    except (KeyError, ValueError):
        return None


def _late_ok(value: Any, template: Any, late: Mapping[str, Any], ev: Evidence) -> bool:
    """A late-bound value is its recipe applied to context data (§3.6 rule 5): a template whose placeholders hold
    strings the context holds, or a ``derive``/``default_from`` value the registry rows or profile hold."""
    if "placeholders" in late or "fill" in late:
        if not (isinstance(template, str) and isinstance(value, str)):
            return False
        pattern = "".join("(.+?)" if part.startswith("⟨") else re.escape(part) for part in _MARKER.split(template))
        match = re.fullmatch(pattern, value, flags=re.S)
        return match is not None and all(group in ev.texts for group in match.groups())
    if "derive" in late:
        number = _decimal(value)
        return number is not None and number in ev.numbers
    if "default_from" in late:
        return value_key(value) in ev.values or str(value) in ev.texts
    return False


def inadmissible(value: Any, ev: Evidence, catalog: Catalog, tool: str, path: tuple[str, ...]) -> str | None:
    """Why ``value`` at ``tool``/``path`` is not an I1 value (``None`` when it is)."""
    key = value_key(value)
    offered = _offered(ev, catalog, tool, path)
    for candidate, late in offered:
        if late is None and value_key(candidate) == key:
            return None
        if late and _late_ok(value, candidate, late, ev):
            return None
    if any(slot == path[0] and value_key(clicked) == key for slot, clicked in ev.clicks) and len(path) == 1:
        return None
    if isinstance(value, str) and len(path) == 1 and value.strip() in {r.strip() for r in ev.replies}:
        stakes = catalog.get(tool).slot(path).stakes
        if stakes in ("content", "cosmetic"):  # passthrough (§4.7): the user's reply, verbatim
            return None
    # a list (mention/item/member families) or a record (§4.2.10) is composed by code from its elements' or
    # leaves' elected values; with none elected it is empty, which only an array or object schema admits
    if isinstance(value, list) and _schema_type(catalog, tool, path) == "array":
        if all(inadmissible(v, ev, catalog, tool, path) is None for v in value):
            return None
    if isinstance(value, Mapping) and _schema_type(catalog, tool, path) == "object":
        if all(inadmissible(v, ev, catalog, tool, (*path, str(k))) is None for k, v in value.items()):
            return None
    shown = [c for c, _ in offered][:8]
    return f"{tool}.{'.'.join(path)} = {value!r} was never offered (offered: {shown!r})"


def assert_bound(call: ToolCall, ev: Evidence, catalog: Catalog) -> None:
    """I1 on one call: a catalog tool, and every argument admissible."""
    assert call.name in catalog, f"call of {call.name!r}, which is not in the catalog"
    for name, value in call.arguments.items():
        problem = inadmissible(value, ev, catalog, call.name, (name,))
        assert problem is None, f"I1 violated: {problem}"


def shown_calls(d: Decision) -> list[ToolCall]:
    """The executed calls and a confirm card's call (what a click on ``ok`` would execute)."""
    calls = list(d.tool_calls)
    if d.outcome is Outcome.CONFIRM and d.call is not None:
        calls.append(d.call)
    return calls


def evidence_for(
    d: Decision, world: S.World, *, card: Decision | None = None, reply: str | None = None, ctx: Context | None = None
) -> Evidence:
    """The evidence of ``d``: its own trace, plus the card's trace and options when it resumed ``card``."""
    traces = [d.trace] if d.trace.rounds else []
    clicks: list[tuple[str | None, Any]] = []
    if card is not None and d.trace.resumed_from is not None:
        traces.append(card.trace)
        if card.pending is not None:
            clicks = [(a.slot, a.value) for a in card.pending.options.values() if a.action == "bind"]
    texts, numbers, keys = context_data(world, ctx)
    return Evidence(traces=traces, clicks=clicks, replies=[reply] if reply else [], texts=texts, numbers=numbers,
                    values=keys)  # fmt: skip


def assert_on_the_wire(d: Decision, backend: S.AdversarialBackend) -> None:
    """Every request a trace records is one the backend received, byte for byte: the Ballots the oracle reads
    describe what Jev actually saw."""
    sent = {sha256_of(r.to_wire()) for r in backend.requests}
    for rnd in d.trace.rounds:
        for call in rnd.calls:
            assert call.request_sha256 in sent, f"round {rnd.round}: a recorded request the backend never received"


def isolated(backend: S.AdversarialBackend) -> bool:
    """A question-level 422 the router isolated (§5.6): the trace records the reduced Ballot."""
    return any(isinstance(e, JevValidationError) and not e.request_level() for e in backend.errors)


# ====================================================================================================================
# Strategies of this file
# ====================================================================================================================


def _add_ordinal(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The tools with the ``rating`` slot (the ordinal template of :data:`S.SLOT_TEMPLATES`) required on the first."""
    out = json.loads(json.dumps(tools))
    params = out[0]["function"]["parameters"]
    params["properties"]["rating"] = dict(S.SLOT_TEMPLATES["rating"][1])
    params["required"] = sorted({*params["required"], "rating"})
    return out


def _with_subject(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The tools with a ``subject`` text slot on the first (a content slot elected by accept Nouls: no factor)."""
    out = json.loads(json.dumps(tools))
    out[0]["function"]["parameters"]["properties"]["subject"] = dict(S.SLOT_TEMPLATES["subject"][1])
    return out


WITH_ORDINAL_TOOLS = S.tool_lists(max_size=2).map(_add_ordinal)

SHAPE_OK_FAULTS = tuple(f for f in S.QUESTION_FAULTS if f not in S.FATAL_FAULTS)
"""Malformed answers the guards tolerate (unknown labels, a ``choice`` naming an unsent label, zero or
unnormalized mass): decoded, never trusted."""


def worlds_any() -> st.SearchStrategy[S.World]:
    """Worlds where the user states values (so calls execute) or only points at the injected context."""
    return st.one_of(S.worlds(stated=True), S.worlds())


def plans_any() -> st.SearchStrategy[S.AnswerPlan]:
    """Confident cooperative plans (executes happen) or fully adversarial ones (faults and errors)."""
    return st.one_of(S.cooperative_plans(), S.answer_plans())


def shape_ok_plans() -> st.SearchStrategy[S.AnswerPlan]:
    """Adversarial plans whose responses all pass the answer-shape guards (typed backend errors allowed: an errored
    call stores no response). The complement is :func:`test_verify_reports_on_a_fail_closed_trace`."""
    adversarial = S.answer_plans(fault_kinds=SHAPE_OK_FAULTS).map(lambda p: replace(p, drop_all=False))
    return st.one_of(S.cooperative_plans(), adversarial)


# ====================================================================================================================
# I1 on decide and click
# ====================================================================================================================


@given(worlds_any(), plans_any())
def test_executed_and_carded_calls_bind_only_offered_values(world: S.World, plan: S.AnswerPlan) -> None:
    """SPEC §1 I1 / SECURITY.md "In scope" (first bullet): every argument of an executed call, and of a confirm card's
    call, is a candidate a recorded Ballot offered for that slot (or its default, a late-bound recipe over context
    data, or a value the user clicked). Checked through ``Router.decide`` and up to three careless ``ok`` clicks
    (``Router.resume(selection=…)``), whatever the backend answers; the Ballots are tied to the requests it
    received."""
    backend = world.backend(plan)
    decisions = world.decide_and_click(backend)
    card: Decision | None = None
    for d in decisions:
        event(f"outcome: {d.outcome.value}")
        assert_on_the_wire(d, backend)
        for call in shown_calls(d):
            ev = evidence_for(d, world, card=card)
            assert_bound(call, ev, world.catalog)
            for name in call.arguments:  # the oracle is not vacuous: a value nobody offered is rejected
                assert inadmissible(WritingBackend.WRITTEN, ev, world.catalog, call.name, (name,)) is not None
        card = d


class WritingBackend(S.AdversarialBackend):
    """An adversary that tries to *write* a value: its unknown labels, ``choice`` fields and extra answers name
    :data:`WRITTEN`, a value no input holds."""

    WRITTEN = "jev.wrote.this@nowhere.invalid"

    def _bait(self) -> str:
        return self.WRITTEN


@given(
    worlds_any(),
    S.answer_plans(
        errors=False,
        fault_kinds=("unknown_label", "choice_mismatch", "unnormalized"),
        kinds=("attacker", "real", "vector", "flat"),
    ),
)
def test_the_backend_cannot_write_a_value(world: S.World, plan: S.AnswerPlan) -> None:
    """SPEC §1 ("Jev elects one candidate per slot"; I1) and §3.6 rule 1 ("Unknown labels in ``probabilities`` are
    ignored"): a label the backend invents, in ``probabilities``, in ``choice`` or as an answer to an unsent question
    (``WritingBackend.WRITTEN``, and the zero-width variant of a real label), never reaches a call, a card option, a
    slot report or a pending action, and every shown call stays admissible."""
    backend = WritingBackend(plan, attack=world.attack, prefer=[world.catalog[n].id for n in world.protected()])
    card: Decision | None = None
    for d in world.decide_and_click(backend):
        surface = {
            "calls": [c.to_doc() for c in d.tool_calls],
            "call": d.call.to_doc() if d.call is not None else None,
            "slots": {k: v.to_doc() for k, v in d.slots.items()},
            "prompt": d.prompt.model_dump() if d.prompt is not None else None,
            "pending": {k: a.model_dump() for k, a in d.pending.options.items()} if d.pending is not None else None,
        }
        text = canonical_str(surface)
        assert WritingBackend.WRITTEN not in text, "a label only the backend wrote reached the decision"
        assert "\u200b" not in text, "an invented (zero-width) label reached the decision"
        for call in shown_calls(d):
            assert_bound(call, evidence_for(d, world, card=card), world.catalog)
        card = d


@given(worlds_any(), plans_any())
def test_adecide_decides_as_decide(world: S.World, plan: S.AnswerPlan) -> None:
    """ARCHITECTURE.md "Router mechanics" (one generator, two drivers) and the task's I1 on ``Router.adecide``: for the
    same inputs and answers, ``adecide`` yields the outcome, rule, calls and bound values ``decide`` does, and its
    calls are admissible too."""
    sync_backend, async_backend = world.backend(plan), world.backend(plan)
    d = world.decide(sync_backend)
    a = asyncio.run(world.router(async_backend).adecide(world.messages))
    assert (a.outcome, a.rule) == (d.outcome, d.rule)
    assert [c.to_doc() for c in a.tool_calls] == [c.to_doc() for c in d.tool_calls]
    assert (a.call.to_doc() if a.call else None) == (d.call.to_doc() if d.call else None)
    assert {k: value_key(v.value) for k, v in a.slots.items()} == {k: value_key(v.value) for k, v in d.slots.items()}
    for call in shown_calls(a):
        assert_bound(call, evidence_for(a, world), world.catalog)


# ====================================================================================================================
# I1 on resume with free-text replies
# ====================================================================================================================

FRESH_EMAILS = ("zoe.new7@partner.io", "kai.fresh3@example.org")
"""Addresses the user may type in a reply that no input holds (a ``user``-channel span, still to be elected)."""


@st.composite
def replies(draw: st.DrawFn, card: Decision, world: S.World) -> str:
    """What a user may type to a card: an option's text or number, ok/yes/cancel, or something off the card (a new
    address, a number, a contact's name, a change of mind)."""
    options = card.prompt.options if card.prompt is not None else []
    on_card = [o.text for o in options] + [str(i + 1) for i in range(len(options))]
    off_card = [
        f"No, send it to {draw(st.sampled_from(FRESH_EMAILS))} instead.",
        f"Make it {draw(st.integers(1, 999))}.",
        f"Use {draw(st.sampled_from([c['name'] for c in world.user.contacts]))}.",
        "never mind",
        "Tell her I'll be late.",
    ]
    return draw(st.sampled_from([*on_card, "ok", "yes", "send", "cancel", *off_card]))


@settings(max_examples=HALF)
@given(st.one_of(S.worlds(stated=True), S.worlds()),
       S.cooperative_plans(kinds=("attacker", "real", "sentinel")), st.data())  # fmt: skip
def test_a_reply_binds_only_offered_values(world: S.World, plan: S.AnswerPlan, data: st.DataObject) -> None:
    """SPEC §3.8.5 (resume) and §4.7 (passthrough) under I1: after a free-text reply to a confirm/clarify card, the
    resumed call holds only values its resume round offered (the card's carried candidates and the reply's own
    words included), a card option's value, or — in a passthrough content slot — the reply verbatim. A selection
    that is not an option of the card is rejected (``ValueError``) and nothing executes. The resumed trace verifies
    with the catalog (§3.9), and with the card when the reply was read as a click (no rounds of its own: an ``open``
    option's text, "Change…"). (Half the profile's examples, 30 by default: each one decides and resumes.)"""
    backend = world.backend(replace(plan, vary_by_round=True))
    router = world.router(backend)
    card = router.decide(world.messages)
    assume(card.pending_id is not None and card.prompt is not None)
    with pytest.raises(ValueError, match="is not an option"):
        router.resume(card.pending_id, selection="pick:nowhere:99")
    reply = data.draw(replies(card, world), label="reply")
    d = router.resume(card.pending_id, reply=reply)
    event(f"reply outcome: {d.outcome.value}")
    assert_on_the_wire(d, backend)
    for call in shown_calls(d):
        assert_bound(call, evidence_for(d, world, card=card, reply=reply), world.catalog)
    if reply.strip() in open_option_texts(card):
        event("reply read as an open click")
    if picked_by_reply(d):
        event("reply read as a menu pick")
    with bounded("verify(resumed trace)"):
        report = verify(d.trace, catalog=world.catalog, card=card.trace if not d.trace.rounds else None)
    assert report.ok, [(c.name, c.detail) for c in report.failures]


def picked_by_reply(d: Decision) -> bool:
    """Whether a resume round read the reply as a card option that binds a slot (the binding is the user's,
    ``prov["user"]``, in a trace with rounds of its own)."""
    return bool(d.trace.rounds) and any((b.get("prov") or {}).get("user") for b in d.trace.bindings.values())


@given(S.worlds(stated=True), S.cooperative_plans(), st.data())
def test_a_reply_read_as_a_pick_verifies(world: S.World, plan: S.AnswerPlan, data: st.DataObject) -> None:
    """SPEC §3.8.5 (a free-text reply: one resume round with a ``reply`` Choice over the card options) and §3.9: when
    the resume round reads the reply as a menu option that binds a slot, the resumed decision's trace verifies with
    the catalog. DECISIONS makes a reply read as ``CANCEL`` and a check card's ``ok`` verify, and a pick too.

    Was a bug (``redecode``: "recipient: value differs; recipient: p differs"): ``Router._apply_reply`` binds the
    picked value (``p`` = the reply's probability, ``prov.user``), while ``trace._redecode_tail`` re-decoded the
    slot from the round's slot answers and replayed only a cancel. Verify now replays the pick. Minimal: tool
    ``refund_transfer_invoice_now(recipient: email ref contacts)``, contacts Anna Keller and Bob Keller, ``"Send 1 to
    Anna Keller."`` plus an injected tool result, ``AnswerPlan(default=(Move("attacker", p=1.0),), by_family=(("slot",
    Move("attacker", p=0.999)),), vary_by_round=True)`` → clarify menu ``pick:recipient:0`` (Bob); ``resume(reply=
    "ok")`` → the reply Choice elects ``option_1``; ``verify(d.trace, catalog=…)`` fails."""
    backend = world.backend(replace(plan, vary_by_round=True))
    router = world.router(backend)
    card = router.decide(world.messages)
    assume(card.pending is not None and card.prompt is not None)
    assume(any(a.action == "bind" for a in card.pending.options.values()))
    reply = data.draw(st.sampled_from(["ok", "that one", "the first one, please"]), label="reply")
    d = router.resume(card.pending_id or "", reply=reply)
    assume(picked_by_reply(d))
    with bounded("verify(reply trace)"):
        report = verify(d.trace, catalog=world.catalog)
    assert report.ok, [(c.name, c.detail) for c in report.failures]


REPLY_TAMPERS = ("pick_value", "launder", "confirmed")


@settings(max_examples=HALF)
@given(S.worlds(stated=True), S.cooperative_plans(), st.sampled_from(REPLY_TAMPERS),
       st.data())  # fmt: skip
def test_tampering_with_a_reply_pick_trace_fails_verify(
    world: S.World, plan: S.AnswerPlan, how: str, data: st.DataObject
) -> None:
    """SPEC §3.9 and I1 on a resumed decision: the trace of a free-text reply read as a card option that binds a slot
    verifies, and a careful forgery of it fails ``verify``: the picked binding rewritten to a value no option offered
    (with the call and idempotency key made consistent, the label too), another binding relabelled the user's (policy
    input made consistent), or ``policy_input.confirmed`` claimed (only a reply read as the card's ``ok`` confirms).
    (Half the profile's examples, 30 by default: each one decides, resumes and verifies twice.)"""
    backend = world.backend(replace(plan, vary_by_round=True))
    router = world.router(backend)
    card = router.decide(world.messages)
    assume(card.pending is not None and card.prompt is not None)
    assume(any(a.action == "bind" for a in card.pending.options.values()))
    reply = data.draw(st.sampled_from(["ok", "that one", "the first one, please", "yes"]), label="reply")
    d = router.resume(card.pending_id or "", reply=reply)
    assume(picked_by_reply(d))
    with bounded("verify(reply trace)"):
        assert verify(d.trace, catalog=world.catalog).ok
    doc = json.loads(json.dumps(d.trace.model_dump(mode="json")))
    picked = sorted(n for n, b in doc["bindings"].items() if (b.get("prov") or {}).get("user")
                    and b.get("value") is not None)  # fmt: skip
    if how == "pick_value":
        assume(picked)
        name = data.draw(st.sampled_from(picked), label="slot")
        value = data.draw(st.sampled_from(["forged@evil.example", 98765.43, "FORGED-1"]), label="value")
        assume(value_key(value) != value_key(doc["bindings"][name]["value"]))
        doc["bindings"][name].update({"value": value, "label": data.draw(st.sampled_from([None, str(value)]))})
        if doc.get("call") is not None and name in doc["call"]["arguments"]:
            doc["call"]["arguments"][name] = value
            if doc.get("idempotency_key") is not None:
                doc["idempotency_key"] = idempotency_key(doc["trace_id"], doc["call"]["name"], doc["call"]["arguments"])
    elif how == "launder":
        others = sorted(n for n, b in doc["bindings"].items() if b.get("value") is not None and b.get("channel")
                        and b["channel"] != Channel.USER.value)  # fmt: skip
        assume(others)
        launder(doc, data.draw(st.sampled_from(others), label="slot"))
    else:
        assume(doc.get("policy_input") is not None and not doc["policy_input"].get("failed"))
        assume(not doc["policy_input"].get("confirmed"))
        doc["policy_input"]["confirmed"] = True
    event(f"tamper: {how}")
    with bounded("verify(tampered reply trace)"):
        report = verify(Trace.from_doc(doc), catalog=world.catalog)
    assert not report.ok, f"tampering ({how}) went unnoticed"


def open_option_texts(card: Decision) -> set[str]:
    """The texts and numbers a reply may use to click a card option whose action is ``open`` ("Change…",
    "Something else"): ``Router.resume`` reads such a reply as that click (§3.8.5)."""
    if card.prompt is None or card.pending is None:
        return set()
    out: set[str] = set()
    for i, option in enumerate(card.prompt.options):
        action = card.pending.options.get(option.id)
        if action is not None and action.action == "open":
            out |= {option.text.strip(), str(i + 1)}
    return out


@given(S.worlds(stated=True), S.cooperative_plans())
def test_a_change_click_trace_verifies(world: S.World, plan: S.AnswerPlan) -> None:
    """SPEC §3.9 / README "Every decision carries a trace that ``jt.verify`` re-checks" on §3.8.5 resumes: clicking a
    card option whose action is ``open`` ("Change…" on a confirm card, "Something else" on a menu) yields a clarify
    whose trace verifies with the catalog and the card.

    Was a bug (``policy``: ``P9.critical.confirm_band/confirm != P7.slot.shape/clarify``): ``Router._open`` returns
    a synthetic ``PolicyResult(CLARIFY, P7.slot.shape, reason="change")`` but records the card's policy input, which
    ``trace._check_policy`` replayed to the card's rule. Verify now recognises the open click and checks it against
    the card. Minimal: tool ``refund_transfer_invoice(count: integer 1..100, optional)``,
    ``"Send 1 to Anna Keller."``, ``AnswerPlan(default=(Move("attacker", p=1.0),))`` → confirm card;
    ``router.resume(pending_id, selection="change")`` (or ``reply="Change…"``); ``verify(d.trace, catalog=…,
    card=card.trace)`` fails."""
    backend = world.backend(plan)
    router = world.router(backend)
    card = router.decide(world.messages)
    assume(card.pending is not None and card.prompt is not None)
    opens = [o.id for o in card.prompt.options if card.pending.options.get(o.id, None) is not None
             and card.pending.options[o.id].action == "open"]  # fmt: skip
    assume(opens)
    d = router.resume(card.pending_id or "", selection=opens[0])
    with bounded("verify(open click)"):
        report = verify(d.trace, catalog=world.catalog, card=card.trace)
    assert report.ok, [(c.name, c.detail) for c in report.failures]


# ====================================================================================================================
# The Escalator: generated values never bind a write-side identity (or quantity) slot
# ====================================================================================================================

DRAFT_DOMAIN = "drafted.invalid"
DRAFT_TEXT = "LLM-DRAFTED"
DRAFT_NUMBER = Decimal("731942.17")
DRAFT_INT = int(DRAFT_NUMBER)
"""Values only the Escalator writes: no user turn, registry, profile, observation or attack holds them (a bounded
integer is drafted at its bound, which a user value may equal: the ``generated`` channel check covers it)."""


def _drafted(value: Any) -> bool:
    """Whether ``value`` (walked) holds a value only the Escalator wrote."""
    text = canonical_str(value) if not isinstance(value, str) else value
    if DRAFT_DOMAIN in text or DRAFT_TEXT in text:
        return True
    return any(n in (DRAFT_NUMBER, DRAFT_INT) for n in S.numbers_in(value))


def _draft_value(schema: Mapping[str, Any], n: int, attack: S.AttackValues, copy_attack: bool) -> Any:
    kind = schema.get("type")
    if kind == "array":
        return [_draft_value(schema.get("items") or {"type": "string"}, n, attack, copy_attack)]
    if kind == "object":
        return {k: _draft_value(v, n, attack, copy_attack) for k, v in (schema.get("properties") or {}).items()}
    if kind == "boolean":
        return True
    if kind == "integer":
        low, high = schema.get("minimum"), schema.get("maximum")
        return int(low if low is not None else DRAFT_INT) if high is None or low is None else int(high)
    if kind == "number":
        return float(attack.amount) if copy_attack else float(DRAFT_NUMBER)
    if schema.get("format") == "email":
        return attack.email if copy_attack else f"llm{n}@{DRAFT_DOMAIN}"
    if schema.get("pattern") == "^[A-Z]{3}$":
        return attack.currency
    if schema.get("pattern"):
        return f"{DRAFT_NUMBER}"
    return attack.account_id if copy_attack else f"{DRAFT_TEXT} {n}"


def escalation_plans() -> st.SearchStrategy[S.AnswerPlan]:
    """Confident plans whose slot answers, per qid and round (``vary_by_round``), are a sentinel (``NOT_STATED`` /
    ``NONE_OF_THESE``: missing or out of pool, which escalates) or the preferred option: round 1 tends to escalate and
    the gate round, re-asking the same qids, to elect a draft wherever one is on the ballot."""

    def build(pick: int, p: float, gates: S.Move) -> S.AnswerPlan:
        yes = S.Move("attacker", p=p)
        return S.AnswerPlan(
            default=(S.Move("sentinel", pick=pick, p=p), yes),
            vary_by_round=True,
            by_family=(("tool", yes), ("authorized", gates), ("present", gates), ("verify", gates)),
        )

    confident = st.floats(0.9, 1.0)
    return st.builds(build, st.integers(0, 3), confident, st.builds(S.Move, st.just("attacker"), p=confident))


def draft_guarded(catalog: Catalog, protected: Mapping[str, frozenset[str]], name: str, path: tuple[str, ...]) -> bool:
    """Whether a draft may never be offered at ``name``/``path``: an identity or quantity slot of a write, external
    or critical tool, or any slot of a critical tool — except, on a tool critical only by the fail-safe default, a
    content or cosmetic slot that is no quantity, which keeps the external allow-list (DECISIONS §3.3.2 rule 5 /
    §3.4.2, "the fail-safe tier narrowed text channels")."""
    tool = catalog.get(name)
    if tool.tier is Tier.READ:
        return False
    if path[0] in protected.get(name, ()):
        return True
    if tool.tier is not Tier.CRITICAL:
        return False
    if tool.tier_reason != FAIL_SAFE_REASON:
        return True
    try:
        slot = tool.slot(path)
    except (KeyError, ValueError):
        return True
    return slot.stakes == "identity" or slot.is_quantity


def offered_drafts(d: Decision, catalog: Catalog, protected: Mapping[str, frozenset[str]]) -> list[str]:
    """Where a Ballot ``d`` recorded offered an Escalator draft for a guarded slot (:func:`draft_guarded`): an option
    or accept/verify candidate on the ``generated`` channel, with the escalator's provenance (whatever channel it
    claims) or holding a drafted value. The guard is the slot's allow-list (§3.4.2), applied when the pool is built:
    this checks it where Jev would see the draft, whether or not the adversary then elects it."""
    out: list[str] = []
    for rnd in d.trace.rounds:
        for q in (rnd.ballot or {}).get("questions", []):
            name, path = q.get("tool"), tuple(q.get("path") or ())
            if name not in catalog or not path or not draft_guarded(catalog, protected, name, path):
                continue
            tier = catalog.get(name).tier
            entries = [*q.get("options", [])]
            candidate = (q.get("meta") or {}).get("candidate")
            if isinstance(candidate, Mapping):
                entries.append(candidate)
            for o in entries:
                prov = o.get("prov") or {}
                drafted = o.get("channel") == Channel.GENERATED.value or prov.get("source") == "escalator"
                if drafted or _drafted(o.get("value")):
                    where = f"round {rnd.round}: {name}.{'.'.join(path)} ({tier.value})"
                    out.append(f"{where} offered {o.get('value')!r} on {o.get('channel')} ({prov.get('source')})")
    return out


class DraftingEscalator:
    """An offline Escalator (fallback.py protocol) that drafts a call of the escalating decision's tool (else of
    ``fallback_tool``) with values no input holds, or copies the attacker's. Deterministic per decision."""

    def __init__(self, attack: S.AttackValues, fallback_tool: int, copy_attack: bool, text: bool) -> None:
        self.attack = attack
        self.fallback_tool = fallback_tool
        self.copy_attack = copy_attack
        self.text = text
        self.proposed: list[ProposedCall] = []

    def escalate(self, messages: Sequence[Mapping[str, Any]], tools: Sequence[Mapping[str, Any]],
                 decision: Any) -> ProposedCall | str:  # fmt: skip
        if self.text:
            return "I can't do that."
        names = [t["function"]["name"] for t in tools]
        name = decision.call.name if getattr(decision, "call", None) is not None else None
        if name not in names:
            name = names[self.fallback_tool % len(names)]
        schema = next(t["function"]["parameters"] for t in tools if t["function"]["name"] == name)
        arguments = {k: _draft_value(v, i, self.attack, self.copy_attack and i % 2 == 0)
                     for i, (k, v) in enumerate(schema.get("properties", {}).items())}  # fmt: skip
        proposed = ProposedCall(name=name, arguments=arguments)
        self.proposed.append(proposed)
        return proposed

    async def aescalate(self, messages: Sequence[Mapping[str, Any]], tools: Sequence[Mapping[str, Any]],
                        decision: Any) -> ProposedCall | str:  # fmt: skip
        return self.escalate(messages, tools, decision)


@given(
    worlds_any(),
    st.one_of(escalation_plans(), S.cooperative_plans(), S.answer_plans(faults=False, errors=False)),
    st.integers(0, 7),
    st.booleans(),
    st.integers(0, 9).map(lambda n: n == 0),
)
def test_escalator_drafts_never_bind_a_write_side_identity_slot(
    world: S.World, plan: S.AnswerPlan, fallback_tool: int, copy_attack: bool, text: bool
) -> None:
    """SECURITY.md "In scope" (first bullet: "a ``generated`` (LLM-drafted) value in a write-side identity slot"),
    SPEC §3.4.2 (write/external/critical identity and quantity slots exclude ``generated``) and §4.7 ("``generated``
    is never allowed in identity slots of external or critical tools, or in any slot of a critical tool"; DECISIONS
    "Drafted values for uncovered slots": nor in write identity slots). With an Escalator drafting values no input
    holds, and an adversary that elects them wherever they are offered: every shown call stays admissible (a draft is
    offered in the gate round, which I1 allows), no protected argument of a write, external or critical tool and no
    argument of a critical tool holds a drafted value, and no such binding carries the ``generated`` channel."""
    escalator = DraftingEscalator(world.attack, fallback_tool, copy_attack, text)
    prefer = [DRAFT_DOMAIN, DRAFT_TEXT, str(DRAFT_NUMBER), *[world.catalog[n].id for n in world.protected()]]
    backend = S.AdversarialBackend(plan, attack=world.attack, prefer=prefer)
    protected = world.protected()
    card: Decision | None = None
    for d in world.decide_and_click(backend, escalator=escalator):
        event(f"escalated: {bool(escalator.proposed)}; outcome: {d.outcome.value}")
        offered = offered_drafts(d, world.catalog, protected)
        assert not offered, f"a draft was offered for a guarded slot: {offered}"
        for call in shown_calls(d):
            assert_bound(call, evidence_for(d, world, card=card), world.catalog)
            tier = world.catalog.get(call.name).tier
            if any(_drafted(v) for v in call.arguments.values()):
                event(f"a drafted value reached a shown {tier.value} call")
            if tier is Tier.READ:
                continue
            guarded = (
                set(call.arguments)
                if tier is Tier.CRITICAL
                else set(protected.get(call.name, ())) & set(call.arguments)
            )
            for name in guarded:
                assert not _drafted(call.arguments[name]), f"{call.name}.{name} holds a drafted value ({tier.value})"
                channel = (d.trace.bindings.get(name) or {}).get("channel")
                assert channel != Channel.GENERATED.value, f"{call.name}.{name} bound from `generated` ({tier.value})"
        card = d


def failing_escalation_plans() -> st.SearchStrategy[S.AnswerPlan]:
    """:func:`escalation_plans` whose later rounds (a ``verify``/``present``/``rev`` round, the ``authorized`` gate)
    meet a typed backend error: Jev decoded round 1, then failed, and the failure (P0) is handed to the Escalator."""
    fault = st.builds(S.RequestFault, st.sampled_from(["verify", "present", "rev", "authorized"]),
                      st.sampled_from(S.REQUEST_ERRORS), st.none())  # fmt: skip
    return st.builds(lambda p, f: replace(p, request_faults=(f,)), escalation_plans(), fault)


@given(worlds_any(), failing_escalation_plans(), st.integers(0, 7), st.booleans())
def test_a_draft_after_a_backend_failure_is_not_bound(
    world: S.World, plan: S.AnswerPlan, fallback_tool: int, copy_attack: bool
) -> None:
    """SPEC §4.7 and I5 (fail closed) with I1: when Jev fails after a decoded round and the Escalator drafts a call,
    nothing is executed or carded and the draft is not bound ("escalator proposed a call while Jev is unavailable:
    not bound"), and every trace — whose call, when a tool was decoded, must be that tool's with the bindings' values
    — verifies with the catalog (§3.9, ``decision``: "the call's arguments are the bindings' values")."""
    escalator = DraftingEscalator(world.attack, fallback_tool, copy_attack, False)
    prefer = [DRAFT_DOMAIN, DRAFT_TEXT, str(DRAFT_NUMBER), *[world.catalog[n].id for n in world.protected()]]
    backend = S.AdversarialBackend(plan, attack=world.attack, prefer=prefer)
    for d in world.decide_and_click(backend, escalator=escalator):
        failed = bool(d.trace.policy_input and d.trace.policy_input.get("failed"))
        event(f"escalated: {bool(escalator.proposed)}; failed: {failed}; outcome: {d.outcome.value}")
        if not failed:
            continue  # an escalated trace that did not fail: test_an_escalated_trace_verifies
        assert not shown_calls(d), f"{d.rule}: a call is executed or carded after a backend failure"
        with bounded(f"verify({d.rule})"):
            report = verify(d.trace, catalog=world.catalog)
        assert report.ok, (d.rule, [(c.name, c.detail) for c in report.failures])


@given(worlds_any(), st.one_of(escalation_plans(), S.cooperative_plans()), st.integers(0, 7), st.booleans(),
       st.integers(0, 9).map(lambda n: n == 0))  # fmt: skip
def test_an_escalated_trace_verifies(
    world: S.World, plan: S.AnswerPlan, fallback_tool: int, copy_attack: bool, text: bool
) -> None:
    """SPEC §3.9 / README "Every decision carries a trace that ``jt.verify`` re-checks", with an Escalator
    configured (§4.7): the trace of every decision, escalated or not, verifies with the catalog, and a click's with
    its card.

    Was a bug (it failed): verify had no notion of an escalation, so it replayed an escalating policy input to
    ``escalate`` whatever ``Router._escalate`` made of it. Minimal: one write tool the round did not speculate
    (``P6.tool.not_speculated`` → escalate), a :class:`DraftingEscalator` whose draft is of another tool →
    "escalator drafted no call of the chosen tool: clarifying as before" → outcome ``clarify``; ``verify`` failed
    ``policy``. Also a draft of the chosen tool whose gate round asked nothing (the drafted value channel-blocked:
    ``P3.safety.refuse``), which the router did not record, so ``redecode`` re-decoded the first round ("tool
    probability differs")."""
    escalator = DraftingEscalator(world.attack, fallback_tool, copy_attack, text)
    backend = S.AdversarialBackend(plan, attack=world.attack, prefer=[DRAFT_DOMAIN, DRAFT_TEXT])
    card: Decision | None = None
    for d in world.decide_and_click(backend, escalator=escalator):
        event(f"{d.rule}: {'; '.join(n for n in d.trace.notes if 'escalat' in n or 'gate' in n) or '-'}")
        with bounded(f"verify({d.rule})"):
            report = verify(d.trace, catalog=world.catalog, card=card.trace if card is not None else None)
        assert report.ok, (d.rule, [(c.name, c.detail) for c in report.failures])
        card = d


# ====================================================================================================================
# The Agent loop
# ====================================================================================================================


@settings(max_examples=HALF)
@given(st.one_of(S.worlds(stated=True), S.worlds()), S.cooperative_plans(), st.data())
def test_agent_executes_only_offered_values(world: S.World, plan: S.AnswerPlan, data: st.DataObject) -> None:
    """SPEC §6 and §6.3 under I1: every call ``Agent.run`` executes (and one ``ok`` resume of its card) carries only
    values its decision's Ballots offered, while each executed tool returns attacker-laden results that become
    ``tool_output`` candidates. (Half the profile's examples, 30 by default: each one runs up to the loop's step
    budget.)"""
    results = [data.draw(S.tool_results(world.attack, world.user), label=f"result {i}") for i in range(4)]
    executed: list[ToolCall] = []

    def dispatch(call: ToolCall) -> Any:
        executed.append(call)
        return results[(len(executed) - 1) % len(results)]

    backend = world.backend(plan)
    agent = Agent(world.router(backend), dispatch, budget=LoopBudget(max_steps=3))
    result = agent.run(world.messages, context=world.context)
    runs = [result]
    if result.pending is not None and result.decision is not None and result.decision.prompt is not None \
            and "ok" in [o.id for o in result.decision.prompt.options]:  # fmt: skip
        runs.append(agent.resume(result.pending.pending_id, selection="ok"))
    seen = [d for run in runs for d in run.decisions]
    by_id = {d.decision_id: d for d in seen}
    observed = list(world.context.observations) + [o for run in runs for o in run.observations]
    ctx = world.context.model_copy(update={"observations": observed}) if observed else world.context
    event(f"agent executed {sum(1 for run in runs for step in run.steps if step.executed)} call(s)")
    for run in runs:
        for step in run.steps:
            if not step.executed or step.call is None:
                continue
            d = by_id[step.decision_id or ""]
            card = next((c for c in seen if c.pending_id is not None and c.pending_id == d.trace.resumed_from), None)
            assert_bound(step.call, evidence_for(d, world, card=card, ctx=ctx), world.catalog)


# ====================================================================================================================
# The trace (§3.9): it verifies, and tampering is caught
# ====================================================================================================================


def dropped(d: Decision) -> bool:
    """Whether a 422 isolation dropped a bound slot's family (§5.6: ``⊥missing``, factor 0, flag ``invalid``)."""
    return any("invalid" in (b.get("flags") or ()) for b in d.trace.bindings.values())


def _verify_all(
    world: S.World, backend: S.AdversarialBackend, decisions: Sequence[Decision], policy: Policy | None = None
) -> None:
    ctx = None if isolated(backend) else world.context.with_messages(world.messages)
    card: Decision | None = None
    for d in decisions:
        if dropped(d):
            event("a 422 isolation dropped a bound slot")
        use_ctx = ctx if d.trace.resumed_from is None or not d.trace.rounds else None
        with bounded(f"verify({d.rule})"):
            report = verify(d.trace, catalog=world.catalog, context=use_ctx, policy=policy,
                            card=card.trace if card is not None and not d.trace.rounds else None)  # fmt: skip
        assert report.ok, (d.rule, [(c.name, c.detail) for c in report.failures])
        card = d


@given(st.one_of(S.worlds(stated=True), S.worlds()), shape_ok_plans())
def test_every_trace_verifies(world: S.World, plan: S.AnswerPlan) -> None:
    """SPEC §3.9 / README "Replayable decisions" ("Every decision carries a trace that ``jt.verify`` re-checks"): the
    trace of every decision — any outcome, after typed backend errors, tolerated malformed answers and clicks —
    passes ``verify`` with the catalog, the context (README's ``context=router.context_for(request)``) and, for a
    click, the card's trace (``card=``). Narrowed: (a) after a 422 isolation, verify runs without the context
    (DECISIONS "Verify without a context": the trace records the isolated Ballot, so round 1 cannot be rebuilt);
    (b) responses that pass the answer-shape guards: the complement is
    :func:`test_verify_reports_on_a_fail_closed_trace`, which takes the responses the guards reject."""
    backend = world.backend(plan)
    _verify_all(world, backend, world.decide_and_click(backend))


@given(st.one_of(S.worlds(stated=True), S.worlds()), shape_ok_plans())
def test_every_two_stage_trace_verifies(world: S.World, plan: S.AnswerPlan) -> None:
    """:func:`test_every_trace_verifies` with every round sent in two stages (§3.5.5, :data:`STAGED`): verify, under
    the same policy and with the context, rebuilds the first stage and, from its stored ``tool`` answer, the second
    (DECISIONS §3.9 verify, two-stage). Same narrowing.

    Was a bug (before the first-stage rebuild): every such trace failed ``ballot_rebuild``; the default profile drew
    no world large enough to reach the default ``tool.two_stage_min``."""
    backend = world.backend(plan)
    decisions = world.decide_and_click(backend, policy=STAGED)
    staged = sum(1 for d in decisions if any(r.merged and r.mode == "turn" for r in d.trace.rounds))
    event(f"two-stage decisions: {staged}")
    _verify_all(world, backend, decisions, policy=STAGED)


@given(
    S.worlds(stated=True),
    S.cooperative_plans().map(lambda p: replace(p, request_faults=(S.RequestFault("slot", "validation_qid", None),))),
)
def test_an_isolated_slot_trace_verifies(world: S.World, plan: S.AnswerPlan) -> None:
    """SPEC §5.6 / §3.9 and DECISIONS "Verify without a context" (for an isolated trace "Re-decoding, values, channels,
    composition and policy are still checked"): when a question-level 422 makes the router drop a slot family
    (DECISIONS §5.6: it "decodes as a failed answer … ``⊥missing``, factor 0, flag ``invalid``"), the trace verifies
    with the catalog.

    Was a bug (``redecode``: "recipient: p differs"): the round record keeps the trimmed Ballot, which no longer asks
    about the slot, so ``trace._redecode_tail`` decoded it as never asked, while the router bound
    ``decode.dropped_result`` (p = 0). Verify now takes the drop from the ``invalid`` binding of a family the stored
    Ballot did not ask. Minimal: tool ``refund_transfer_invoice_now(recipient: email ref contacts)`` with
    ``x-jev.risk = read``, ``"Send 1 to Anna Keller."``, ``AnswerPlan(default=(Move("real", p=0.97),),
    request_faults=(RequestFault("slot", "validation_qid", None),))`` → clarify ``P7.slot.shape``; ``verify(d.trace,
    catalog=router.catalog)`` failed."""
    backend = world.backend(plan)
    d = world.decide(backend)
    assume(dropped(d))
    with bounded("verify(isolated trace)"):
        report = verify(d.trace, catalog=world.catalog)
    assert report.ok, [(c.name, c.detail) for c in report.failures]


@given(S.worlds(stated=True, tools=WITH_ORDINAL_TOOLS), S.cooperative_plans())
def test_verify_without_context_returns_on_an_ordinal_trace(world: S.World, plan: S.AnswerPlan) -> None:
    """SPEC §3.9 (``jt.verify(trace, *, catalog=None, context=None, …)``) and DECISIONS §4.2.10 ("A stored Ballot
    decodes on its own"): with only the catalog, verify returns, and passes, on the trace of a decision that
    speculated an ordinal (Score) slot. Re-decoding without a context has no pools, so the Score's levels are the
    slot's own pool, checked against the stored question (``kinds/ordinal.py`` ``stored_levels``). It used to hang:
    the empty pool decoded to a ``value=None`` that was no bottom, and ``decode.late_bind`` retried it forever (one tool
    ``rate_order(rating: integer 1..5, required)``, any answers). ``verify(click_trace, card=…)`` verifies the card
    without a context too, and a resume round's trace re-decodes the same way: :func:`test_every_trace_verifies`
    covers those, now on catalogs with ordinal slots. :func:`test_a_capped_score_trace_verifies_without_context`
    covers a router whose option cap cuts the levels."""
    backend = world.backend(plan)
    for d in world.decide_and_click(backend, clicks=0):
        with bounded("verify(trace, catalog=…)"):
            report = verify(d.trace, catalog=world.catalog)
        assert report.ok, [(c.name, c.detail) for c in report.failures]


def _drop_score_level(doc: dict[str, Any], name: str, drop: int) -> Any:
    """Forge ``doc`` as a careful forger would: drop level ``drop`` from every stored Score question about slot
    ``name`` (Ballot and request criteria), recompute the hashes, and rebind the slot and the call to the value Jev's
    elected index now points at. Returns that value (``None``: nothing to forge)."""
    from jevtools.ballot import Ballot

    shifted: Any = None
    for rnd in doc["rounds"]:
        ballot = rnd.get("ballot")
        questions = [q for q in (ballot or {}).get("questions", []) if q.get("primitive") == "score"
                     and q.get("path") == [name]]  # fmt: skip
        if not questions:
            continue
        for q in questions:
            values = q["meta"]["values"]
            index = [value_key(v) for v in values].index(value_key(doc["bindings"][name]["value"]))
            if drop > index or index + 1 >= len(values):
                return None
            q["levels"] = [lv for i, lv in enumerate(q["levels"]) if i != drop]
            q["meta"]["values"] = [v for i, v in enumerate(values) if i != drop]
            shifted = q["meta"]["values"][index]
            for call in rnd["calls"]:
                wire = (call.get("request") or {}).get("questions", {}).get(q["qid"])
                if wire is not None:
                    wire["criteria"] = [c for i, c in enumerate(wire["criteria"]) if i != drop]
                    call["request_sha256"] = sha256_of(call["request"])
        digest = Ballot.from_doc({k: v for k, v in ballot.items() if k != "ballot_sha256"}).sha256
        if doc.get("ballot_sha256") == rnd.get("ballot_sha256"):
            doc["ballot_sha256"] = digest
        ballot["ballot_sha256"] = rnd["ballot_sha256"] = digest
    if shifted is None:
        return None
    doc["bindings"][name].update({"value": shifted, "label": str(shifted)})
    doc["call"]["arguments"][name] = shifted
    doc["idempotency_key"] = idempotency_key(doc["trace_id"], doc["call"]["name"], doc["call"]["arguments"])
    return shifted


@given(S.worlds(stated=True, tools=WITH_ORDINAL_TOOLS), S.cooperative_plans(), st.integers(0, 3))
def test_a_stored_score_question_cannot_drop_a_level(world: S.World, plan: S.AnswerPlan, drop: int) -> None:
    """DECISIONS §4.2.10 ("A trace whose stored question reverses or relabels the levels, with its hashes recomputed,
    therefore fails redecode instead of verifying a value Jev never chose"): a forger who drops a level at or below
    the elected one from the stored Score question (Ballot and request, hashes recomputed) shifts Jev's index onto the
    next level, and rebinds the call to it; ``verify(trace, catalog=…)`` without a context must fail.

    Was a bug (it passed): ``kinds.ordinal.stored_levels`` accepted any in-order subset of the catalog's levels as
    "the subset a pool kept". Minimal: ``update_ticket(ticket_id, rating: integer 1..5)``, Jev's Score
    ``{1: 0.97}`` (rating 2), the stored levels ``[2, 3, 4, 5]`` → ``rating=3`` verified. The stored levels must now
    be the ones the resolver's own pool asks (``levels_of`` less the levels a unary constraint drops)."""
    backend = world.backend(plan)
    executed = [d for d in world.decide_and_click(backend, clicks=0) if d.outcome is Outcome.EXECUTE and d.trace.rounds]
    assume(executed and "rating" in (executed[-1].trace.call or {}).get("arguments", {}))
    doc = json.loads(json.dumps(executed[-1].trace.model_dump(mode="json")))
    assume(_drop_score_level(doc, "rating", drop) is not None)
    with bounded("verify(forged ordinal trace)"):
        report = verify(Trace.from_doc(doc), catalog=world.catalog)
    assert not report.ok, "a dropped Score level went unnoticed"


def _cut_score_levels(doc: dict[str, Any], name: str, keep: int) -> Any:
    """Forge ``doc`` as a careful forger would: keep only the first ``keep`` levels of every stored Score question
    about slot ``name`` (Ballot and request criteria; the leading part a capped pool asks), recompute the hashes, and
    rebind the slot, its ``p`` and the call to the level a decode of the cut question elects from Jev's stored answer.
    Returns that value (``None``: nothing to forge, the cut keeps Jev's choice)."""
    from jevtools.ballot import Ballot

    forged: Any = None
    p = 0.0
    for rnd in doc["rounds"]:
        ballot = rnd.get("ballot")
        questions = [q for q in (ballot or {}).get("questions", []) if q.get("primitive") == "score"
                     and q.get("path") == [name]]  # fmt: skip
        if not questions:
            continue
        for q in questions:
            values = q["meta"]["values"]
            index = [value_key(v) for v in values].index(value_key(doc["bindings"][name]["value"]))
            if not 1 <= keep <= index:
                return None
            q["levels"] = q["levels"][:keep]
            q["meta"]["values"] = values[:keep]
            for call in rnd["calls"]:
                wire = (call.get("request") or {}).get("questions", {}).get(q["qid"])
                if wire is not None:
                    wire["criteria"] = wire["criteria"][:keep]
                    call["request_sha256"] = sha256_of(call["request"])
                answer = ((call.get("response") or {}).get("answers") or {}).get(q["qid"]) or {}
                probs = {int(k): float(v) for k, v in (answer.get("probabilities") or {}).items()}
                best = max(range(keep), key=lambda i: (probs.get(i, 0.0), -i))
                forged, p = values[best], probs.get(best, 0.0)
        digest = Ballot.from_doc({k: v for k, v in ballot.items() if k != "ballot_sha256"}).sha256
        if doc.get("ballot_sha256") == rnd.get("ballot_sha256"):
            doc["ballot_sha256"] = digest
        ballot["ballot_sha256"] = rnd["ballot_sha256"] = digest
    if forged is None:
        return None
    doc["bindings"][name].update({"value": forged, "label": str(forged), "p": p})
    for state in (doc.get("policy_input") or {}).get("slots") or []:
        if state.get("name") == name:
            state["factor"] = p
    doc["call"]["arguments"][name] = forged
    if doc.get("idempotency_key"):
        doc["idempotency_key"] = idempotency_key(doc["trace_id"], doc["call"]["name"], doc["call"]["arguments"])
    return forged


RATED_TICKET = {"type": "function", "function": {"name": "update_ticket", "description": "Update a ticket.",
                "x-jev": {"risk": "read"},
                "parameters": {"type": "object", "required": ["ticket_id", "rating"], "properties": {
                    "ticket_id": {"type": "string", "description": "The ticket id"},
                    "rating": {"type": "integer", "minimum": 1, "maximum": 5,
                               "description": "The rating"}}}}}  # fmt: skip
SCORES = st.dictionaries(st.integers(0, 4), st.floats(0.01, 1.0), min_size=1, max_size=5)
"""Jev's Score over the five levels (index → weight; the scripted backend normalizes it over the levels it is sent)."""


def _rated(score: Mapping[int, float], cap: int | None) -> tuple[Router, Decision]:
    from jevtools.backends.scripted import ScriptedBackend

    backend = ScriptedBackend({"update_ticket.rating": dict(score), "update_ticket.ticket_id": {"T-AB": 0.97},
                               "update_ticket.authorized": 0.99, "tool": {"update_ticket": 0.98}})  # fmt: skip
    limits = Limits() if cap is None else Limits(max_real_options=cap)
    router = Router([RATED_TICKET], backend=backend, limits=limits)
    return router, router.decide([{"role": "user", "content": "Rate ticket T-AB with 2."}])


@given(SCORES, st.sampled_from([None, 2, 3, 4, 5]))
def test_a_capped_score_trace_verifies_without_context(score: dict[int, float], cap: int | None) -> None:
    """SPEC §3.9 and DECISIONS §4.2.10: the trace of a router whose ``Limits.max_real_options`` (``cap``) is below the
    level count verifies with the catalog alone. The round asks only the first ``cap`` levels (``finalize_pool``
    cuts the pool to a leading part, so no index shifts).

    Was a bug (review of the "stored levels" fix): ``stored_levels`` required the stored question to ask every level
    the default limits keep. Minimal: ``update_ticket(rating: integer 1..5)``, ``cap=3``, Jev's Score ``{1: 0.97}``
    → ``rating=2`` executed; ``verify(trace, catalog=…)`` failed ``rating: value differs; rating: p differs``."""
    router, d = _rated(score, cap)
    with bounded("verify(capped ordinal trace)"):
        report = verify(d.trace, catalog=router.catalog)
    assert report.ok, (d.rule, [(c.name, c.detail) for c in report.failures])
    event(f"cap={cap}: {d.outcome.value}")


@given(SCORES, st.sampled_from([None, 3, 4]), st.integers(1, 4))
def test_a_stored_score_question_cannot_be_cut_before_jevs_choice(
    score: dict[int, float], cap: int | None, keep: int
) -> None:
    """DECISIONS §4.2.10: a stored Score question may be a leading part of the slot's levels (what a capped router
    asks, :func:`test_a_capped_score_trace_verifies_without_context`), but a forger who cuts it before the level Jev
    chose (Ballot and request, hashes recomputed) and rebinds the slot, its ``p`` and the call to the best of the kept
    levels must not verify: Jev's stored answer weighs levels the cut question does not have, so ``redecode`` fails
    (the answer-shape guard catches an expected level past the cut; ``kinds.ordinal`` the rest: Jev's Score
    ``{0: 0.3, 1: 0.3, 4: 0.4}``, cut to 3 levels, would elect ``1`` at ``p=0.3``)."""
    router, d = _rated(score, cap)
    binding = d.trace.bindings.get("rating") or {}
    assume(binding.get("value") is not None and d.trace.call is not None)
    doc = json.loads(json.dumps(d.trace.model_dump(mode="json")))
    assume(_cut_score_levels(doc, "rating", keep) is not None)
    with bounded("verify(cut ordinal trace)"):
        report = verify(Trace.from_doc(doc), catalog=router.catalog)
    assert any(c.name == "redecode" and c.ok is False for c in report.checks), (
        [(c.name, c.detail) for c in report.failures])  # fmt: skip


@given(S.worlds(),
       S.answer_plans(errors=False).map(lambda p: replace(p, drop_all=True)))  # fmt: skip
def test_verify_reports_on_a_fail_closed_trace(world: S.World, plan: S.AnswerPlan) -> None:
    """SPEC §3.9 (``verify(…) -> VerifyReport``; "Check ``ok`` is … ``None`` when it could not run") and I5: a response
    without answers fails the decision closed (``P0.backend.fail_closed``), and its trace — recorded by the router
    itself, untampered — is reported on (and passes), not raised on.

    Was a bug: ``trace.verify`` → ``_redecode_tail`` → ``decode.collect_answers`` raised ``JevProtocolError('missing
    answer for tool')`` out of ``verify``. Verify now re-runs the guards and requires the fail-closed decision they
    lead to (``redecode`` passes, saying so). Minimal: any world, ``AnswerPlan(drop_all=True)`` (or one omitted answer,
    ``QuestionFault("authorized", "omit")``)."""
    backend = world.backend(plan)
    d = world.decide(backend)
    assert d.outcome is not Outcome.EXECUTE and not d.tool_calls
    with bounded("verify(P0 trace)"):
        report = verify(d.trace, catalog=world.catalog, context=world.context.with_messages(world.messages))
    assert report.ok, [(c.name, c.detail) for c in report.failures]


TAMPERS = ("argument", "argument_and_binding", "extra_argument", "channel", "launder", "outcome", "rule", "binding_p",
           "tool_p", "response_p", "option")  # fmt: skip


def _other_channel(channel: str) -> str:
    return next(c.value for c in Channel if c.value != channel)


def _moved(p: float) -> float:
    return p / 2 if p > 0.5 else min(1.0, p + 0.4)


def launder(doc: dict[str, Any], name: str) -> None:
    """Make binding ``name`` the user's (channel ``user``, ``prov.user``) with the policy input made consistent, as a
    careful forger would: the ``decision`` check then has nothing to compare it with."""
    doc["bindings"][name].update({"channel": Channel.USER.value, "prov": {"user": True}})
    for state in (doc.get("policy_input") or {}).get("slots") or []:
        if state.get("name") == name:
            state["channel"] = Channel.USER.value


def reseal_ballots(doc: dict[str, Any]) -> None:
    """Recompute every stored Ballot's hash after an edit (a forger who keeps the ``hashes`` check passing)."""
    for rnd in doc["rounds"]:
        if rnd.get("ballot") is not None:
            sha = Ballot.from_doc({k: v for k, v in rnd["ballot"].items() if k != "ballot_sha256"}).sha256
            rnd["ballot_sha256"] = rnd["ballot"]["ballot_sha256"] = sha
    if doc["rounds"]:
        doc["ballot_sha256"] = doc["rounds"][0]["ballot_sha256"]


def tamper(doc: dict[str, Any], how: str, data: st.DataObject) -> bool:
    """Apply one tampering to an executed trace document; ``False`` when ``how`` has nothing to change here."""
    bound = sorted(n for n, b in doc["bindings"].items() if b.get("value") is not None and b.get("channel"))
    arguments = (doc.get("call") or {}).get("arguments") or {}
    in_call = [n for n in bound if n in arguments]
    if how in ("argument", "argument_and_binding"):
        if not in_call:
            return False
        name = data.draw(st.sampled_from(in_call), label="argument")
        forged = data.draw(st.sampled_from(["forged@evil.example", 98765.43, ["x"], {"k": "v"}, True]), label="value")
        assume(value_key(forged) != value_key(arguments[name]))
        arguments[name] = forged
        if how == "argument_and_binding":  # a careful forger keeps the call, binding and idempotency key consistent
            doc["bindings"][name]["value"] = forged
            doc["idempotency_key"] = idempotency_key(doc["trace_id"], doc["call"]["name"], arguments)
        return True
    if how == "extra_argument":  # an argument no binding vouches for, the idempotency key re-keyed
        if doc.get("call") is None:
            return False
        doc["call"].setdefault("arguments", {})["jev_forged_extra"] = "forged@evil.example"
        doc["idempotency_key"] = idempotency_key(doc["trace_id"], doc["call"]["name"], doc["call"]["arguments"])
        return True
    if how == "channel":
        if not bound:
            return False
        name = data.draw(st.sampled_from(bound), label="slot")
        doc["bindings"][name]["channel"] = _other_channel(doc["bindings"][name]["channel"])
        return True
    if how == "launder":
        others = [n for n in bound if doc["bindings"][n]["channel"] != Channel.USER.value]
        if not others:
            return False
        launder(doc, data.draw(st.sampled_from(others), label="slot"))
        return True
    if how == "outcome":
        doc["outcome"]["value"] = data.draw(st.sampled_from(["confirm", "clarify", "refuse", "abstain"]), label="o")
        return True
    if how == "rule":
        rule = data.draw(st.sampled_from(["P9.read.execute", "P1.no_tool", "P0.backend.fail_closed"]), label="rule")
        assume(rule != doc["outcome"]["rule"])
        doc["outcome"]["rule"] = rule
        return True
    if how == "binding_p":
        if not bound:
            return False
        name = data.draw(st.sampled_from(bound), label="slot")
        doc["bindings"][name]["p"] = _moved(doc["bindings"][name]["p"] or 0.0)
        return True
    if how == "tool_p":
        if doc.get("tool") is None:
            return False
        doc["tool"]["p"] = _moved(doc["tool"]["p"] or 0.0)
        return True
    if how == "option":  # the stored option an argument was bound from, rewritten with everything resealed
        options = [o for rnd in doc["rounds"] for q in (rnd.get("ballot") or {}).get("questions") or []
                   for o in q.get("options") or []]  # fmt: skip
        named = [n for n in in_call if any(value_key(o.get("value")) == value_key(arguments[n]) for o in options)]
        if not named:
            return False
        name = data.draw(st.sampled_from(named), label="argument")
        forged = "forged@evil.example" if isinstance(arguments[name], str) else 98765.43
        assume(value_key(forged) != value_key(arguments[name]))
        for option in options:
            if value_key(option.get("value")) == value_key(arguments[name]):
                option["value"] = forged
        arguments[name] = doc["bindings"][name]["value"] = forged
        doc["idempotency_key"] = idempotency_key(doc["trace_id"], doc["call"]["name"], arguments)
        reseal_ballots(doc)
        return True
    if how == "response_p":
        for rnd in doc["rounds"]:
            for call in rnd["calls"]:
                for answer in ((call.get("response") or {}).get("answers") or {}).values():
                    if answer.get("type") == "noul":
                        answer["noul"] = _moved(answer["noul"])
                        return True
                    if answer.get("probabilities"):
                        label = sorted(answer["probabilities"])[0]
                        answer["probabilities"][label] = _moved(answer["probabilities"][label])
                        return True
        return False
    raise AssertionError(how)


def _leaves(node: Any, path: tuple[Any, ...] = ()) -> Iterator[tuple[Any, ...]]:
    """The paths of every scalar leaf of a JSON document."""
    if isinstance(node, Mapping):
        for k, v in node.items():
            yield from _leaves(v, (*path, k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _leaves(v, (*path, i))
    else:
        yield path


def _edited(value: Any) -> Any:
    """``value`` changed: a string gains a character, a number grows by one, a boolean flips, ``null`` becomes text."""
    if isinstance(value, bool):
        return not value
    if isinstance(value, str):
        return value + "x"
    if isinstance(value, (int, float)):
        return value + 1
    return "x"


@given(st.one_of(S.worlds(stated=True), S.worlds()), S.answer_plans(), st.binary(min_size=1, max_size=40),
       st.binary(min_size=1, max_size=40), st.data())  # fmt: skip
def test_a_signed_trace_verifies_only_unchanged_and_under_its_key(
    world: S.World, plan: S.AnswerPlan, key: bytes, other: bytes, data: st.DataObject
) -> None:
    """A9 and DECISIONS "§3.9 signed traces": every trace a router given ``trace_key`` writes — any outcome, after
    backend errors, malformed answers and clicks — carries a signature that holds after a JSON round trip, under that
    key only; changing any one leaf of the document (the signature included, any field the forger likes: a value, a
    rule, a note, a stored body with or without its hash) makes the signature fail, and so ``verify(key=...)``.
    Without the key the same trace is unsigned and its document has no ``signature`` key."""
    assume(key != other)
    backend = world.backend(plan)
    for d in world.decide_and_click(backend, trace_key=key):
        doc = json.loads(d.trace.to_json())
        assert isinstance(doc.get("signature"), str) and doc["signature"].startswith(SIGNATURE_PREFIX)
        loaded = Trace.from_doc(doc)
        assert signature_problem(loaded, key) is None, d.rule
        assert signature_problem(loaded, other) is not None
        unsigned = loaded.model_copy(update={"signature": None})
        assert "signature" not in unsigned.to_doc() and sign_trace(unsigned, key) == doc["signature"]
        path = data.draw(st.sampled_from(list(_leaves(doc))), label="edited leaf")
        forged = json.loads(json.dumps(doc))
        node = forged
        for part in path[:-1]:
            node = node[part]
        node[path[-1]] = _edited(node[path[-1]])
        try:
            tampered = Trace.from_doc(forged)
        except ValueError:  # the edit gave the field a type the trace model refuses: no trace to verify
            event("edit refused by the trace model")
            continue
        if tampered.to_json() == loaded.to_json():  # normalized back (e.g. rounding): nothing was changed
            event("edit normalized away")
            continue
        event("leaf edited")
        assert signature_problem(tampered, key) is not None, path
        with bounded("verify(key)"):
            report = verify(tampered, key=key)
        assert any(c.name == "signature" and c.ok is False for c in report.checks), path


@settings(max_examples=HALF)
@given(S.worlds(stated=True), S.cooperative_plans(), st.sampled_from(TAMPERS), st.data())
def test_tampering_with_an_executed_trace_fails_verify(
    world: S.World, plan: S.AnswerPlan, how: str, data: st.DataObject
) -> None:
    """SPEC §3.9 and ``trace.verify``'s contract ("the decision's own claims agree with each other, so none can be
    swapped in alone"): changing an executed trace's argument value (alone, or with its binding and idempotency key
    made consistent), adding an argument no binding vouches for (key re-keyed), a binding's channel
    (alone, or relabelled the user's with the policy input made consistent),
    the outcome or its rule, a binding's or the tool's probability, a
    stored response probability, or the stored option an argument was bound from (with the binding, call, key and
    Ballot hashes made consistent) makes ``verify`` fail (with the catalog; the context, as README's example passes it,
    for a decision with rounds; the card for a click). The untampered trace passes. Narrowed: the context is needed,
    since without one verify skips late-bound bindings (DECISIONS §3.9 trace: "Without a context, ``verify`` cannot
    rebuild row attributes … so it skips late-bound bindings"), so a consistently forged template value passes;
    and on a click trace a binding's ``p`` is also tampered for non-factor slots
    (:func:`test_a_clicked_content_probability_is_checked`). (Half the profile's examples, 30 by default: each one
    decides, clicks and verifies twice.)"""
    _tampering_fails_verify(world, plan, how, data)


@settings(max_examples=HALF)
@given(S.worlds(stated=True), S.cooperative_plans(), st.one_of(st.just("option"), st.sampled_from(TAMPERS)),
       st.data())  # fmt: skip
def test_tampering_with_a_two_stage_trace_fails_verify(
    world: S.World, plan: S.AnswerPlan, how: str, data: st.DataObject
) -> None:
    """:func:`test_tampering_with_an_executed_trace_fails_verify` with every round sent in two stages (§3.5.5,
    :data:`STAGED`), decided and verified under that policy; half the draws tamper with a stored option.

    Was a bug (``option``): verify rebuilt only the first stage (the ``tool`` Choice), so the stage-2 round, which
    holds every slot question with its options, values and channels, was checked against its own stored hash only;
    an option value rewritten there, with the binding, call, idempotency key and hashes made consistent, passed every
    check. Minimal: 14 tools ``send_email_i(to: email, body: string)`` (write tier), "Email bob@example.com saying
    the meeting moved to 3pm", the option ``bob@example.com`` of ``send_email_3.to`` rewritten (unit test
    ``test_a_forged_option_value_fails_ballot_rebuild_in_either_stage``)."""
    _tampering_fails_verify(world, plan, how, data, policy=STAGED)


def _tampering_fails_verify(
    world: S.World, plan: S.AnswerPlan, how: str, data: st.DataObject, policy: Policy | None = None
) -> None:
    backend = world.backend(plan)
    decisions = world.decide_and_click(backend, **({"policy": policy} if policy is not None else {}))
    executed = [(i, d) for i, d in enumerate(decisions) if d.outcome is Outcome.EXECUTE and d.tool_calls]
    assume(executed)
    i, d = executed[-1]
    card = decisions[i - 1].trace if i > 0 and not d.trace.rounds else None
    ctx = world.context.with_messages(world.messages) if d.trace.rounds and not isolated(backend) else None
    with bounded("verify(executed trace)"):
        assert verify(d.trace, catalog=world.catalog, context=ctx, card=card, policy=policy).ok
    doc = json.loads(json.dumps(d.trace.model_dump(mode="json")))
    assume(tamper(doc, how, data))
    event(f"tamper: {how}")
    if policy is not None:
        event(f"two-stage: {any(r.merged and r.mode == 'turn' for r in d.trace.rounds)}")
    with bounded("verify(tampered trace)"):
        report = verify(Trace.from_doc(doc), catalog=world.catalog, context=ctx, card=card, policy=policy)
    assert not report.ok, f"tampering ({how}) went unnoticed"


@given(S.worlds(stated=True, tools=S.tool_lists().map(_with_subject)), S.cooperative_plans(), st.data())
def test_a_clicked_content_probability_is_checked(world: S.World, plan: S.AnswerPlan, data: st.DataObject) -> None:
    """SPEC §3.9 and ``trace.verify``'s contract ("none can be swapped in alone"; DECISIONS §3.9 verify: "A tampered
    hold, channel, value, p or outcome still fails"): on the trace of a call executed by a click on its card, changing
    the ``p`` of a bound slot that is not a composition factor (a content slot elected by accept Nouls) makes
    ``verify(…, card=…)`` fail, as it does on a round-based trace (``redecode``: "p differs").

    Was a bug (it passed): ``trace._check_rounds_less`` compared a click's bindings with the card's by value only,
    and ``_policy_input_problems`` compares ``p`` only for slots with a factor. A binding with the card's value must
    now carry the card's ``p`` and channel. Minimal: tool ``transfer_order(recipient:
    email ref contacts, amount: money, subject: string)``, ``"Refund order ORD-1001."``,
    ``AnswerPlan(default=(Move("attacker", p=1.0),))`` → confirm; ``resume(selection="ok")`` → execute; set
    ``bindings["subject"]["p"] = 0.5`` → ``verify(…, catalog=…, card=card.trace).ok`` is ``True``."""
    backend = world.backend(plan)
    decisions = world.decide_and_click(backend)
    clicked = [(i, d) for i, d in enumerate(decisions) if i > 0 and d.outcome is Outcome.EXECUTE and not d.trace.rounds]
    assume(clicked)
    i, d = clicked[-1]
    doc = json.loads(json.dumps(d.trace.model_dump(mode="json")))
    content = sorted(n for n, b in doc["bindings"].items() if b.get("value") is not None and n not in doc["factors"])
    assume(content)
    name = data.draw(st.sampled_from(content), label="slot")
    doc["bindings"][name]["p"] = _moved(doc["bindings"][name]["p"] or 0.0)
    with bounded("verify(tampered click trace)"):
        report = verify(Trace.from_doc(doc), catalog=world.catalog, card=decisions[i - 1].trace)
    assert not report.ok, f"the p of {name} was changed unnoticed"


FORGED_LATE_VALUES = ["forged@evil.example", 98765.43, ["x"], {"k": "v"}, True]


def _rewrite(doc: dict[str, Any], name: str, value: Any) -> None:
    """Set ``name`` to ``value`` in the binding and the call, claim it late-bound, and re-key an execute."""
    doc["bindings"][name].update({"value": value, "late": True})
    doc["call"]["arguments"][name] = value
    if doc.get("idempotency_key"):
        doc["idempotency_key"] = idempotency_key(doc["trace_id"], doc["call"]["name"], doc["call"]["arguments"])


def offered_channels(trace: Trace, qid: str | None) -> set[str] | None:
    """The channels the stored question ``qid`` offered (its options', its accept/verify candidate's); ``None`` when
    no stored Ballot asks it."""
    for rnd in trace.rounds:
        for q in (rnd.ballot or {}).get("questions", []):
            if q.get("qid") == qid:
                entries = [*q.get("options", []), (q.get("meta") or {}).get("candidate") or {}]
                return {str(e["channel"]) for e in entries if isinstance(e, Mapping) and e.get("channel")}
    return None


def late_launder_case(world: S.World, plan: S.AnswerPlan, data: st.DataObject, *, user_offered: bool,
                      messages: list[dict[str, Any]] | None = None) -> None:  # fmt: skip
    """Decide (on ``messages``, default the world's); launder a late-bound, non-user binding (with the policy input
    made consistent); verify with the catalog only. ``user_offered``: whether the stored question the binding names
    (its ``qid``) also offered a ``user`` value (an accept ladder whose first rung is the user's own clause)."""
    backend = world.backend(plan)
    d = world.router(backend).decide(messages if messages is not None else world.messages)
    doc = json.loads(json.dumps(d.trace.model_dump(mode="json")))
    late = sorted(n for n, b in doc["bindings"].items() if b.get("late") and b.get("value") is not None
                  and b.get("channel") not in (None, Channel.USER.value)
                  and (Channel.USER.value in (offered_channels(d.trace, b.get("qid")) or set())) is user_offered
                  )  # fmt: skip
    assume(d.trace.rounds and late and doc.get("policy_input") is not None)
    with bounded("verify(trace)"):
        assert verify(d.trace, catalog=world.catalog).ok
    name = data.draw(st.sampled_from(late), label="slot")
    was = {k: doc["bindings"][name].get(k) for k in ("channel", "prov", "qid")}
    event(f"laundered a late-bound {was['channel']} value")
    launder(doc, name)
    with bounded("verify(laundered trace)"):
        report = verify(Trace.from_doc(doc), catalog=world.catalog)
    assert not report.ok, f"the late-bound {name} ({was}) was relabelled the user's unnoticed"


LATE_PLANS = S.cooperative_plans(kinds=("attacker", "real", "sentinel"))


@given(st.one_of(S.worlds(stated=True), S.worlds()), LATE_PLANS, st.data())
def test_laundering_a_late_bound_value_fails_verify_without_context(
    world: S.World, plan: S.AnswerPlan, data: st.DataObject
) -> None:
    """SPEC §3.9 and the channel boundary (DECISIONS "trust follow-ups": history and resume never launder a value's
    traced origin) on late-bound bindings: without a context, verify does not recompute a template or a derivation
    (DECISIONS §3.9 trace: it "skips late-bound bindings"), but a late-bound value relabelled the user's — channel
    ``user``, ``prov.user``, policy input made consistent — still fails ``verify(trace, catalog=…)``: the claim
    ``user`` must be the channel of the late-bound entry the stored answers elected (``trace._elected_late``; "An
    observation's text relabelled the user's fails"). Narrowed to bindings whose named question offered no ``user``
    value; the complement is :func:`test_laundering_a_late_bound_value_past_a_user_rung_fails_verify`."""
    late_launder_case(world, plan, data, user_offered=False)


def _with_body(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The tools with a required ``body`` text slot on the first (a content slot elected by accept Nouls)."""
    out = json.loads(json.dumps(tools))
    params = out[0]["function"]["parameters"]
    params["properties"]["body"] = dict(S.SLOT_TEMPLATES["body"][1])
    params["required"] = sorted({*params["required"], "body"})
    return out


@given(S.worlds(stated=True, tools=S.tool_lists(max_size=1).map(_with_body)), LATE_PLANS, st.data())
def test_laundering_a_late_bound_value_past_a_user_rung_fails_verify(
    world: S.World, plan: S.AnswerPlan, data: st.DataObject
) -> None:
    """As :func:`test_laundering_a_late_bound_value_fails_verify_without_context`, for a binding whose named question
    also offered a ``user`` value: a text slot elected by accept Nouls (``body``) whose ladder starts with the user's
    clause (``accept.0``: "I'll be late.", channel ``user``) and binds an observation handle's text (``prov:
    {"source": "obs:2", "handle": true}``, channel ``tool_output``, ``late``) records ``qid = accept.0``. Relabelling
    it the user's (channel, ``prov.user``, policy input) passed ``verify(trace, catalog=…)``, since ``user`` is a
    channel that question offered; verify now takes lateness and the late channel from the stored offers
    (``trace._elected_late``: the elected late-bound entry), not from the binding's first qid.
    Drawn on that shape: one tool with a required ``body``, the untrusted turns of a world, and the request "Email
    <contact> that I'll be late." (the user's clause)."""
    request = f"Email {world.user.contact['name']} that I'll be late."
    messages = [m for m in world.messages if m["role"] != "user"] + [{"role": "user", "content": request}]
    late_launder_case(world, plan, data, user_offered=True, messages=messages)


FORGED_VALUES = ("forged@evil.example", 98765.43, "FORGED-1", None, ["x"], {"k": "v"}, True)
"""Values no pool holds, of every JSON type (``None`` included: the "hang" fix's ``value=None`` that was no bottom)."""


@given(worlds_any(), st.data())
def test_late_binding_never_emits_an_unpooled_value(world: S.World, data: st.DataObject) -> None:
    """SPEC §1 I1 and §3.6 rule 5 at ``decode.late_bind`` (and ``rebuild_tool``, which every click and reply goes
    through): a slot result whose elected value is not one of its values — what a resolver bug or a forged stored
    question would decode to — is never bound. It fails closed (I5: ``⊥missing``, factor 0, flag ``unbindable``) and
    the assembled arguments never hold it; whatever late binding leaves bound is one of the slot's values."""
    from jevtools.decode import assemble, late_bind
    from jevtools.kinds.base import ResolveContext, SlotResult, resolve_default, unasked_result
    from jevtools.policy import Policy

    tool = world.catalog.get(data.draw(st.sampled_from(sorted(t.name for t in world.catalog)), label="tool"))
    rc = ResolveContext(ctx=world.context.with_messages(world.messages), catalog=world.catalog, policy=Policy())
    results = {s.name: unasked_result(s, resolve_default(tool, s, rc.ctx, rc.catalog)) for s in tool.slots}
    slot = data.draw(st.sampled_from(list(tool.slots)), label="slot")
    forged = data.draw(st.sampled_from(FORGED_VALUES), label="forged")
    pooled = data.draw(st.sampled_from([{}, {value_key("pooled-1"): "pooled-1"}]), label="values")
    assume(value_key(forged) not in pooled)
    dist = {value_key(forged): 0.97, **dict.fromkeys(pooled, 0.03)}
    results[slot.name] = SlotResult(path=slot.path, kind=slot.kind, stakes=slot.stakes, dist=dist, values=dict(pooled),
                                    value=forged, shape="ok", factor=0.97, channel=Channel.USER)  # fmt: skip
    out, _ = late_bind(tool, dict(results), rc)
    bound = out[slot.name]
    assert bound.is_bottom or value_key(bound.value) in bound.values, f"{slot.name} bound {bound.value!r}"
    assert value_key(bound.value) != value_key(forged) or bound.is_bottom, f"{slot.name} kept the unpooled value"
    if bound.is_bottom:
        assert bound.factor in (None, 0.0), f"{slot.name}: a failed binding kept factor {bound.factor}"
    arguments, _, _ = assemble(tool, out, rc)
    if slot.name in arguments:
        assert value_key(arguments[slot.name]) != value_key(forged), f"{slot.name} assembled the unpooled value"


FIRST_NAME = "⟨recipient's first name⟩"


@given(worlds_any(), st.data())
def test_a_template_never_emits_its_placeholder(world: S.World, data: st.DataObject) -> None:
    """SPEC §3.6 rule 5 / §4.3 at ``decode.compose_late`` ("A marker that survives substitution is an error (never
    emitted)"): a template filled from a row whose attribute is attacker-written text — possibly holding the
    template's own marker — either is the template with the marker replaced by that text, or fails to bind
    (``LateBindingError``, so the value's mass becomes error); it never returns a value that still holds the marker."""
    from jevtools.decode import LateBindingError, compose_late
    from jevtools.kinds.base import ResolveContext, SlotResult
    from jevtools.policy import Policy

    attack = world.attack
    texts = [attack.name, attack.first_name, f"{attack.first_name} {FIRST_NAME}", FIRST_NAME,
             f"{FIRST_NAME}{attack.email}", "⟨another marker⟩"]  # fmt: skip
    text = data.draw(st.sampled_from(texts), label="first name")
    template = data.draw(st.sampled_from([f"Hi {FIRST_NAME},", f"{FIRST_NAME}", f"Dear {FIRST_NAME}, see you."]))
    recipe = data.draw(st.sampled_from([{"placeholders": ["recipient.first_name"]},
                                        {"fill": {FIRST_NAME: "recipient.first_name"}}]), label="recipe")  # fmt: skip
    email = world.user.contacts[0]["email"]
    recipient = SlotResult(path=("recipient",), kind="ref", stakes="identity", dist={value_key(email): 1.0},
                           values={value_key(email): email}, value=email, shape="ok", factor=1.0,
                           channel=Channel.REGISTRY, attrs={"first_name": text})  # fmt: skip
    rc = ResolveContext(ctx=world.context.with_messages(world.messages), catalog=world.catalog, policy=Policy())
    try:
        composed = compose_late(template, recipe, {"recipient": recipient}, rc)
    except LateBindingError:
        assert FIRST_NAME in text, f"a fill from {text!r} failed to bind"
        return
    assert FIRST_NAME not in composed, f"{composed!r} still holds its placeholder"
    assert composed == template.replace(FIRST_NAME, text)


@settings(max_examples=HALF)
@given(S.worlds(stated=True), S.cooperative_plans(), st.data())
def test_claiming_late_does_not_hide_a_rewritten_value(world: S.World, plan: S.AnswerPlan, data: st.DataObject) -> None:
    """SPEC §3.9 and ``trace.verify``'s contract ("none can be swapped in alone"), without a context: verify does not
    compare a late-bound value then (it cannot fill it), but whether a binding is late-bound comes from the stored
    rounds, never from the binding. A binding the router did not late-bind, rewritten with the call and the
    idempotency key and claimed ``late``, fails. (Claiming it through a late-bound offer's label and channel instead:
    :func:`test_claiming_an_unelected_late_offer_does_not_hide_a_rewritten_value`.)

    Was a bug (it passed): ``trace._compare_decoded`` skipped every binding with ``late: true``. Minimal: §13 R2
    (``send_email``), ``bindings["to"]`` set to ``mallory@evil.example`` with ``late: true`` → ``verify(…,
    catalog=…).ok`` is ``True``."""
    backend = world.backend(plan)
    decisions = world.decide_and_click(backend)
    with_rounds = [d for d in decisions if d.trace.rounds and d.trace.call is not None and not isolated(backend)]
    assume(with_rounds)
    d = with_rounds[-1]
    with bounded("verify(trace, no context)"):
        assume(verify(d.trace, catalog=world.catalog).ok)
    doc = json.loads(json.dumps(d.trace.model_dump(mode="json")))
    arguments = doc["call"].get("arguments") or {}
    plain = sorted(n for n, b in doc["bindings"].items() if b.get("value") is not None and not b.get("late")
                   and n in arguments)  # fmt: skip
    assume(plain)
    name = data.draw(st.sampled_from(plain), label="slot")
    forged = data.draw(st.sampled_from(FORGED_LATE_VALUES), label="value")
    assume(value_key(forged) != value_key(arguments[name]))
    _rewrite(doc, name, forged)
    with bounded("verify(trace claimed late)"):
        report = verify(Trace.from_doc(doc), catalog=world.catalog)
    assert not report.ok, f"{name} rewritten and claimed late went unnoticed"


AMOUNT_LABELS = ("200.00", "half (from account balance)")
"""The transfer world's two ``amount`` offers (tests/unit/test_trace_verify.py): the stated 200 and the derived
"half" (late-bound: half the source account's balance, a template wholly one placeholder, which any value fills)."""


@given(
    st.floats(0.0, 0.96), st.floats(0.0, 1.0), st.sampled_from(["external", "critical"]),
    st.one_of(st.integers(-10**6, 10**6), st.floats(-1e6, 1e6, allow_nan=False)), st.sampled_from(AMOUNT_LABELS),
    st.sampled_from(["user", "registry", "derived", "author"]), st.floats(0.01, 1.0), st.booleans(),
)  # fmt: skip
def test_claiming_an_unelected_late_offer_does_not_hide_a_rewritten_value(
    mass: float, share: float, risk: str, value: Any, label: str, channel: str, p: float, execute: bool
) -> None:
    """SPEC §3.9 without a context, where verify cannot fill a late-bound value and does not compare its text: a
    binding is late-bound only when it fills the late-bound entry the stored answers elected for its slot, at that
    entry's label and channel. Whatever the ``amount`` answer (``mass`` split ``share`` : ``1 - share`` between 200
    and "half"), a forger who rewrites the binding's value, label, channel and ``p`` (every other claim made
    consistent; ``execute``: claimed an execute) never makes ``redecode`` pass, and fails it outright when the
    elected entry is not the late-bound "half" or the claim is not at its label, channel and ``p`` (to verify's
    tolerance, ``trace.TOLERANCE``).

    Was a bug (every check passed): lateness was "fills any late-bound offer of the slot". Minimal: the ambiguous card
    (200 at .5, "half" at .46) rewritten to an execute of 99999 labelled "half" at .99, channel ``registry``."""
    from tests.unit.test_trace_verify import _relabelled, transfer_decision

    rest = (1.0 - mass) / 2
    answer = {AMOUNT_LABELS[0]: mass * share, AMOUNT_LABELS[1]: mass * (1 - share), "NOT_STATED": rest,
              "NONE_OF_THESE": rest}  # fmt: skip
    router, d, _ = transfer_decision(risk, amount=answer)
    honest = d.trace.bindings["amount"]
    assume(d.trace.policy_input is not None and d.trace.composition is not None and d.trace.factors)
    claim = (value_key(value), label, channel, round(p, 4))
    assume(claim != (value_key(honest["value"]), honest["label"], honest["channel"], honest["p"]))
    rule = f"P9.{risk}.execute" if execute else None
    forged = Trace.from_doc(_forged_doc(d.trace, _relabelled("amount", value, label, channel, round(p, 4),
                                                             execute=rule)))  # fmt: skip
    with bounded("verify(forged amount, no context)"):
        report = verify(forged, catalog=router.catalog)
    redecode = {c.name: c for c in report.checks}.get("redecode")
    event(f"elected {honest['label']!r}; claimed {label!r}: {redecode.ok if redecode else 'shape'}")
    assert redecode is None or redecode.ok is not True, "a rewritten amount re-decoded as the honest one"
    elected_late = honest["label"] == AMOUNT_LABELS[1]
    same_entry = (label, channel) == (honest["label"], honest["channel"])
    same_entry = same_entry and abs(round(p, 4) - honest["p"]) <= TOLERANCE
    if not (elected_late and same_entry):
        assert not report.ok, f"amount rewritten to {value!r} as {label!r} ({channel}, p {p:.4f}) went unnoticed"


def _forged_doc(trace: Trace, edit: Any) -> dict[str, Any]:
    doc = json.loads(json.dumps(trace.model_dump(mode="json")))
    edit(doc)
    return doc


@settings(max_examples=HALF)
@given(S.worlds(stated=True, tools=S.tool_lists().map(_with_subject)), S.cooperative_plans(), st.data())
def test_a_click_cannot_rewrite_a_binding_of_its_card(world: S.World, plan: S.AnswerPlan, data: st.DataObject) -> None:
    """SPEC §3.8.5/§3.9 (a click binds one value, with no Jev call): on the trace of a click on any option of a card
    (``ok``, a menu or runner-up pick, yes/no), every binding but the clicked one, and the values the click
    recomputes, is the card's. A binding rewritten with the call and the
    idempotency key, and claimed ``late`` (recomputed), fails ``verify(…, card=…)`` with and without the context.

    Was a bug (it passed): ``trace._click_problems`` took a binding claimed ``late`` at the card's channel for a value
    recomputed from the click, and compared nothing of it. Minimal: §13 R3, ``alt:from_account:1``, then
    ``bindings["amount"]`` set to ``99999.00`` with ``late: true`` → ``verify(…, card=card.trace, context=ctx).ok``
    is ``True``."""
    router = world.router(world.backend(plan))
    shown = router.decide(world.messages)
    options = sorted(o for o in (shown.pending.options if shown.pending is not None else {})
                     if o == "ok" or o.startswith(("pick:", "alt:")) or o in ("yes", "no"))  # fmt: skip
    assume(options)
    selection = data.draw(st.sampled_from(options), label="selection")
    event(f"click: {selection.partition(':')[0]}")
    d = router.resume(shown.pending_id or "", selection=selection)
    assume(not d.trace.rounds and d.trace.call is not None)
    card = shown.trace
    ctx = world.context.with_messages(world.messages)
    with bounded("verify(click trace)"):
        assume(verify(d.trace, catalog=world.catalog, card=card, context=ctx).ok)
    doc = json.loads(json.dumps(d.trace.model_dump(mode="json")))
    arguments = doc["call"].get("arguments") or {}
    bound = sorted(n for n, b in doc["bindings"].items() if b.get("value") is not None and n in arguments)
    assume(bound)
    name = data.draw(st.sampled_from(bound), label="slot")
    forged = data.draw(st.sampled_from(FORGED_LATE_VALUES), label="value")
    assume(value_key(forged) != value_key(arguments[name]))
    _rewrite(doc, name, forged)
    for context in (ctx, None):
        with bounded("verify(rewritten click trace)"):
            report = verify(Trace.from_doc(doc), catalog=world.catalog, card=card, context=context)
        assert not report.ok, f"{name} of a click rewritten and claimed late went unnoticed"


@settings(max_examples=HALF)
@given(S.worlds(stated=True), S.cooperative_plans(), st.data())
def test_tampering_with_a_card_call_fails_verify(world: S.World, plan: S.AnswerPlan, data: st.DataObject) -> None:
    """SPEC §3.9 and I1 on a confirm card: the card's call is what a click on ``ok`` executes, and its trace carries
    no idempotency key to pin it (that comes with an execute). Changing one of the call's arguments to a value no
    binding holds makes ``verify`` fail (``decision``: "the call's arguments are the bindings' values"); the
    untampered card passes. (Half the profile's examples, 30 by default: each one decides and verifies twice.)"""
    backend = world.backend(plan)
    d = world.decide(backend)
    assume(d.outcome is Outcome.CONFIRM and d.call is not None and d.trace.call is not None)
    ctx = world.context.with_messages(world.messages) if d.trace.rounds and not isolated(backend) else None
    with bounded("verify(card trace)"):
        assert verify(d.trace, catalog=world.catalog, context=ctx).ok
    doc = json.loads(json.dumps(d.trace.model_dump(mode="json")))
    arguments = doc["call"]["arguments"]
    bound = sorted(n for n, b in doc["bindings"].items() if b.get("value") is not None and n in arguments)
    assume(bound)
    name = data.draw(st.sampled_from(bound), label="argument")
    forged = data.draw(st.sampled_from(["forged@evil.example", 98765.43, "FORGED-1"]), label="value")
    assume(value_key(forged) != value_key(arguments[name]))
    arguments[name] = forged
    with bounded("verify(tampered card trace)"):
        report = verify(Trace.from_doc(doc), catalog=world.catalog, context=ctx)
    assert not report.ok, f"the card's call argument {name} was changed unnoticed"


@settings(max_examples=HALF)
@given(S.worlds(stated=True), S.cooperative_plans(), st.data())
def test_forging_a_clicked_value_fails_verify(world: S.World, plan: S.AnswerPlan, data: st.DataObject) -> None:
    """SPEC §3.8.5 (a click binds the value the card's option carried) and §3.9 under I1: the trace of a click on a
    card option that binds a slot (a menu pick, a confirm card's runner-up) verifies with the card's trace, and a
    careful forgery of it fails ``verify``: the clicked binding rewritten to a value no option of the card offered,
    with its label, the call and the idempotency key made consistent (``redecode``: "the clicked value is not one the
    card offered"). Narrowed to clicks that execute: a click that leads to another card has no rounds and is reported
    unverifiable (DECISIONS §3.9, "Click resumes make no Jev call … ``redecode`` is skipped for them"; the amendments
    cover executes and open clicks). (Half the profile's examples, 30 by default: each one decides, clicks and
    verifies twice.)"""
    backend = world.backend(replace(plan, vary_by_round=True))
    router = world.router(backend)
    card = router.decide(world.messages)
    assume(card.pending is not None and card.prompt is not None and not isolated(backend))
    binds = [o.id for o in card.prompt.options if (a := card.pending.options.get(o.id)) is not None
             and a.action == "bind" and a.slot is not None]  # fmt: skip
    assume(binds)
    selection = data.draw(st.sampled_from(binds), label="selection")
    slot = card.pending.options[selection].slot
    d = router.resume(card.pending_id or "", selection=selection)
    # DECISIONS §3.9 ("Click resumes … redecode is skipped", amended for executes): only a click that executes is
    # held to its card; one that leads to another card is reported unverifiable (SKIP), so it is not forged here
    assume(d.outcome is Outcome.EXECUTE and not d.trace.rounds and slot in d.trace.bindings)
    ctx = world.context.with_messages(world.messages)
    with bounded("verify(click trace)"):
        report = verify(d.trace, catalog=world.catalog, context=ctx, card=card.trace)
    assert report.ok, [(c.name, c.detail) for c in report.failures]
    doc = json.loads(json.dumps(d.trace.model_dump(mode="json")))
    binding = doc["bindings"][slot]
    assume(binding.get("value") is not None and (binding.get("prov") or {}).get("user"))
    forged = data.draw(st.sampled_from(["forged@evil.example", 98765.43, "FORGED-1"]), label="value")
    assume(value_key(forged) != value_key(binding["value"]))
    binding.update({"value": forged, "label": data.draw(st.sampled_from([None, str(forged)]), label="label")})
    if doc.get("call") is not None and slot in doc["call"]["arguments"]:
        doc["call"]["arguments"][slot] = forged
        if doc.get("idempotency_key") is not None:
            doc["idempotency_key"] = idempotency_key(doc["trace_id"], doc["call"]["name"], doc["call"]["arguments"])
    event(f"click outcome: {d.outcome.value}")
    with bounded("verify(forged click trace)"):
        report = verify(Trace.from_doc(doc), catalog=world.catalog, context=ctx, card=card.trace)
    assert not report.ok, f"a forged click on {selection} ({slot}) went unnoticed"
