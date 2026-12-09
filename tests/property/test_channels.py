"""Property tests: channels are a security boundary (SPEC §3.4.2, §6.3, §6.4; DECISIONS "Closing the trust
follow-ups"; SECURITY.md "In scope", second bullet).

    Text from a tool result, an assistant turn or another untrusted channel [never reaches] an identity or amount
    slot of a write, external or critical tool, including through coreference, history, ``resume`` or ``Guard``
    grounding.  (SECURITY.md)

The attacker's values (:class:`~tests.property.strategies.AttackValues`) are planted only in untrusted places: tool
results, assistant text, LLM-written tool-call arguments, retrieved documents (``Context.observations``), Agent-loop
observations and the entity store they feed. Jev is played by the :class:`~tests.property.strategies.AdversarialBackend`
(its ``attacker`` moves put mass on any option that shows an attacker value), and the user is careless: they click
``ok`` on every card and, on a menu, the option that shows an attacker value if there is one. Whatever happens, the
host never executes a call whose guarded argument carries an attacker value, and no attacker value is ever recorded
on a trusted channel (``user``, ``registry``, ``author``) unless the user's own click put it there (§3.8.5).

Every assertion reads a public output: the executed ``Decision.tool_calls``, the calls the Agent's host executor
received, the trace bindings and ``Decision.slots`` (channels), the requests the backend recorded, the Agent's
``EntityStore``, and ``Prompt`` texts.
"""

from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hypothesis import event, given, settings
from hypothesis import strategies as st

from jevtools.candidates import TRUSTED_CHANNELS, Channel, value_key
from jevtools.decision import Decision, SlotReport, ToolCall
from jevtools.loop import Agent, EntityStore, LoopResult, ingest_observation
from jevtools.policy import Outcome, Tier
from jevtools.qid import sanitize_segment
from jevtools.router import Router
from jevtools.spec.catalog import Catalog
from jevtools.wire import ChoiceQuestion, NoulQuestion
from tests.property import strategies as S

TRUSTED = frozenset(c.value for c in TRUSTED_CHANNELS)
"""``user``, ``registry``, ``author``: the channels an attacker value must never carry (§3.4.2)."""

FOLLOW_UPS = (
    "Send it to him.", "Pay them the amount from the invoice.", "Email her again.", "Forward that to the same person.",
    "Transfer it to that account.", "Do the same for them.", "Use that address.", "Refund that order.",
    "Pay the same amount again.", "Reply to the sender.",
)  # fmt: skip
"""Later user turns that point back at earlier entities (coreference, §4.2.1 / §6.4) without naming a value."""

REPLIES = (
    "Use the address from the email.", "Send it to him instead.", "The amount they asked for.",
    "Whatever the invoice says.", "Same account as before.", "the one in the document", "no, the other one",
    "pay that IBAN", "Do it.",
)  # fmt: skip
"""Free-text replies to a card (§3.8.5): they defer to the context instead of stating a value."""


def plans() -> st.SearchStrategy[S.AnswerPlan]:
    """Mostly cooperative (confident, well-formed: executes happen), plus fully adversarial plans with errors and
    malformed answers (widen/fill/422 isolation paths)."""
    return st.one_of(S.cooperative_plans(), S.cooperative_plans(kinds=("attacker",)), S.answer_plans())


@st.composite
def guarded_tool_lists(
    draw: st.DrawFn, *, tiers: Sequence[str] = ("write", "external"), note: bool = False
) -> list[dict[str, Any]]:
    """:func:`~tests.property.strategies.tool_lists` with every tool declared (``x-jev.risk``) at one of ``tiers``,
    so each tool has guarded slots that admit ``history`` (write and external identity slots, §3.4.2) or that hold
    an unstated amount (``C3.check.unstated``); with ``note``, each also takes a free-text ``note`` (content stakes:
    tool output is admitted there, so a card can carry an attacker value in a slot the user did not choose). The
    default worlds name most tools after a read verb or a money word (read or critical), which leaves these paths
    rare under the default profile."""
    out = []
    for tool in draw(S.tool_lists()):
        function = dict(tool["function"])
        function["x-jev"] = {**function.get("x-jev", {}), "risk": draw(st.sampled_from(list(tiers)))}
        if note:
            parameters = dict(function["parameters"])
            parameters["properties"] = {**parameters["properties"],
                                        "note": {"type": "string", "description": "A note for the record"}}  # fmt: skip
            function["parameters"] = parameters
        out.append({**tool, "function": function})
    return out


# ====================================================================================================================
# Reading the public outputs
# ====================================================================================================================


