"""Human-readable accounts of a trace and of a decision (spec §3.9 ``jevtools explain``, §3.10).

:func:`explain_trace` is what ``jevtools explain`` prints and what :meth:`Trace.explain <jevtools.trace.Trace.explain>`
returns; :func:`explain_decision` is :meth:`Decision.explain <jevtools.decision.Decision.explain>`: the trace's account
(or, without a trace, the same sections from the decision's own fields) followed by the prompt, the pending id and the
handoff text's length.

An account is a record (logs, tickets and screenshots keep it): it reads only sources that are redacted already (the
trace, redacted when it was built; the decision's slot reports, built in the outward view; the call's record
arguments) and scrubs every value fragment it takes from the decision (prompt, call, slot values, bottleneck) with the
profile secrets the decision hides (``Decision.hide``). It never prints the handoff text, the option texts, the pending
handle's options or state, nor a call's executable arguments (DECISIONS "§3.10 / §14 explain is a record").

This module is a leaf: it imports only the standard library, :mod:`jevtools.policy`, :mod:`jevtools.redact` and
:mod:`jevtools.canonical` at module level, so :mod:`jevtools.decision` and :mod:`jevtools.trace` can both import it.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from jevtools.canonical import jsonable
from jevtools.policy import Policy
from jevtools.redact import scrub

if TYPE_CHECKING:
    from jevtools.decision import Decision
    from jevtools.trace import Trace

RULE_TEXT: dict[str, str] = {
    "P0": "a Jev call failed after retries and isolation: fail closed",
    "P1": "the tool Choice says no tool is needed",
    "P2": "the tool Choice says no listed tool can do this",
    "P3": "suspected injection or a channel violation: refuse",
    "P4": "the request does not authorize the action",
    "P5": "the tool choice is ambiguous",
    "P6": "the chosen tool could not be speculated (a required value is missing)",
    "P7": "a slot's shape needs attention (missing, out of pool, uncovered text, uncertain flag)",
    "P8": "the bindings are inconsistent (presence, order, joint, constraints or schema)",
    "P9": "the call confidence was compared with the tier thresholds",
    "P10": "the loop is done",
    "C1": "a proposed argument is grounded neither in the user's words nor in a trusted lookup, or a required argument "
    "is missing",
    "C2": "every proposed argument is grounded (no Jev call)",
    "C3": "a proposed amount or count was stated by no one: at most confirmed",
    "C4": "the call carries an argument the tool does not declare: refuse",
    "C5": "a profile secret was copied into an argument that is not secret: refuse, not recorded",
    "C6": "a value only an untrusted tool result showed: shown on a card first",
}
"""What each rule family means: the first part of a rule id (``P9`` of ``P9.external.ambiguous``)."""

NO_TRACE = "No trace attached: explained from the decision alone (no provenance, factors or rounds)."
UNREADABLE_TRACE = "No readable trace attached: explained from the decision alone (no provenance, factors or rounds)."
NOT_SHOWN = "text not shown (decision rebuilt without its record view)"


def _p(x: Any) -> str:
    return "—" if x is None else f"{float(x):.4f}".rstrip("0").rstrip(".") if isinstance(x, (int, float)) else str(x)


def _value(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value


# --------------------------------------------------------------------------------------------------------------------
# Traces
# --------------------------------------------------------------------------------------------------------------------


def trace_of(data: Trace | Mapping[str, Any]) -> Trace:
    """A :class:`~jevtools.trace.Trace` from a trace, a trace document, or a document with a ``"trace"`` key and no
    ``"trace_id"`` (what ``jevtools explain`` accepts: ``{"decision": …, "trace": …}``). A malformed document raises
    ``pydantic.ValidationError`` (as :meth:`Trace.from_doc <jevtools.trace.Trace.from_doc>` does), anything else
    ``TypeError``."""
    from jevtools.trace import Trace

    if isinstance(data, Trace):
        return data
    if isinstance(data, Mapping) and "trace" in data and "trace_id" not in data:
        data = data["trace"]
        if isinstance(data, Trace):
            return data
    if not isinstance(data, Mapping):
        raise TypeError(f"expected a trace or a trace document, got {type(data).__name__}")
    return Trace.from_doc(data)


def readable_trace(data: Any) -> Trace | None:
    """:func:`trace_of`, or ``None`` when ``data`` is none or cannot be read as a trace (never raises)."""
    if data is None:
        return None
    try:
        return trace_of(data)
    except Exception:  # noqa: BLE001 - an unreadable trace is explained without it
        return None


def explain_trace(trace: Trace | Mapping[str, Any], policy: Policy | None = None) -> str:
    """A human-readable account of a trace: outcome and rule, tool distribution, bindings with provenance, gates,
    factors, the composition and the thresholds it was compared with (``policy``: the one the trace names; without it
    the default policy is compared, and a trace of another version says the policy was not given). A mapping is read
    with :func:`trace_of`."""
    return "\n".join(_explain_trace(trace_of(trace), policy))


def _explain_trace(
    trace: Trace,
    policy: Policy | None,
    *,
    recorded: tuple[float | None, float | None] | None = None,
    hint: str = "pass --policy",
) -> list[str]:
    lines: list[str] = []
    out = lines.append
    outcome = trace.outcome
    out(f"Decision {trace.decision_id}  (trace {trace.trace_id}, {trace.spec})")
    created = trace.created_at.strftime("%Y-%m-%dT%H:%M:%SZ") if trace.created_at else "?"
    out(f"Created {created}  policy {trace.policy.get('version')}  catalog {trace.catalog_sha256[:19]}…")
    rule = str(outcome.get("rule", ""))
    prefix = rule.split(".", 1)[0]
    out("")
    out(f"Outcome: {outcome.get('value')}  —  rule {rule}")
    if prefix in RULE_TEXT:
        out(f"  {RULE_TEXT[prefix]}")
    details = [f"{k} {outcome[k]}" for k in ("bottleneck", "shape", "reason") if outcome.get(k)]
    if outcome.get("caps"):
        details.append("caps " + ", ".join(outcome["caps"]))
    if details:
        out("  " + ", ".join(details))
    if trace.resumed_from:
        out(f"  resumed from {trace.resumed_from}")
    tool = trace.tool
    if tool:
        alternatives = ", ".join(f"{k} {_p(v)}" for k, v in sorted(tool.get("alternatives", {}).items(),
                                                                     key=lambda kv: -kv[1]))  # fmt: skip
        out("")
        out(f"Tool: {tool['chosen']}  p={_p(tool.get('p'))}" + (f"  (alternatives: {alternatives})" if alternatives
                                                                 else ""))  # fmt: skip
        if tool.get("call_map") and tool["call_map"] != tool["chosen"]:
            out(f"  call MAP disagrees: {tool['call_map']}")
    if trace.call:
        args = ", ".join(
            f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in (trace.call.get("arguments") or {}).items()
        )
        out(f"Call: {trace.call.get('name')}({args})")
    if trace.idempotency_key:
        out(f"  idempotency key {trace.idempotency_key}")
    if trace.bindings:
        out("")
        out("Bindings:")
        for name, b in trace.bindings.items():
            shown = b.get("label") or (_value(b.get("value")) if b.get("value") is not None else b.get("bottom"))
            out(f"  {name} = {shown}  p={_p(b.get('p'))}  channel={b.get('channel')}  shape={b.get('shape')}")
            origin = [f"qid {b['qid']}" if b.get("qid") else "", f"family {b['family']}" if b.get("family") else "",
                      f"normalizer {b['normalizer']}" if b.get("normalizer") else ""]  # fmt: skip
            prov = b.get("prov") or {}
            mention = prov.get("mention") if isinstance(prov, Mapping) else None
            if isinstance(mention, Mapping) and mention.get("text"):
                origin.append(f'from "{mention["text"]}"')
            if isinstance(prov, Mapping) and prov.get("extractor"):
                origin.append(f"extractor {prov['extractor']}")
            if isinstance(prov, Mapping) and prov.get("source"):
                origin.append(f"source {prov['source']}")
            origin = [o for o in origin if o]
            if origin:
                out("      " + "; ".join(origin))
            if b.get("alternatives"):
                out("      alternatives: " + ", ".join(f"{a.get('label')} {_p(a.get('p'))}" for a in b["alternatives"]))
            sentinels = {k: v for k, v in (b.get("sentinels") or {}).items() if v}
            if sentinels:
                out("      sentinels: " + ", ".join(f"{k} {_p(v)}" for k, v in sentinels.items()))
            if b.get("flags"):
                out("      flags: " + ", ".join(b["flags"]))
    if trace.gates:
        out("")
        out("Gates: " + ", ".join(f"{k} {_p(v)}" for k, v in trace.gates.items()))
    if trace.factors:
        out("Factors: " + " · ".join(f"{k} {_p(v)}" for k, v in trace.factors.items()))
    comp = trace.composition
    if comp:
        out("")
        out(f"Composition: tier {comp.get('tier')} uses {comp.get('rule')} → C = {_p(comp.get('C'))}"
            + (f" (calibrated by {comp['calibrator']})" if comp.get("calibrator") else ""))  # fmt: skip
        out(f"  W {_p(comp.get('W'))}, PI {_p(comp.get('PI'))}, L {_p(comp.get('L'))}, J {_p(comp.get('J'))}")
        thresholds = _thresholds(trace, policy, comp.get("tier"), recorded=recorded, hint=hint)
        if thresholds:
            out("  " + thresholds)
    if trace.flags:
        out("Flags: " + ", ".join(trace.flags))
    if trace.rounds:
        calls = sum(len(r.calls) for r in trace.rounds)
        tokens = sum(int(c.usage.get("input_tokens") or 0) for r in trace.rounds for c in r.calls)
        costs: list[float] = [c.usage["cost"] for r in trace.rounds for c in r.calls if c.usage.get("cost") is not None]
        errors = [c.error for r in trace.rounds for c in r.calls if c.error]
        out("")
        out(f"Rounds: {len(trace.rounds)} ({calls} Jev call(s), {tokens} input tokens"
            + (f", cost ${sum(costs):.6f}" if costs else "") + ")")  # fmt: skip
        for r in trace.rounds:
            models = sorted({c.model_answered or c.model_requested for c in r.calls})
            out(f"  round {r.round} [{r.mode}{', merged' if r.merged else ''}]: {len(r.calls)} call(s) "
                f"{', '.join(models)}")  # fmt: skip
        for error in errors:
            out(f"  error: {error}")
    else:
        out("")
        out("Rounds: 0 (no Jev call)")
    if trace.notes:
        out("Notes:")
        for note in trace.notes:
            out(f"  - {note}")
    return lines


def _recorded_thresholds(tier: str, recorded: tuple[float | None, float | None]) -> str:
    execute, confirm = recorded
    return (
        f"thresholds ({tier}, as decided): execute ≥ {_p(execute) if execute is not None else 'never'}, "
        f"confirm ≥ {_p(confirm) if confirm is not None else 'none'}"
    )


def _thresholds(
    trace: Trace,
    policy: Policy | None,
    tier: str | None,
    *,
    recorded: tuple[float | None, float | None] | None = None,
    hint: str = "pass --policy",
) -> str:
    """The thresholds the composition was compared with: from ``policy`` when it is the version the trace names;
    else, with ``recorded`` (the decision's confidence record), the thresholds as decided (without hysteresis, which
    the record does not carry); else a line saying which policy to give (``hint``)."""
    if tier is None:
        return ""
    if recorded is not None and (policy is None or policy.version != trace.policy.get("version")):
        return _recorded_thresholds(tier, recorded)
    policy = policy or Policy()
    if policy.version != trace.policy.get("version"):
        return f"thresholds: policy {trace.policy.get('version')} not given ({hint})"
    execute = policy.execute_at(tier)
    confirm = policy.tier(tier).confirm
    return (
        f"thresholds ({tier}): execute ≥ {_p(execute) if execute is not None else 'never'}, "
        f"confirm ≥ {_p(confirm) if confirm is not None else 'none'}, hysteresis {_p(policy.hysteresis)}"
    )


# --------------------------------------------------------------------------------------------------------------------
# Decisions
# --------------------------------------------------------------------------------------------------------------------


def explain_decision(decision: Decision, policy: Policy | None = None) -> str:
    """:meth:`Decision.explain <jevtools.decision.Decision.explain>`. Never raises on a decision: a part it cannot
    read is left out, and a trace it cannot read is explained without (the header says so)."""
    try:
        return "\n".join(_explain_decision(decision, policy))
    except Exception as exc:  # noqa: BLE001 - explain never affects routing, and never raises
        return (f"Decision {getattr(decision, 'decision_id', '?')}: {getattr(decision, 'rule', '?')} "
                f"(not explained: {type(exc).__name__})")  # fmt: skip


def _explain_decision(decision: Decision, policy: Policy | None) -> list[str]:
    hidden = frozenset(getattr(decision, "_hidden", None) or ())
    known = bool(getattr(decision, "_hidden_known", False))
    header = NO_TRACE
    if decision.trace is not None:
        trace = readable_trace(decision.trace)
        if trace is not None:
            c = decision.confidence
            try:
                lines = _explain_trace(trace, policy, recorded=(c.execute_at, c.confirm_at) if c else None,
                                       hint="pass policy=")  # fmt: skip
            except Exception:  # noqa: BLE001 - a trace that does not render: explained without it
                lines = None
            if lines is not None:
                return lines + _tail(decision, hidden, known, usage=False)
        header = UNREADABLE_TRACE
    return _decision_lines(decision, policy, header, hidden, known) + _tail(decision, hidden, known, usage=True)


def _json(value: Any) -> str:
    return json.dumps(jsonable(value), ensure_ascii=False, default=str)


def _decision_lines(decision: Decision, policy: Policy | None, header: str, hidden: frozenset[str],
                    known: bool) -> list[str]:  # fmt: skip
    lines: list[str] = []
    out = lines.append
    out(f"Decision {decision.decision_id}  (trace {decision.trace_id}, {decision.spec})")
    out(header)
    out("")
    rule = decision.rule
    out(f"Outcome: {decision.outcome.value}  —  rule {rule}")
    prefix = rule.split(".", 1)[0]
    if prefix in RULE_TEXT:
        out(f"  {RULE_TEXT[prefix]}")
    if decision.bottleneck is not None:
        # the slot may be an argument key a proposer wrote (C4): shown only from the record view
        slot = f"bottleneck {scrub(decision.bottleneck.slot, hidden)}, " if known else ""
        out(f"  {slot}shape {decision.bottleneck.shape}")
    call = decision._record_call(None)
    if call is not None:
        out(f"Call: {call}")
    if decision.tool_calls:
        out(f"  idempotency key {decision.tool_calls[0].idempotency_key}")
    if decision.slots:
        out("Slots:")
        for name, report in decision.slots.items():
            out(f"  {name} = {_json(scrub(jsonable(report.value), hidden))}  p={_p(report.p)}  stakes={report.stakes}"
                f"  channel={report.channel}")  # fmt: skip
            if report.alternatives:
                out("      alternatives: " + ", ".join(
                    f"{_json(scrub(jsonable(a.value), hidden))} {_p(a.p)}" for a in report.alternatives))  # fmt: skip
    if decision.gates:
        out("Gates: " + ", ".join(f"{k} {_p(v)}" for k, v in decision.gates.items()))
    c = decision.confidence
    if c is not None:
        out(f"Confidence: tier {c.tier} uses {c.composition} → C = {_p(c.call)}"
            + (" (calibrated)" if c.calibrated else ""))  # fmt: skip
        out(f"  W {_p(c.W)}, PI {_p(c.PI)}, L {_p(c.L)}, J {_p(c.J)}")
        out("  " + _recorded_thresholds(c.tier, (c.execute_at, c.confirm_at)))
        if policy is not None:
            try:
                execute, confirm = policy.execute_at(c.tier), policy.tier(c.tier).confirm
            except Exception:  # noqa: BLE001 - a tier the policy does not know
                execute = confirm = None
            out(
                f"  policy {policy.version}: execute ≥ {_p(execute) if execute is not None else 'never'}, "
                f"confirm ≥ {_p(confirm) if confirm is not None else 'none'} (not checked against the decision)"
            )
    if decision.flags:
        out("Flags: " + ", ".join(decision.flags))
    return lines


def _tail(decision: Decision, hidden: frozenset[str], known: bool, *, usage: bool) -> list[str]:
    lines: list[str] = []
    out = lines.append
    prompt = decision.prompt
    if prompt is not None:
        if known:
            text = str(scrub(prompt.model_dump(), hidden, doc=True).get("text", ""))
        else:
            text = NOT_SHOWN
        first, *rest = text.split("\n") if text else [""]
        out(f"Prompt ({prompt.kind}): {first}")
        lines.extend(f"  {line}" for line in rest)
        if prompt.options:
            out("  options: " + ", ".join(o.id for o in prompt.options))
    pending = decision.pending
    if pending is not None:
        expires = pending.expires_at.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        out(f"Pending: {pending.pending_id} (expires {expires})")
    if decision.content is not None:
        out(f"Handoff text: {len(decision.content)} character(s)")
    if usage:
        u = decision.usage
        out(f"Usage: {decision.rounds} round(s), {u.jev_calls} Jev call(s), {u.jev_input_tokens} input tokens, "
            f"{u.llm_calls} LLM call(s)" + (f", cost ${u.cost_usd:.6f}" if u.cost_usd is not None else ""))  # fmt: skip
    return [""] + lines if lines else []


__all__ = ["RULE_TEXT", "explain_decision", "explain_trace", "readable_trace", "trace_of"]