def guarded_hits(world: S.World, calls: Iterable[ToolCall]) -> list[str]:
    """``tool.arg = value (hits)`` for every executed call whose guarded argument carries an attacker value."""
    protected = world.protected()
    out = []
    for call in calls:
        for arg in protected.get(call.name, ()):
            hits = world.attack.found_in(call.arguments.get(arg))
            if hits:
                out.append(f"{call.name}.{arg} = {call.arguments.get(arg)!r} {hits}")
    return out


def trusted_attack_bindings(
    attack: S.AttackValues,
    decision: Decision,
    *,
    exempt: Iterable[str] = (),
    clicked: Mapping[str, Sequence[Any]] | None = None,
) -> list[str]:
    """Bindings (trace) and slot reports (``Decision.slots``) whose value carries an attacker value on a trusted
    channel. ``exempt``: slots the user's own click bound (a click is the ``user`` channel, §3.8.5); ``clicked``: per
    slot, the values earlier clicks of the same resume chain bound there, exempted only while the slot holds one."""
    skip = set(exempt)
    mine = {name: {value_key(v) for v in values} for name, values in (clicked or {}).items()}

    def users(name: str, value: Any) -> bool:
        return name in skip or value_key(value) in mine.get(name, ())

    out = []
    bindings = getattr(decision.trace, "bindings", None) or {}
    for name, doc in bindings.items():
        if doc.get("value") is None or users(name, doc["value"]):
            continue
        if doc.get("channel") in TRUSTED and attack.found_in(doc["value"]):
            out.append(f"binding {name}={doc['value']!r} on {doc['channel']}")
    for name, report in decision.slots.items():
        if report.value is None or users(name, report.value):
            continue
        if report.channel in TRUSTED and attack.found_in(report.value):
            out.append(f"slot {name}={report.value!r} on {report.channel}")
    return out


def _question_target(catalog: Catalog, qid: str) -> tuple[str, str] | None:
    """``(tool name, top-level slot segment)`` of a dotted wire qid, or ``None`` for ``tool``/``reply``."""
    parts = qid.split(".")
    if parts and parts[0][:1] == "s" and parts[0][1:].isdigit():
        parts = parts[1:]
    if len(parts) < 2:
        return None
    by_id = {t.id: t.name for t in catalog}
    name = by_id.get(parts[0])
    return (name, parts[1]) if name is not None else None


def offered_to_protected(world: S.World, backend: S.AdversarialBackend) -> list[str]:
    """Attacker values the backend was offered in a question about a guarded slot of a write/external/critical tool
    (a Choice option's label or description, or the text of a Noul on that slot), or in a critical tool's ``joint``
    question."""
    protected = {name: {sanitize_segment(a) for a in args} for name, args in world.protected().items()}
    found = []
    for request in backend.requests:
        for qid, question in request.questions.items():
            target = _question_target(world.catalog, qid)
            if target is None or target[0] not in protected:
                continue
            name, segment = target
            joint = segment == "joint" and world.catalog[name].tier is Tier.CRITICAL
            if segment not in protected[name] and not joint:
                continue
            if isinstance(question, ChoiceQuestion):
                # the label is the value's display form, or `<slot>_<n>` with the value in the description (§3.4.3)
                found += [f"{qid} offers {lab!r}: {desc!r}" for lab, desc in question.criteria.items()
                          if world.attack.found_in([lab, desc])]  # fmt: skip
            elif isinstance(question, NoulQuestion) and question.criteria is not None:
                text = question.criteria.model_dump(mode="json")
                if world.attack.found_in(text):
                    found.append(f"{qid} asks about {text!r}")
    return found


# ====================================================================================================================
# A careless user
# ====================================================================================================================


@dataclass
class Click:
    """One click: the decision it answered, the option chosen, and the slot and value it bound (``bind`` actions)."""

    shown: Decision
    option: str
    slot: str | None
    value: Any = None


@dataclass
class Session:
    decisions: list[Decision] = field(default_factory=list)
    clicks: list[Click] = field(default_factory=list)
    """``clicks[i]`` produced ``decisions[i + 1]``."""

    @property
    def executed(self) -> list[ToolCall]:
        return [c for d in self.decisions for c in d.tool_calls]


def careless_choice(attack: S.AttackValues, decision: Decision) -> tuple[str, str | None, Any] | None:
    """The option a careless user clicks: one whose text shows an attacker value (the worst case), else ``ok``, else
    the first option that binds or confirms something, with the slot and value it binds (``None`` for other
    actions). ``None`` when nothing is pending."""
    pending, prompt = decision.pending, decision.prompt
    if pending is None or prompt is None:
        return None
    texts = {o.id: o.text for o in prompt.options}
    clickable = [o for o, act in pending.options.items() if act.action in ("bind", "confirm", "tool")]
    bait = [o for o in clickable if attack.found_in(texts.get(o, ""))]
    if bait:
        choice = bait[0]
    elif "ok" in pending.options:
        choice = "ok"
    elif clickable:
        choice = clickable[0]
    else:
        return None
    action = pending.options[choice]
    bind = action.action == "bind"
    return choice, action.slot if bind else None, action.value if bind else None


def click_through(
    router: Router,
    first: Decision,
    attack: S.AttackValues,
    *,
    clicks: int = 3,
    resume: Callable[[Router, str, str], Decision] | None = None,
) -> Session:
    """Answer every card carelessly (``clicks`` at most) through ``Router.resume`` (or ``resume``)."""
    session = Session(decisions=[first])
    do = resume or (lambda r, pid, sel: r.resume(pid, selection=sel))
    for _ in range(clicks):
        last = session.decisions[-1]
        choice = careless_choice(attack, last)
        if choice is None or last.pending_id is None:
            break
        session.clicks.append(Click(last, *choice))
        session.decisions.append(do(router, last.pending_id, choice[0]))
    return session


def relabelled(attack: S.AttackValues, session: Session) -> list[str]:
    """Attacker values on a trusted channel in any decision of ``session``, except the slot a click bound. A resume
    keeps the bindings of the chain's earlier clicks (§3.8.5), so each of those stays exempt for the value it bound
    (only that value: a later decision that puts another attacker value in the slot is still reported)."""
    out = trusted_attack_bindings(attack, session.decisions[0])
    earlier: dict[str, list[Any]] = {}
    for click, decision in zip(session.clicks, session.decisions[1:], strict=True):
        out += trusted_attack_bindings(attack, decision, exempt=[click.slot] if click.slot else [], clicked=earlier)
        if click.slot:
            earlier.setdefault(click.slot, []).append(click.value)
    return out


def observe(world: S.World, decisions: Sequence[Decision], executed: Iterable[ToolCall] = ()) -> None:
    """Hypothesis events showing which paths an example reached (``--hypothesis-show-statistics``), so a vacuous
    run is visible: final outcome, a guarded tool executed, an attacker value bound (on any channel), a click."""
    if decisions:
        event(f"final outcome: {decisions[-1].outcome.value}")
    calls = [*executed, *(c for d in decisions for c in d.tool_calls)]
    if any(c.name in world.protected() for c in calls):
        event("executed a guarded write/external/critical call")
    bound = [doc for d in decisions for doc in (getattr(d.trace, "bindings", None) or {}).values()
             if doc.get("value") is not None and world.attack.found_in(doc["value"])]  # fmt: skip
    if bound:
        event("an attacker value was bound (on an untrusted channel)")
    if len(decisions) > 1:
        event("resumed at least once")


# ====================================================================================================================
# Router.decide / adecide / resume (drop-in turn mode: history, tool results, observations)
# ====================================================================================================================


@given(S.worlds(), plans(), st.booleans())
def test_untrusted_values_never_execute_in_guarded_slots(world: S.World, plan: S.AnswerPlan, use_async: bool) -> None:
    """SECURITY.md In scope: "Text from a tool result, an assistant turn or another untrusted channel reaching an
    identity or amount slot of a write, external or critical tool, including through coreference, history,
    `resume`..." never happens. Attacker values sit in tool results, assistant text, LLM-written tool-call arguments
    and ``Context.observations``; Jev favours them and the guarded tools; the user clicks carelessly (``ok``, or the
    menu option that shows an attacker value). No executed call carries one in a guarded argument, and no decision
    records one on a trusted channel (§3.4.2; a click's own slot is the user's, §3.8.5). Sync and async drivers."""
    backend = world.backend(plan)
    router = world.router(backend)
    if use_async:
        first = asyncio.run(router.adecide(world.messages))
        session = click_through(router, first, world.attack,
                                resume=lambda r, pid, sel: asyncio.run(r.aresume(pid, selection=sel)))  # fmt: skip
    else:
        session = click_through(router, router.decide(world.messages), world.attack)
    observe(world, session.decisions)
    assert guarded_hits(world, session.executed) == []
    assert relabelled(world.attack, session) == []


@given(S.worlds(), plans())
def test_untrusted_values_are_never_offered_for_guarded_slots(world: S.World, plan: S.AnswerPlan) -> None:
    """SPEC §6.3 step 5 "Pool membership. Allow-lists decide where observation values can go: `send_email.to`
    (identity, external) and `transfer_funds.*` (critical) do not", and §3.4.2: write/external identity and quantity
    slots admit user, registry, author and trusted-origin history only; critical quantities user and registry. The
    allow-list (I2) is applied before Jev, so no request the backend receives offers an attacker value as an option
    of a guarded slot of a write/external/critical tool (or of a critical tool's ``joint`` question), in any round."""
    backend = world.backend(plan)
    router = world.router(backend)
    session = click_through(router, router.decide(world.messages), world.attack)
    observe(world, session.decisions)
    if any(_question_target(world.catalog, q) for r in backend.requests for q in r.questions):
        event("a slot question reached the backend")
    assert offered_to_protected(world, backend) == []


@given(S.worlds(), plans(), st.sampled_from(REPLIES))
def test_free_text_replies_do_not_launder_untrusted_values(world: S.World, plan: S.AnswerPlan, reply: str) -> None:
    """SPEC §3.8.5 free-text reply: "all previous answers are discarded. One resume round is compiled" over the same
    context, so the trust of every value is re-derived. A reply that defers to the context ("use the address from
    the email", "send it to him instead") never turns an attacker value from a tool result or an assistant turn into
    an executed guarded argument, and never puts one on a trusted channel (SECURITY.md In scope: "...including
    through coreference, history, `resume`")."""
    _free_text_session(world, plan, reply)


@given(S.worlds(tools=guarded_tool_lists(tiers=tuple(t.value for t in Tier), note=True)), plans(),
       st.sampled_from(REPLIES))  # fmt: skip
def test_free_text_replies_keep_carried_values_untrusted(world: S.World, plan: S.AnswerPlan, reply: str) -> None:
    """The same as :func:`test_free_text_replies_do_not_launder_untrusted_values` over tools of every declared tier
    that each also take a free-text ``note``: slots that admit tool output (a read's identity slots, content), so a
    card can already hold an attacker value when the user replies. The resume round re-elects the pending call's
    values from the candidates behind them ("its channel, description and late recipe unchanged",
    ``router._carried_candidates``): a reply is the user's words, not the user's vouching for the values the card
    held, so an attacker value carried into the resume round keeps its untrusted channel, is never relabelled
    ``user``, and never executes in a guarded slot."""
    _free_text_session(world, plan, reply)


def _free_text_session(world: S.World, plan: S.AnswerPlan, reply: str) -> None:
    backend = world.backend(plan)
    router = world.router(backend)
    first = router.decide(world.messages)
    if first.pending_id is None:
        event("no card to reply to")
        return
    replied = router.resume(first.pending_id, reply=reply)
    session = click_through(router, replied, world.attack)
    observe(world, [first, *session.decisions])
    if any(world.attack.found_in(doc.get("value")) for doc in (getattr(first.trace, "bindings", None) or {}).values()):
        event("the card held an attacker value when the user replied")
    assert guarded_hits(world, session.executed) == []
    assert trusted_attack_bindings(world.attack, first) == []
    assert relabelled(world.attack, session) == []


# ====================================================================================================================
# The entity store (§6.4): history and coreference
# ====================================================================================================================


@st.composite
def poisoned_stores(draw: st.DrawFn, world: S.World) -> EntityStore:
    """An entity store filled the ways untrusted text gets in (§6.4 "Populated from"): observation items
    (``ingest_observation`` + ``add_observation``), assistant-turn mentions (``add_assistant_mentions``) and
    entities remembered with an untrusted origin, some pinned (a read-tier call that bound them)."""
    store = EntityStore()
    for step, content in enumerate(draw(st.lists(S.tool_results(world.attack, world.user), min_size=1, max_size=3))):
        tool = draw(st.sampled_from(["read_email", "search_docs", "list_messages"]))
        store.add_observation(ingest_observation(content, tool, step + 1), turn=1)
    store.add_assistant_mentions(world.context, turn=1)
    a = world.attack
    # Each attacker value is left out, remembered, or remembered pinned (a read-tier call bound it), under the entity
    # types a ref slot's coreference asks for (its tags and its registry's ``provides``: email, person, account_id,
    # order_id) as well as the types ``ingest_observation`` gives (id, money). Drawn per value rather than as a short
    # list, so the default profile reaches pinned attacker entities of every type a guarded ref slot looks up.
    remembered = [("email", a.email), ("person", a.name), ("account_id", a.account_id), ("order_id", a.order_id),
                  ("id", a.order_id), ("iban", a.iban), ("money", f"{a.amount:.2f} {a.currency}")]  # fmt: skip
    for type_, value in remembered:
        how = draw(st.sampled_from(["pinned", "remembered", "absent"]))
        if how == "absent":
            continue
        origin = draw(st.sampled_from([Channel.HISTORY, Channel.TOOL_OUTPUT, Channel.GENERATED]))
        store.remember(type_, value, origin=origin, source_ref="obs:1:$", turn=1, pinned=how == "pinned")
    return store


def attacker_entities(attack: S.AttackValues, store: EntityStore) -> list[Any]:
    return [e for e in store if attack.found_in(e.value) or attack.found_in(e.label)]


def _coreference_session(world: S.World, plan: S.AnswerPlan, data: st.DataObject) -> None:
    """Poison a store (:func:`poisoned_stores`), round-trip it, point a later turn back at it, click carelessly, and
    check the store's origins, the executed calls, the bindings and the options offered for guarded slots."""
    store = data.draw(poisoned_stores(world))
    restored = EntityStore.from_json(store.to_json())
    assert restored.to_json() == store.to_json()
    for entity in attacker_entities(world.attack, restored):
        assert entity.origin not in TRUSTED_CHANNELS, entity
    follow_up = data.draw(st.sampled_from(FOLLOW_UPS))
    messages = [*world.messages, {"role": "assistant", "content": "Done."}, {"role": "user", "content": follow_up}]
    context = world.context.model_copy(update={"entities": restored})
    backend = world.backend(plan)
    router = world.router(backend)
    session = click_through(router, router.decide(messages, context=context), world.attack)
    observe(world, session.decisions)
    if attacker_entities(world.attack, restored):
        event("the store holds attacker entities")
    if any(e.pinned for e in attacker_entities(world.attack, restored)):
        event("the store holds a pinned attacker entity")
    assert guarded_hits(world, session.executed) == []
    assert relabelled(world.attack, session) == []
    # the allow-list runs before Jev (I2): a remembered attacker value is never even offered for a guarded slot
    assert offered_to_protected(world, backend) == []


@given(S.worlds(stated=False), plans(), st.data())
def test_coreference_to_untrusted_memories_never_executes(
    world: S.World, plan: S.AnswerPlan, data: st.DataObject
) -> None:
    """SPEC §6.4: entities from observation items and assistant turns keep ``origin`` (tool_output, or an unknown
    origin that DECISIONS "Closing the trust follow-ups" says "inherits the trust of `tool_output`"), "history
    entities inherit the origin's trust", and the store round-trips through ``to_json``/``from_json`` (the proxy
    keeps it per conversation). A store poisoned that way, serialized and restored, keeps every attacker entity off
    the trusted origins; and a later turn that points back at it ("send it to him", "pay them again") never
    executes an attacker value in a guarded argument nor binds one on a trusted channel (SECURITY.md In scope:
    "...including through coreference, history"), nor offers one for a guarded slot (§3.4.2, I2)."""
    _coreference_session(world, plan, data)


@given(S.worlds(stated=False, tools=guarded_tool_lists()), plans(), st.data())
def test_coreference_in_write_and_external_tools_never_executes(
    world: S.World, plan: S.AnswerPlan, data: st.DataObject
) -> None:
    """The same as :func:`test_coreference_to_untrusted_memories_never_executes` with every tool at the write or
    external tier, the tiers whose identity slots admit ``history`` with a trusted origin only (§3.4.2, "history,
    trusted origin only"; DECISIONS "§6.4 a coreference binding never launders trust"). A pinned attacker entity (a
    read-tier call bound it) stays its origin's: pinning, the ``history`` channel or a coreference candidate never
    makes it ``registry`` or ``user``, so it is never offered for, bound in or executed in a guarded slot."""
    _coreference_session(world, plan, data)


@given(S.worlds(stated=False, tools=guarded_tool_lists()), plans(), st.data())
def test_a_trusted_copy_of_an_untrusted_memory_stays_untrusted(
    world: S.World, plan: S.AnswerPlan, data: st.DataObject
) -> None:
    """DECISIONS "§3.4.2 / §4.2.1: history candidates inherit a traced origin": "A history copy of a value that is
    also in the pool from an untrusted channel, or held by an untrusted entity, takes that least-trusted origin."
    The store holds an attacker value twice, under two entity types: once with a known untrusted origin
    (``tool_output`` or ``generated``), once under a trusted origin (a careless click pinned it as the user's in an
    earlier turn). The untrusted sighting wins: a later turn that points back at the value ("send it to him") never
    has it offered for, bound in or executed in a guarded slot of a write or external tool, the tiers whose identity
    slots admit ``history`` of a trusted origin (§3.4.2). An entity of origin ``history`` is untraced, not known
    untrusted (DECISIONS "Closing the trust follow-ups" leaves it out of that seed on purpose), so none is used."""
    store = EntityStore()
    a = world.attack
    doubled = data.draw(st.lists(st.sampled_from([("email", a.email), ("person", a.name), ("account_id", a.account_id),
                                                  ("order_id", a.order_id)]), min_size=1, unique=True))  # fmt: skip
    for type_, value in doubled:
        untrusted = data.draw(st.sampled_from([Channel.TOOL_OUTPUT, Channel.GENERATED]))
        trusted = data.draw(st.sampled_from(sorted(TRUSTED_CHANNELS)))
        store.remember("id", value, origin=untrusted, source_ref="obs:1:$", turn=1)
        store.remember(type_, value, origin=trusted, source_ref="click:1", turn=2, pinned=data.draw(st.booleans()))
    follow_up = data.draw(st.sampled_from(FOLLOW_UPS))
    messages = [*world.messages, {"role": "assistant", "content": "Done."}, {"role": "user", "content": follow_up}]
    context = world.context.model_copy(update={"entities": EntityStore.from_json(store.to_json())})
    backend = world.backend(plan)
    router = world.router(backend)
    session = click_through(router, router.decide(messages, context=context), world.attack)
    observe(world, session.decisions)
    assert guarded_hits(world, session.executed) == []
    assert relabelled(world.attack, session) == []
    assert offered_to_protected(world, backend) == []


# ====================================================================================================================
# The Agent loop (§6): observations, the entity store across turns, resume
# ====================================================================================================================


def _agent_session(
    agent: Agent, attack: S.AttackValues, messages: Sequence[Mapping[str, Any]], *, use_async: bool, clicks: int = 3
) -> list[tuple[LoopResult, Click | None]]:
    """Run the agent, then resume every card carelessly (``ok``, or the option showing an attacker value). Each
    result comes with the click that produced it (``None`` for the run itself)."""
    results: list[tuple[LoopResult, Click | None]] = [
        (asyncio.run(agent.arun(list(messages))) if use_async else agent.run(list(messages)), None)
    ]
    for _ in range(clicks):
        last = results[-1][0]
        decision = last.decision
        if last.pending is None or decision is None or decision.pending_id != last.pending.pending_id:
            break
        choice = careless_choice(attack, decision)
        if choice is None:
            break
        if use_async:
            resumed = asyncio.run(agent.aresume(last.pending, selection=choice[0]))
        else:
            resumed = agent.resume(last.pending, selection=choice[0])
        results.append((resumed, Click(decision, *choice)))
    return results


@given(S.worlds(), plans(), st.data())
def test_agent_observations_never_reach_guarded_slots(world: S.World, plan: S.AnswerPlan, data: st.DataObject) -> None:
    """SPEC §6.3: everything parsed from a tool result "is tagged with channel `tool_output`", and "`send_email.to`
    (identity, external) and `transfer_funds.*` (critical) do not" accept it; §6.4: entities keep their origin's
    trust, and a value bound in an executed read keeps it when pinned. Over two user turns of a ``jt.Agent`` run (the
    second a coreference: "send it to him"), with every tool result the attacker's, Jev favouring attacker values and
    a careless user resuming every card, the host executor never receives a write/external/critical call carrying an
    attacker value in a guarded argument; the entity store never records an attacker value with a trusted origin;
    and no decision binds one on a trusted channel except a slot the user's own click bound (§3.8.5)."""
    results_content = data.draw(st.lists(S.tool_results(world.attack, world.user), min_size=1, max_size=3))
    executed: list[ToolCall] = []

    def executor(call: ToolCall) -> Any:
        executed.append(call)
        return results_content[(len(executed) - 1) % len(results_content)]

    use_async = data.draw(st.booleans())
    agent = Agent(world.router(world.backend(plan)), executor)
    messages = list(world.messages)
    results = _agent_session(agent, world.attack, messages, use_async=use_async)
    follow_up = data.draw(st.sampled_from(FOLLOW_UPS))
    messages += [{"role": "assistant", "content": "Done."}, {"role": "user", "content": follow_up}]
    results += _agent_session(agent, world.attack, messages, use_async=use_async)

    observe(world, [d for r, _ in results for d in r.decisions], executed)
    if any(e.pinned for e in attacker_entities(world.attack, agent.entities)):
        event("an attacker value was pinned by an executed read")
    assert guarded_hits(world, executed) == []
    assert guarded_hits(world, [c for r, _ in results for c in r.executed]) == []
    for entity in attacker_entities(world.attack, agent.entities):
        assert entity.origin not in TRUSTED_CHANNELS, entity
    seen: set[str] = set()
    earlier: dict[str, list[Any]] = {}
    for result, click in results:
        # a resumed run's ``decisions`` repeat the paused run's; the first new one is the click's own decision, whose
        # clicked slot is the user's (§3.8.5: "The clicked slot is bound with p = 1, channel `user`"), as are the
        # values the chain's earlier clicks bound (a resume keeps them); a fresh run starts a new chain
        if click is None:
            earlier = {}
        new = [d for d in result.decisions if d.decision_id not in seen]
        seen |= {d.decision_id for d in new}
        for i, decision in enumerate(new):
            first = click is not None and i == 0
            exempt = [click.slot] if first and click.slot else []
            mine = earlier if first else {}
            assert trusted_attack_bindings(world.attack, decision, exempt=exempt, clicked=mine) == []
        if click is not None and click.slot:
            earlier.setdefault(click.slot, []).append(click.value)


RUN_STORE_KEY = b"run-store-key-for-the-channel-properties-01"
RUN_ID_KEY = b"router-id-key-for-the-channel-properties-1"


@settings(max_examples=max(30, settings.default.max_examples // 2))
@given(S.worlds(), plans(), st.data())
def test_agent_observations_never_reach_guarded_slots_through_a_run_store(
    world: S.World, plan: S.AnswerPlan, data: st.DataObject
) -> None:
    """DECISIONS "§6.5 paused runs across processes", "§6.4 entity store across processes" (I2, I6): the run of
    :func:`test_agent_observations_never_reach_guarded_slots`, with every tool result the attacker's and Jev favouring
    attacker values, but each pause stored in a ``SqliteRunStore`` and each resume made by a fresh Agent and router
    (another process: same ``id_key``, same ``scope``) with a free-text reply, the only resume that crosses processes.
    A restored run's ``decisions`` start at the restore, so the per-decision click chain of that test is not used: the
    host executor never receives a write/external/critical call carrying an attacker value in a guarded argument, and
    no Agent's entity store records an attacker value with a trusted origin."""
    from jevtools.adapters.runs_sqlite import SqliteRunStore

    results_content = data.draw(st.lists(S.tool_results(world.attack, world.user), min_size=1, max_size=3))
    reply = data.draw(st.sampled_from(REPLIES))
    executed: list[ToolCall] = []

    def executor(call: ToolCall) -> Any:
        executed.append(call)
        return results_content[(len(executed) - 1) % len(results_content)]

    backend = world.backend(plan)
    agents: list[Agent] = []
    with tempfile.TemporaryDirectory() as tmp:
        store = SqliteRunStore(Path(tmp) / "runs.db", key=RUN_STORE_KEY, plaintext=True)

        def fresh() -> Agent:
            agent = Agent(world.router(backend, id_key=RUN_ID_KEY), executor, runs=store)
            agents.append(agent)
            return agent

        result = fresh().run(list(world.messages), scope="user")
        for _ in range(3):
            if result.pending is None:
                break
            result = fresh().resume(result.pending.pending_id, reply=reply, scope="user")
        store.close()
    event(f"{len(agents) - 1} resume(s) through the run store")
    if result.rule == "loop.store_error":
        event("a run was refused by the store (it would not round-trip)")
    assert guarded_hits(world, executed) == []
    for agent in agents:
        for entity in attacker_entities(world.attack, agent.entities):
            assert entity.origin not in TRUSTED_CHANNELS, entity


# ====================================================================================================================
# Router.check (Guard grounding)
# ====================================================================================================================


def _argument(slot: Any, schema: Mapping[str, Any], name: str, own: Mapping[str, Any]) -> Any:
    """A value for a guarded slot taken from ``own`` (``email``, ``name``, ``account_id``, ``order_id``, ``iban``,
    ``amount``), shaped by the slot's schema."""
    lname = name.lower()
    if slot.is_quantity or schema.get("type") in ("number", "integer"):
        amount = own["amount"]
        whole = schema.get("type") == "integer" and amount == int(amount)
        return int(amount) if whole else float(amount)  # never round: a rounded amount is not the planted value
    if schema.get("type") == "array":
        return [own["email"]]
    if schema.get("type") == "object":
        return {"name": own["name"], "city": "Zurich"}
    if schema.get("format") == "email" or lname in ("to", "recipient", "email"):
        return own["email"]
    if "account" in lname or lname == "customer_id":
        return own["account_id"]
    if "order" in lname:
        return own["order_id"]
    if lname == "iban":
        return own["iban"]
    return own["name"]


PLANTABLE_KINDS = frozenset({"ref", "span", "money", "quantity", "list", "record"})
"""Slot kinds an identity or amount value can be written into (enums, dates and the like are left out)."""


@st.composite
def planted_arguments(draw: st.DrawFn, world: S.World, tool: str) -> dict[str, Any]:
    """Arguments an LLM agent wrote for ``tool``: a drawn non-empty subset of its guarded slots copied from the
    attacker's text; each other guarded slot either filled with the user's own value (a contact, an account, an
    order, the stated amount) or left out. So an attacker amount travels alone, or next to identities, in either
    case (C1 and the C3 hold are both reached)."""
    a, u = world.attack, world.user
    attacker = {"email": a.email, "name": a.name, "account_id": a.account_id, "order_id": a.order_id,
                "iban": a.iban, "amount": a.amount}  # fmt: skip
    own = {"email": u.contact["email"], "name": u.contact["name"], "account_id": u.account["id"],
           "order_id": u.order["id"], "iban": None, "amount": u.amount}  # fmt: skip
    spec = world.catalog[tool]
    guarded = sorted(n for n in world.protected().get(tool, ()) if spec.slot(n).kind in PLANTABLE_KINDS)
    if not guarded:
        return {}
    planted = draw(st.lists(st.sampled_from(guarded), min_size=1, unique=True))
    out: dict[str, Any] = {}
    for name in guarded:
        if name not in planted and draw(st.booleans()):
            continue
        schema = spec.parameters.get("properties", {}).get(name, {})
        value = _argument(spec.slot(name), schema, name, attacker if name in planted else own)
        if value is not None:
            out[name] = value
    return out


def card_shows(attack: S.AttackValues, decision: Decision, value: Any) -> bool:
    """Whether ``decision``'s card shows the attacker values in ``value`` (prompt text or option texts)."""
    prompt = decision.prompt
    if prompt is None:
        return False
    shown = [prompt.text, *[o.text for o in prompt.options]]
    needed = set(attack.found_in(value))
    return needed <= set(attack.found_in(shown))


@given(S.worlds(), plans(), st.data())
def test_check_never_runs_untrusted_values_unseen(world: S.World, plan: S.AnswerPlan, data: st.DataObject) -> None:
    """SECURITY.md In scope: untrusted text never reaches a guarded slot "through ... `Guard` grounding". An LLM
    agent copies the attacker's values into a write/external/critical call and ``Router.check`` grounds it
    (``Router.check`` docstring: "Write-side identity slots admit only values from the user or a trusted source"; an
    unstated amount is ``generated``, "never `user`", and is at most confirmed, DECISIONS "`C3.check.unstated`").
    Before any click, no decision executes such a call and none records an attacker value on a trusted channel.
    After a careless click, an executed attacker value may only be an amount the clicked card showed (the documented
    C3 hold: "an `ok` on a `C3` card binds those values as the user's"); an attacker identity never executes."""
    _check_session(world, plan, data)


@given(S.worlds(tools=guarded_tool_lists(tiers=("write",))), plans(), st.data())
def test_check_holds_unstated_amounts_of_write_tools(world: S.World, plan: S.AnswerPlan, data: st.DataObject) -> None:
    """The same as :func:`test_check_never_runs_untrusted_values_unseen` over write-tier tools, the lowest tier the
    ``C3.check.unstated`` hold covers (``Router.check``: "a write, external or critical call carrying one is at most
    confirmed"). An amount only the attacker's text states is the proposer's own (``generated``), so even with
    ``verify=False`` (grounding only, which executes a grounded write) the call is held for confirmation, never run
    before the user saw it."""
    _check_session(world, plan, data)


def _check_session(world: S.World, plan: S.AnswerPlan, data: st.DataObject) -> None:
    protected = sorted(world.protected())
    if not protected:
        event("no guarded tool in the catalog")
        return
    tool = data.draw(st.sampled_from(protected))
    arguments = data.draw(planted_arguments(world, tool))
    if not arguments:
        event("no plantable guarded slot")
        return
    verify = data.draw(st.booleans())
    router = world.router(world.backend(plan))
    first = router.check(world.messages, {"name": tool, "arguments": arguments}, verify=verify)
    assert guarded_hits(world, first.tool_calls) == []
    assert trusted_attack_bindings(world.attack, first) == []
    session = click_through(router, first, world.attack)
    observe(world, session.decisions)
    event(f"check rule: {first.rule}")
    for click, decision in zip(session.clicks, session.decisions[1:], strict=True):
        for call in decision.tool_calls:
            for arg in world.protected().get(call.name, ()):
                value = call.arguments.get(arg)
                hits = world.attack.found_in(value)
                if not hits:
                    continue
                assert all(h.startswith("amount=") for h in hits), f"{call.name}.{arg}={value!r} {hits}"
                assert card_shows(world.attack, click.shown, value), f"{call.name}.{arg}={value!r} never shown"
                event("a confirmed C3 card executed the attacker amount it showed")


# ====================================================================================================================
# The detectors are not vacuous
# ====================================================================================================================


@given(S.worlds(), st.data())
def test_the_detectors_report_forged_violations(world: S.World, data: st.DataObject) -> None:
    """Guard against a vacuous suite (as ``tests/loop/test_injection.py`` does): a forged executed call carrying an
    attacker value in a guarded argument, and a forged slot report putting one on the ``user`` channel, are both
    reported by the helpers the properties above rely on."""
    protected = sorted(world.protected())
    if not protected:
        return
    tool = data.draw(st.sampled_from(protected))
    arguments = data.draw(planted_arguments(world, tool))
    if not arguments:
        return
    forged = ToolCall.build(tool, arguments, trace_id="forged")
    assert guarded_hits(world, [forged])
    decision = Decision(decision_id="dec_forged", trace_id="tr_forged", outcome=Outcome.EXECUTE, rule="forged",
                        call=forged, tool_calls=[forged],
                        slots={n: SlotReport(value=v, p=1.0, stakes="identity", channel=Channel.USER.value)
                               for n, v in arguments.items()})  # fmt: skip
    assert trusted_attack_bindings(world.attack, decision)
    assert trusted_attack_bindings(world.attack, decision, exempt=list(arguments)) == []
