"""The resolution trace (spec §3.9): the audit warrant of a decision, replayable with the model out of the loop.

A :class:`Trace` stores the policy/catalog/context hashes, every round (its Ballot and the verbatim request and
response bodies with their hashes), the tool distribution, the bindings, gates, factors, composition, flags, the
outcome with the rule that fired, the call and the exact :class:`~jevtools.policy.PolicyInput` the policy saw.

:func:`verify` re-checks a trace: body hashes, re-decoding the stored responses against the stored (or rebuilt)
Ballot, option values, channels, the composition and the policy rule.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field

from jevtools._version import SPEC_VERSION
from jevtools.ballot import Ballot
from jevtools.candidates import CANCEL, NO_TOOL, Bottom, Channel, value_key
from jevtools.canonical import canonical_json, jsonable, round4, sha256_of
from jevtools.confidence import Composition, IsotonicCalibrator, compose, prior_of
from jevtools.context import Context, Mode
from jevtools.decision import DecisionIds, ToolCall, idempotency_key
from jevtools.errors import ConfigError
from jevtools.explain import explain_trace
from jevtools.kinds.base import ResolveContext, SlotResult, context_sha256
from jevtools.policy import (
    HIDDEN_VALUE_FLAG,
    RULE_SLOT_SHAPE,
    SECRET_VALUE_CAP,
    TEST_DOUBLE_BAND,
    Outcome,
    Policy,
    PolicyInput,
    PolicyResult,
    Tier,
    evaluate,
    require_click,
    tier_rule,
)
from jevtools.qid import TOOL_QID
from jevtools.redact import (
    DOCUMENT,
    SECRET_MARKER,
    Redactor,
    holds_marker,
    is_secret_slot,
    marker_paths,
    number_mode,
    redact_value,
    scrubs_numbers,
    secret_field,
    under,
)
from jevtools.spec.catalog import Catalog
from jevtools.wire import DecisionResponse

if TYPE_CHECKING:
    from jevtools.candidates import Pool
    from jevtools.decode import Decoded, ToolDecode
    from jevtools.plan import PoolKey
    from jevtools.spec.models import ToolSpec
    from jevtools.validate import Limits

StoreBodies = Literal["full", "hash_only"]
TOLERANCE = 1e-3
"""Absolute tolerance when comparing recomputed numbers with the (4-decimal) stored ones."""
CONFIRM_OPTION = "ok"
"""The option id of a confirm card's one ``confirm`` action (:func:`jevtools.prompts.confirm_card`)."""


def _r(x: float | None) -> float | None:
    return None if x is None else round4(x)


class CallRecord(BaseModel):
    """One Jev call of a round."""

    model_config = ConfigDict(extra="forbid")

    backend: str
    model_requested: str
    model_answered: str | None = None
    request_sha256: str
    response_sha256: str | None = None
    request: dict[str, Any] | None = None
    response: dict[str, Any] | None = None
    usage: dict[str, Any] = Field(default_factory=dict)
    latency_ms: int | None = None
    retries: int | None = None
    error: str | None = None


class RoundRecord(BaseModel):
    """One round: its mode, Ballot and calls. ``merged`` marks same-state rounds decoded together with the
    previous ones (widen, fill, escalation gate)."""

    model_config = ConfigDict(extra="forbid")

    round: int
    mode: str
    ballot_sha256: str
    ballot: dict[str, Any] | None = None
    calls: list[CallRecord] = Field(default_factory=list)
    merged: bool = False


class Trace(BaseModel):
    """The resolution trace (§3.9). Numbers are rounded to 4 decimals in :meth:`to_doc`; bodies are verbatim."""

    model_config = ConfigDict(extra="forbid")

    spec: str = SPEC_VERSION
    trace_id: str
    decision_id: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc).replace(microsecond=0))
    policy: dict[str, str]
    catalog_sha256: str
    context: dict[str, Any]
    ballot_sha256: str | None = None
    rounds: list[RoundRecord] = Field(default_factory=list)
    tool: dict[str, Any] | None = None
    bindings: dict[str, dict[str, Any]] = Field(default_factory=dict)
    gates: dict[str, float] = Field(default_factory=dict)
    factors: dict[str, float] = Field(default_factory=dict)
    composition: dict[str, Any] | None = None
    flags: list[str] = Field(default_factory=list)
    outcome: dict[str, Any]
    call: dict[str, Any] | None = None
    idempotency_key: str | None = None
    resumed_from: str | None = None
    notes: list[str] = Field(default_factory=list)
    policy_input: dict[str, Any] | None = None
    signature: str | None = None
    """``hmac-sha256:<hex>``: the HMAC-SHA256 of the canonical document without this field under the host's trace
    key (:func:`sign_trace`; ``Router(trace_key=...)``), checked by ``verify(key=...)``. An unsigned trace has no
    ``signature`` key at all, so its document is the one jevtools wrote before signing existed (DECISIONS "§3.9
    signed traces")."""

    def to_doc(self) -> dict[str, Any]:
        """The trace document in normative key order (``signature`` last, and only when the trace is signed)."""
        comp = self.composition
        tool = self.tool
        return {
            "spec": self.spec, "trace_id": self.trace_id, "decision_id": self.decision_id,
            "created_at": self.created_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "policy": dict(self.policy), "catalog_sha256": self.catalog_sha256, "context": jsonable(self.context),
            "ballot_sha256": self.ballot_sha256, "rounds": [jsonable(r) for r in self.rounds],
            "tool": None if tool is None else {**tool, "p": _r(tool.get("p")),
                                               "alternatives": {k: _r(v) for k, v in tool["alternatives"].items()}},
            "bindings": {name: _round_binding(b) for name, b in self.bindings.items()},
            "gates": {k: _r(v) for k, v in self.gates.items()},
            "factors": {k: _r(v) for k, v in self.factors.items()},
            "composition": None if comp is None else {k: _r(v) if isinstance(v, float) else v
                                                      for k, v in comp.items()},
            "flags": list(self.flags), "outcome": dict(self.outcome), "call": jsonable(self.call),
            "idempotency_key": self.idempotency_key, "resumed_from": self.resumed_from, "notes": list(self.notes),
            "policy_input": self.policy_input, **({} if self.signature is None else {"signature": self.signature}),
        }  # fmt: skip

    def to_json(self) -> bytes:
        """Canonical JSON of :meth:`to_doc`."""
        return canonical_json(self.to_doc())

    @classmethod
    def from_doc(cls, doc: Mapping[str, Any]) -> Trace:
        """Load a stored trace document."""
        return cls.model_validate(dict(doc))

    def explain(self, policy: Policy | None = None) -> str:
        """Human-readable account of this trace: what ``jevtools explain`` prints (``policy``: the one the trace
        names, for its thresholds; :func:`jevtools.explain.explain_trace`)."""
        return explain_trace(self, policy)


SIGNATURE_PREFIX = "hmac-sha256:"
"""The scheme of a trace signature (:func:`sign_trace`)."""


def trace_key_bytes(key: bytes | str) -> bytes:
    """A trace key as bytes (a ``str`` as its UTF-8 encoding); an empty key is refused
    (:class:`~jevtools.errors.ConfigError`, a ``ValueError``)."""
    raw = key.encode("utf-8") if isinstance(key, str) else bytes(key)
    if not raw:
        raise ConfigError("a trace key must not be empty")
    return raw


def sign_trace(trace: Trace, key: bytes | str) -> str:
    """The signature of ``trace`` under ``key``: ``hmac-sha256:`` and the hex HMAC-SHA256 of the canonical JSON of
    its document without ``signature`` (:meth:`Trace.to_json` of the unsigned trace), so the document, its key order
    and rounding included, is what is signed (DECISIONS "§3.9 signed traces")."""
    unsigned = trace.model_copy(update={"signature": None}).to_json()
    return SIGNATURE_PREFIX + hmac.new(trace_key_bytes(key), unsigned, hashlib.sha256).hexdigest()


def signature_problem(trace: Trace, key: bytes | str) -> str | None:
    """Why ``trace`` is not signed by ``key`` (its ``signature`` missing or another key's, or the document changed
    since it was signed), or ``None``. Compared in constant time."""
    if trace.signature is None:
        return "the trace is not signed"
    if not hmac.compare_digest(trace.signature.encode("utf-8"), sign_trace(trace, key).encode("utf-8")):
        return "the signature is not this key's over this document"
    return None


def _round_binding(binding: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(binding)
    out["p"] = _r(binding.get("p"))
    out["alternatives"] = [{**a, "p": _r(a.get("p"))} for a in binding.get("alternatives", [])]
    out["sentinels"] = {k: _r(v) for k, v in (binding.get("sentinels") or {}).items()}
    return jsonable(out)  # type: ignore[no-any-return]


# --------------------------------------------------------------------------------------------------------------------
# Building
# --------------------------------------------------------------------------------------------------------------------


def call_record(
    *,
    backend: str,
    model: str,
    request: Mapping[str, Any],
    response: DecisionResponse | None,
    latency_ms: int | None,
    error: str | None = None,
    store_bodies: StoreBodies = "full",
) -> CallRecord:
    """The record of one Jev call (bodies inline unless ``store_bodies == "hash_only"``)."""
    body = response.model_dump(mode="json", exclude_none=True) if response is not None else None
    usage = response.usage.model_dump(exclude_none=True) if response is not None else {}
    full = store_bodies == "full"
    return CallRecord(
        backend=backend, model_requested=model, model_answered=response.model if response is not None else None,
        request_sha256=sha256_of(request), response_sha256=sha256_of(body) if body is not None else None,
        request=dict(request) if full else None, response=body if full else None, usage=usage,
        latency_ms=latency_ms, error=error,
    )  # fmt: skip


def binding_doc(result: SlotResult, ballot: Ballot | None) -> dict[str, Any]:
    """The trace entry of one slot result."""
    qid = result.qids[0] if result.qids else None
    question = ballot.by_qid.get(qid) if ballot is not None and qid is not None else None
    return {
        "qid": qid, "family": question.family if question is not None else None,
        "value": None if result.is_bottom else jsonable(result.value),
        "bottom": result.value.value if result.is_bottom else None,
        "label": result.label, "p": result.factor if result.factor is not None else result.p,
        "alternatives": [{"label": a.label or a.display, "p": a.p, **({"part": a.part} if a.part else {})}
                         for a in result.alternatives],
        "sentinels": dict(result.sentinels), "channel": result.channel.value if result.channel else None,
        "prov": jsonable(result.prov), "normalizer": result.normalizer, "shape": result.shape,
        "flags": list(result.flags), "late": bool(result.late and {"placeholders", "derive"} & set(result.late)),
    }  # fmt: skip


def redacted_binding(binding: Mapping[str, Any], redactor: Redactor, tool: ToolSpec | str, name: str) -> dict[str, Any]:
    """A binding document with the slot's secrets replaced by the marker (:mod:`jevtools.redact`): its value, and the
    label of each runner-up (a typed password, a span the slot could have bound), as ``Decision.slots`` and the
    menus show them. A sentinel's name (``NOT_STATED``) is no value and stays. Every profile secret the redactor
    hides (:attr:`~jevtools.redact.Redactor.secrets`) is the marker anywhere in it, label and provenance included, as
    in the round's Ballot (DECISIONS "§3.5.1 / §14 secrets in every outward text")."""
    out = dict(binding)
    if redactor.holds(tool, name):
        if binding.get("value") is not None:
            out["value"] = redactor.value(tool, name, binding["value"])
        sentinels = binding.get("sentinels")
        keep = {None, SECRET_MARKER, *(sentinels if isinstance(sentinels, Mapping) else ())}
        out["alternatives"] = [alt if not isinstance(alt, Mapping) or alt.get("label") in keep
                               else {**alt, "label": SECRET_MARKER}
                               for alt in binding.get("alternatives") or []]  # fmt: skip
    if not redactor.secrets:
        return out
    shown = {k: v for k, v in out.items() if k not in ("sentinels", "p", "factor", "flags", "channel")}
    return {**out, **redactor.scrub_doc(shown)}  # its numbers but the values are its structure (a mention's span)


def _redacted_call(call: ToolCall, redactor: Redactor) -> ToolCall:
    """The call as the trace keeps it: its own secret paths (or the outward view it was built with), else the
    catalog's (a call built without them), and every profile secret the marker. A call without its view (rebuilt
    from a dump) starts from its secret paths: the redactor hides every profile secret on its own."""
    shown = call.redacted_arguments if call._shown_known else call._path_redacted()
    return call.model_copy(update={"arguments": redactor.arguments(call.name, shown)})


def composition_doc(comp: Composition | None) -> dict[str, Any] | None:
    """``{W, PI, L, J, tier, rule, calibrator, C}``."""
    return comp.to_doc() if comp is not None else None


def outcome_doc(
    result: PolicyResult,
    unstated: Sequence[str] = (),
    *,
    relayed: Sequence[str] = (),
    card_rounds: int | None = None,
    gate_rounds: int | None = None,
) -> dict[str, Any]:
    """``{value, rule, bottleneck, shape}`` (+ caps and reason when set, + ``unstated``: the slots a
    ``C3.check.unstated`` card holds, which :func:`verify` needs to replay the hold, + ``relayed``: the slots a
    ``C6.check.relayed`` card holds for values only a tool result showed, + ``card_rounds``: the leading
    rounds that are a check card's, whose ``ok`` a free-text reply confirmed, + ``gate_rounds``: the trailing rounds
    of an escalation's gate that did not elect the drafted tool, which the decision does not rest on)."""
    doc: dict[str, Any] = {"value": result.outcome.value, "rule": result.rule, "bottleneck": result.bottleneck,
                           "shape": result.shape}  # fmt: skip
    if result.caps:
        doc["caps"] = list(result.caps)
    if result.reason:
        doc["reason"] = result.reason
    if unstated:
        doc["unstated"] = list(unstated)
    if relayed:
        doc["relayed"] = list(relayed)
    if card_rounds is not None:
        doc["card_rounds"] = card_rounds
    if gate_rounds is not None:
        doc["gate_rounds"] = gate_rounds
    return doc


def build_trace(
    *,
    ids: DecisionIds,
    policy: Policy,
    catalog: Catalog,
    context: Context,
    rounds: Sequence[RoundRecord],
    decoded: Decoded | None,
    ballot: Ballot | None,
    comp: Composition | None,
    result: PolicyResult,
    inp: PolicyInput | None,
    call: ToolCall | None,
    flags: Sequence[str] = (),
    resumed_from: str | None = None,
    notes: Sequence[str] = (),
    unstated: Sequence[str] = (),
    relayed: Sequence[str] = (),
    card_rounds: Sequence[RoundRecord] | None = None,
    gate_rounds: int | None = None,
) -> Trace:
    """Assemble the trace of one decision (``ballot`` is the decode view: the merged same-state rounds;
    ``unstated``/``relayed``: the slots of a ``C3.check.unstated`` or ``C6.check.relayed`` hold, recorded in the
    outcome). ``card_rounds``: a free-text
    reply read as a check card's ``ok`` binds the card's values, which the card's rounds decided, not the reply's;
    they are recorded before this decision's ``rounds`` and counted in ``outcome["card_rounds"]``. ``gate_rounds``:
    the last rounds of ``rounds`` are an escalation's gate that elected another tool than the draft's, so the
    decision is the one before them (``outcome["gate_rounds"]``)."""
    td = decoded.decision if decoded is not None else None
    tool = None
    if decoded is not None and decoded.chosen is not None:
        alternatives = {k: v for k, v in decoded.tool_dist.items() if k != decoded.chosen and v >= 0.01}
        tool = {"chosen": decoded.chosen, "p": decoded.tool_dist.get(decoded.chosen, 0.0),
                "alternatives": alternatives, "call_map": decoded.call_map.call_map}  # fmt: skip
    executed = call is not None and result.outcome is Outcome.EXECUTE
    redactor = Redactor.of(catalog, context)
    bindings = {}
    if td is not None:
        bindings = {n: redacted_binding(binding_doc(r, ballot), redactor, td.tool, n) for n, r in td.slots.items()}
    outcome = outcome_doc(result, unstated, relayed=relayed,
                          card_rounds=None if card_rounds is None else len(card_rounds),
                          gate_rounds=gate_rounds)  # fmt: skip
    if isinstance(outcome["bottleneck"], str):
        # a check refusal's bottleneck is an argument path the proposer wrote (C4: a key the tool does not declare),
        # where a profile secret may stand: the record hides every one (DECISIONS "§9.1 / §14 a check refusal's
        # bottleneck"); a declared slot name holds none, so every other trace is unchanged
        outcome["bottleneck"] = redactor.scrub(outcome["bottleneck"])
    return Trace(
        trace_id=ids.trace_id, decision_id=ids.decision_id,
        policy={"version": policy.version, "sha256": policy.sha256}, catalog_sha256=catalog.sha256,
        context={"sha256": context_sha256(context, catalog), "sources": context.source_hashes(),
                 "now": context.current_time().isoformat(), "tz": context.timezone_name},
        ballot_sha256=rounds[0].ballot_sha256 if rounds else None, rounds=[*(card_rounds or ()), *rounds], tool=tool,
        bindings=bindings,
        gates=dict(td.gates) if td is not None else {}, factors=dict(td.factors.items) if td is not None else {},
        composition=composition_doc(comp), flags=list(flags),
        outcome=outcome,
        call=_redacted_call(call, redactor).to_doc(with_ids=False) if call is not None else None,
        idempotency_key=call.idempotency_key if executed and call is not None else None,
        resumed_from=resumed_from,
        notes=redactor.scrub(list(notes) + (list(decoded.notes) if decoded is not None else [])),
        policy_input=inp.model_dump(mode="json") if inp is not None else None,
    )  # fmt: skip


# --------------------------------------------------------------------------------------------------------------------
# Verification
# --------------------------------------------------------------------------------------------------------------------


class Check(BaseModel):
    """One verification step: ``ok`` is ``True``, ``False``, or ``None`` when it could not run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    ok: bool | None
    detail: str = ""


class VerifyReport(BaseModel):
    """Result of :func:`verify`: passes when no check failed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    checks: list[Check] = Field(default_factory=list)

    @property
    def ok(self) -> bool:
        """No check failed (skipped checks do not fail)."""
        return all(check.ok is not False for check in self.checks)

    @property
    def failures(self) -> list[Check]:
        """The failed checks."""
        return [check for check in self.checks if check.ok is False]

    def __bool__(self) -> bool:
        return self.ok


CardArg = Trace | Mapping[str, Any] | Sequence[Trace | Mapping[str, Any]] | None
"""``verify(card=…)``: the trace of the card a click answered, or, for a click on a card that was itself a click's
outcome, the chain of cards, first card first (a document or a :class:`Trace` each)."""


def verify(
    trace: Trace | Mapping[str, Any],
    *,
    catalog: Catalog | None = None,
    context: Context | None = None,
    policy: Policy | None = None,
    card: CardArg = None,
    calibrators: Mapping[str, IsotonicCalibrator] | None = None,
    key: bytes | str | None = None,
) -> VerifyReport:
    """Re-check a trace with the model out of the loop (§3.9): (1) body hashes, (2) re-decoding the stored
    responses reproduces the tool and every binding, (3) values equal their options' values, (4) channels were
    allowed, (5) the composition recomputes, (6) the decision's own claims agree with each other (the policy input
    with the tool, bindings and composition; the call with the tool and bindings; an execute has a call and its
    idempotency key), (7) the policy the trace cites (same hash and version) yields the same rule and outcome; an
    execute citing another policy fails until that policy is passed (``policy``), any other outcome is then not
    replayed, an execute of a tool fails without the ``catalog`` (only the catalog says the tool's tier, and so the
    rule), and an execute without a policy input is only ``Router.check``'s grounded call of a non-critical tool,
    (8) with a ``catalog``, every secret slot holds the marker and no other slot does (``secrets``; DECISIONS "§3.5.1
    / §14 secrets never leave the host"): a redacted secret binding is re-checked by provenance, with or without the
    ``context``.

    ``calibrators`` (by tier, as the router was given them) recompute a calibrated ``C``: an execute whose
    composition names a calibrator fails ``composition`` without it.

    ``key`` (the host's trace key, ``Router(trace_key=...)``) checks authenticity (DECISIONS "§3.9 signed traces"):
    the ``signature`` check fails when the trace, or a card given with ``card=``, is unsigned, signed under another
    key, or changed since it was signed. Without a key a signed trace reports ``signature`` skipped and an unsigned
    one has no ``signature`` check (it verifies as before signing existed): consistency, not authenticity.

    Re-decoding needs the ``catalog``; with a ``context`` the round-1 Ballot is also rebuilt and compared (a trace whose
    first decoded round is a resume is re-decoded with the context only when its hash is the trace's). Without
    one, the text of a late-bound value (filled from rows or an observation) is not compared, and ``redecode`` is
    skipped, saying so, rather than passed. A click on a card has no rounds of its own: whatever it led to (an
    execute, another card, a cancel, or the open clarify of a click on ``Change…`` / ``Something else``), it is
    re-checked against the card's trace (``card``, itself verified and re-decoded, with the ``context`` when it is the
    card's), and reported unverifiable (``redecode`` skipped, saying so) without it, or when the card's own re-decode
    was skipped. A click on a card that was itself a click's outcome takes the chain of cards, first card first
    (``card=[first, second]``). An escalated decision (§4.7) is replayed as ``Router._escalate`` finishes it.
    Stored responses that fail the answer-shape guards, and notes, are reported on, never raised: the trace must then
    be the fail-closed decision the router made of them. A trace whose fields have the wrong shape (a binding's ``p``
    that is no number, a binding of no slot of the tool, a factor outside [0, 1], …) fails ``shape``, and nothing
    else is checked.
    """
    trace = trace if isinstance(trace, Trace) else Trace.from_doc(trace)
    key = trace_key_bytes(key) if key is not None else None  # an empty key is the caller's error, raised
    if isinstance(card, Sequence) and not isinstance(card, (Trace, Mapping, str)) and len(card) > MAX_CARD_CHAIN:
        detail = f"card: a chain of {len(card)} cards (at most {MAX_CARD_CHAIN} are verified)"
        return VerifyReport(checks=[Check(name="shape", ok=False, detail=detail)])
    checks: list[Check] = []
    try:
        signed = _check_signature(trace, card, key)
        if signed is not None:
            checks.append(signed)
        checks += _check_hashes(trace)
        shape = _shape_problems(trace, catalog)
        if shape:
            return VerifyReport(checks=[*checks, Check(name="shape", ok=False, detail="; ".join(shape))])
        checks += _checks(trace, catalog, context, policy, card, calibrators)
    except SHAPE_ERRORS as exc:  # a shape the explicit checks above missed: reported, never raised
        detail = f"a field verify reads has the wrong shape ({type(exc).__name__}: {str(exc)[:200]})"
        return VerifyReport(checks=[*checks, Check(name="shape", ok=False, detail=detail)])
    return VerifyReport(checks=checks)


def _check_signature(trace: Trace, card: CardArg, key: bytes | str | None) -> Check | None:
    """The ``signature`` check: with ``key``, the trace and every card trace given must be signed by it; without
    one, a signed trace says so (skipped) and an unsigned one gets no check."""
    if key is None:
        return None if trace.signature is None else Check(name="signature", ok=None, detail="signed; no key given")
    shown, earlier = _cards(card)
    traces = [("trace", trace), *((f"card {i}", c) for i, c in enumerate([*earlier, *([shown] if shown else [])], 1))]
    problems = [f"{label}: {problem}" for label, t in traces if (problem := signature_problem(t, key)) is not None]
    return Check(name="signature", ok=not problems, detail="; ".join(problems))


MAX_CARD_CHAIN = 16
"""The longest ``card=`` chain :func:`verify` follows. Each link re-verifies the cards before it, so a chain costs
more than linearly and, past the interpreter's recursion limit, raised; a longer one fails ``shape``."""


SHAPE_ERRORS = (ArithmeticError, AttributeError, LookupError, TypeError, ValueError)
"""What reading a field of an unexpected shape raises (a malformed stored trace). verify reports it as a failed
``shape`` check: a trace it cannot read verifies nothing."""


def _checks(
    trace: Trace,
    catalog: Catalog | None,
    context: Context | None,
    policy: Policy | None,
    card: CardArg,
    calibrators: Mapping[str, IsotonicCalibrator] | None = None,
) -> list[Check]:
    checks: list[Check] = []
    ballots = _stored_ballots(trace)
    if not trace.rounds and trace.resumed_from is not None:
        if _opened(trace):
            checks.append(_check_open_click(trace, card, catalog, policy, context))
        else:
            checks.append(_check_click(trace, card, catalog, policy, context))
    elif not trace.rounds and trace.outcome.get("value") == Outcome.EXECUTE.value:
        checks.append(_check_rounds_less(trace, card, catalog, policy, context))
    else:
        checks += _check_redecode(trace, ballots, catalog, context, policy)[0]
    rounds = _card_rounds(trace)
    checks.append(_check_values(trace, ballots[:rounds] if rounds is not None else ballots, catalog))
    checks.append(_check_channels(trace, catalog))
    checks.append(_check_composition(trace, policy, calibrators))
    checks.append(_check_decision(trace, catalog))
    checks.append(_check_policy(trace, policy, catalog))
    if catalog is not None:
        checks.append(_check_secrets(trace, catalog, context))
    return checks


def _is_number(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _serializable(value: Any) -> bool:
    """``value`` has a canonical JSON form (no non-finite number, no type JSON lacks)."""
    try:
        canonical_json(value)
    except (TypeError, ValueError, RecursionError):
        return False
    return True


def _strings(value: Any) -> bool:
    return value is None or isinstance(value, list) and all(isinstance(v, str) for v in value)


def _readable_context(doc: Mapping[str, Any]) -> bool:
    """The trace's ``context.now`` (ISO 8601) and ``context.tz`` (an IANA zone) build a :class:`Context`."""
    now, tz = doc.get("now"), doc.get("tz")
    if not isinstance(now, (str, type(None))) or not isinstance(tz, (str, type(None))):
        return False
    try:
        Context(messages="", now=datetime.fromisoformat(now) if now else None, tz=tz or "UTC").current_time()
    except (ArithmeticError, LookupError, TypeError, ValueError):  # OverflowError: a time out of range in its zone
        return False
    return True


def _shape_problems(trace: Trace, catalog: Catalog | None) -> list[str]:
    """Fields the checks read, in the wrong shape. The trace model types only the top level, and the checks below
    assume the router's shapes, so a stored document with another shape is reported here rather than raised on
    (what this misses still fails ``shape``: :data:`SHAPE_ERRORS`)."""
    problems: list[str] = []
    tool = trace.tool
    if tool is not None:
        if not isinstance(tool.get("chosen"), (str, type(None))) or not _is_number(tool.get("p") or 0.0):
            problems.append("tool: chosen is no name or p is no number")
        alternatives = tool.get("alternatives")
        if alternatives is not None and not (isinstance(alternatives, dict)
                                             and all(_is_number(v) for v in alternatives.values())):  # fmt: skip
            problems.append("tool: alternatives are no probabilities")
    chosen = (tool or {}).get("chosen")
    spec = catalog.get(chosen) if catalog is not None and isinstance(chosen, str) and chosen in catalog else None
    for name, binding in trace.bindings.items():
        if not _is_number(binding.get("p") or 0.0):
            problems.append(f"{name}: p is no number")
        if not isinstance(binding.get("flags") or [], list):
            problems.append(f"{name}: flags is no list")
        if not isinstance(binding.get("prov") or {}, dict):
            problems.append(f"{name}: prov is no object")
        for key in ("qid", "label", "channel", "bottom"):
            if not isinstance(binding.get(key), (str, type(None))):
                problems.append(f"{name}: {key} is no string")
        if spec is not None and name not in spec.slot_names:
            problems.append(f"{name}: not a slot of {spec.name}")
        if not _serializable(binding.get("value")):
            problems.append(f"{name}: value has no JSON form (a non-finite number?)")
    call = trace.call
    if call is not None and not (isinstance(call.get("name"), str)
                                 and isinstance(call.get("arguments", {}), dict)):  # fmt: skip
        problems.append("call: no name or arguments that are no object")
    elif call is not None:
        if not _serializable(call.get("arguments")):
            problems.append("call: arguments have no JSON form (a non-finite number?)")
        if catalog is not None and call["name"] not in catalog:
            problems.append(f"call: {call['name']} is no tool of the catalog")
        elif catalog is not None:
            called = catalog.get(call["name"])
            problems += [f"{name}: not a slot of the called {called.name}" for name in trace.bindings
                         if name not in called.slot_names]  # fmt: skip
    if not all(_is_number(f) and 0.0 <= f <= 1.0 for f in trace.factors.values()):
        problems.append("factors: not all probabilities")
    comp = trace.composition
    if comp is not None and trace.factors and not all(_is_number(comp.get(k)) for k in ("W", "PI", "L")):
        problems.append("composition: W, PI or L is no number")
    if comp is not None:
        tier = comp.get("tier")
        if tier is not None and (not isinstance(tier, str) or tier not in {t.value for t in Tier}):
            problems.append("composition: tier is no tier")
        elif tier and comp.get("calibrator") is None and trace.factors and not _is_number(comp.get("C")):
            problems.append("composition: C is no number")
        if comp.get("J") is not None and not _is_number(comp.get("J")):
            problems.append("composition: J is no number")
    if trace.policy_input is not None:
        try:
            PolicyInput.model_validate(trace.policy_input)
        except ValueError as exc:
            problems.append(f"policy_input: {type(exc).__name__}")
    outcome = trace.outcome
    if not all(isinstance(outcome.get(k), (str, type(None))) for k in ("value", "rule", "bottleneck", "shape",
                                                                         "reason")):  # fmt: skip
        problems.append("outcome: value, rule, bottleneck, shape or reason is no string")
    if not all(_strings(outcome.get(k)) for k in ("caps", "unstated", "relayed")):
        problems.append("outcome: caps, unstated or relayed is no list of strings")
    if not _readable_context(trace.context):
        problems.append("context: now is no ISO 8601 time or tz no time zone")
    return problems


def _check_hashes(trace: Trace) -> list[Check]:
    problems: list[str] = []
    skipped = 0
    for rnd in trace.rounds:
        if rnd.ballot is not None:
            try:
                ballot = Ballot.from_doc(rnd.ballot)
            except SHAPE_ERRORS as exc:  # a malformed stored Ballot: no hash to compare
                problems.append(f"round {rnd.round}: ballot unreadable ({type(exc).__name__}: {str(exc)[:120]})")
            else:
                if ballot.sha256 != rnd.ballot_sha256:
                    problems.append(f"round {rnd.round}: ballot hash mismatch")
        for i, call in enumerate(rnd.calls):
            if call.request is None:
                skipped += 1
                continue
            for part, body, digest in (("request", call.request, call.request_sha256),
                                       ("response", call.response, call.response_sha256)):  # fmt: skip
                try:
                    differs = body is not None and sha256_of(body) != digest
                except SHAPE_ERRORS:  # a non-finite number (json.loads reads NaN): no canonical form, no hash
                    problems.append(f"round {rnd.round} call {i}: {part} has no canonical form")
                    continue
                if differs:
                    problems.append(f"round {rnd.round} call {i}: {part} hash mismatch")
    detail = "; ".join(problems) or (f"{skipped} call(s) stored hash-only" if skipped else "")
    return [Check(name="hashes", ok=not problems, detail=detail)]


def _stored_ballots(trace: Trace) -> list[tuple[Ballot, list[DecisionResponse]] | None]:
    out: list[tuple[Ballot, list[DecisionResponse]] | None] = []
    for rnd in trace.rounds:
        if rnd.ballot is None or any(c.response is None for c in rnd.calls):
            out.append(None)
            continue
        try:
            ballot = Ballot.from_doc(rnd.ballot)
        except SHAPE_ERRORS:
            out.append(None)
            continue
        out.append((ballot, [DecisionResponse.from_json(c.response or {}) for c in rnd.calls]))
    return out


class _Redecoded(NamedTuple):
    """The ``redecode`` checks of a re-decoding, with the re-decoded (and replayed) call of the chosen tool and the
    resolve context it was decoded in, when it got that far."""

    checks: list[Check]
    decision: ToolDecode | None = None
    rc: ResolveContext | None = None

    @property
    def slots(self) -> Mapping[str, SlotResult]:
        return self.decision.slots if self.decision is not None else {}


def _check_redecode(
    trace: Trace,
    ballots: Sequence[tuple[Ballot, list[DecisionResponse]] | None],
    catalog: Catalog | None,
    context: Context | None,
    policy: Policy | None,
) -> _Redecoded:
    if "card_rounds" in trace.outcome:
        return _check_reply_confirmed(trace, ballots, catalog, context, policy)
    return _redecode_tail(trace, ballots, catalog, context, policy, end=len(trace.rounds) - (_gate_rounds(trace) or 0))


def _gate_rounds(trace: Trace) -> int | None:
    """``outcome["gate_rounds"]`` (:func:`build_trace`): the trailing rounds of an escalation's gate whose re-asked
    tool question did not elect the drafted tool, so the decision is the one before them (``Router._escalate``).
    Taken only when the recorded policy input is an escalating one (the ``policy`` check replays the rest), and when
    it leaves rounds before it."""
    n = trace.outcome.get("gate_rounds")
    escalating = trace.policy_input is not None and trace.policy_input.get("escalator") is True
    return n if escalating and isinstance(n, int) and not isinstance(n, bool) and 0 < n < len(trace.rounds) else None


def _card_rounds(trace: Trace) -> int | None:
    """``outcome["card_rounds"]`` (:func:`build_trace`) when it names leading rounds followed by the reply's."""
    n = trace.outcome.get("card_rounds")
    return n if isinstance(n, int) and not isinstance(n, bool) and 0 <= n < len(trace.rounds) else None


def _check_reply_confirmed(
    trace: Trace,
    ballots: Sequence[tuple[Ballot, list[DecisionResponse]] | None],
    catalog: Catalog | None,
    context: Context | None,
    policy: Policy | None,
) -> _Redecoded:
    """A free-text reply read as a check card's ``ok`` (``Router._click``): the reply round after the card's rounds
    must read the reply as the ``ok`` option with ``p ≥ 0.5`` (``confirm_card``'s one confirm action), and the
    bindings must be the card's: re-decoded from the card's rounds, or, when the card asked nothing
    (``check(verify=False)``), the proposed arguments bound with ``p = 1``. The values the card held
    (``C3.check.unstated``) became the user's on the confirmation and are compared like proposed ones."""
    from jevtools.backends.errors import JevProtocolError
    from jevtools.decode import collect_answers, decode_reply

    n = _card_rounds(trace)
    if n is None:
        return _Redecoded([Check(name="redecode", ok=False, detail="card_rounds does not name the card's rounds")])
    if catalog is None:
        return _Redecoded([Check(name="redecode", ok=None, detail="needs a catalog and stored rounds")])
    reply = ballots[n]
    if reply is None:
        return _Redecoded([Check(name="redecode", ok=None, detail="bodies not stored")])
    try:
        answers, _ = collect_answers(reply[0], reply[1])
    except JevProtocolError as exc:  # the router fails such a round closed and binds nothing of the card
        detail = f"the reply round fails the answer-shape guards ({exc}), yet the card's values were bound"
        return _Redecoded([Check(name="redecode", ok=False, detail=detail)])
    choice, p, _ = decode_reply(reply[0], answers)
    if choice != CONFIRM_OPTION or p < 0.5:
        detail = f"the reply did not confirm the card: read as {choice!r} (p = {p:.4f})"
        return _Redecoded([Check(name="redecode", ok=False, detail=detail)])
    if n > 0:
        return _redecode_tail(trace, ballots, catalog, context, policy, end=n, confirmed=True)
    call = trace.call or {}
    arguments = call.get("arguments") or {}
    problems = []
    if trace.tool is not None and trace.tool.get("chosen") != call.get("name"):
        problems.append(f"tool: {trace.tool.get('chosen')} != {call.get('name')}")
    for name, binding in trace.bindings.items():
        prov = binding.get("prov") or {}
        if not (prov.get("proposed") or prov.get("user")) or name not in arguments:
            problems.append(f"{name}: not a proposed argument")
            continue
        if value_key(arguments[name]) != value_key(binding.get("value")):
            problems.append(f"{name}: value differs")
        if not math.isclose(1.0, binding.get("p") or 0.0, abs_tol=TOLERANCE):
            problems.append(f"{name}: p differs")
    return _Redecoded([Check(name="redecode", ok=not problems, detail="; ".join(problems))])


def _check_rounds_less(
    trace: Trace,
    card: CardArg,
    catalog: Catalog | None,
    policy: Policy | None,
    context: Context | None = None,
) -> Check:
    """An execute with no rounds to re-decode that is no click (a click, ``resumed_from``, is :func:`_check_click`'s).
    ``Router.check(verify=False)`` asks nothing (``C2.check.grounded``, no policy input): its bindings must be the
    proposed values at ``p = 1``, and its grounding is re-checked only by running ``check`` again. Any other execute
    with no rounds fails."""
    from jevtools.router import RULE_CHECK_GROUNDED

    if trace.outcome.get("rule") == RULE_CHECK_GROUNDED and trace.policy_input is None:
        problems = [name for name, b in trace.bindings.items() if b.get("value") is not None
                    and not (b.get("prov") or {}).get("default")
                    and not ((b.get("prov") or {}).get("proposed")
                             and math.isclose(1.0, b.get("p") or 0.0, abs_tol=TOLERANCE))]  # fmt: skip
        if problems:
            return Check(name="redecode", ok=False, detail=f"not proposed values at p = 1: {', '.join(problems)}")
        return Check(name="redecode", ok=None, detail="asked nothing (C2.check.grounded): re-run check to "
                                                      "re-check its grounding")  # fmt: skip
    return Check(name="redecode", ok=False, detail="an execute with no rounds that decide it, and not a click")


def _check_click(
    trace: Trace,
    card: CardArg,
    catalog: Catalog | None,
    policy: Policy | None,
    context: Context | None = None,
) -> Check:
    """A click on a card (``resumed_from``, no rounds of its own), whatever it led to: an execute, another card (a
    clarify or confirm the policy gave after binding the click) or a cancel. The card's rounds decided it: with the
    card's trace (``card``), :func:`_click_problems` (or, for a cancel, :func:`_cancel_problems`) holds the click to
    the card, and the card's trace must verify and re-decode (:func:`_card_verifies`); without it the click is
    unverifiable, which the check says."""
    shown, earlier = _cards(card)
    if shown is None:
        return Check(name="redecode", ok=None, detail=f"a click on {trace.resumed_from} has no rounds of its own: "
                                                      f"unverifiable without its card's trace (card=)")  # fmt: skip
    context = _card_context(shown, context, catalog)
    if (trace.tool or {}).get("chosen") == NO_TOOL:
        problems, unchecked = _cancel_problems(trace, shown), ""
    elif _tool_clicked(trace, shown, policy):
        problems, unchecked = _card_problems(trace, shown), TOOL_CLICK
    else:
        problems, unchecked = _click_problems(trace, shown, catalog, policy, context, earlier)
    card_problems, card_unchecked = _card_verifies(shown, catalog, policy, context, earlier)
    problems += card_problems
    unchecked = "; ".join(why for why in (unchecked, card_unchecked) if why) or (NO_CATALOG if catalog is None else "")
    if not problems and unchecked:
        return Check(name="redecode", ok=None, detail=unchecked)
    return Check(name="redecode", ok=not problems, detail="; ".join(problems))


def _cards(card: CardArg) -> tuple[Trace | None, list[Trace]]:
    """``(the card a click answered, the cards before it)`` of a ``card=`` argument (one card, or a chain)."""
    if card is None:
        return None, []
    if isinstance(card, (Trace, Mapping)):
        return card if isinstance(card, Trace) else Trace.from_doc(card), []
    chain = [c if isinstance(c, Trace) else Trace.from_doc(c) for c in card]
    return (chain[-1], chain[:-1]) if chain else (None, [])


TOOL_CLICK = ("a click on a tool-menu option starts a decision of its own with the tool named; it asked nothing, so "
              "nothing is re-decoded")  # fmt: skip
"""Why a rounds-less click on a card's ``tool:<name>`` option is not re-decoded (traces of jevtools ≤ 0.2.0: a
round that asks nothing is recorded since)."""


def _tool_clicked(trace: Trace, shown: Trace, policy: Policy | None) -> bool:
    """A click on a tool-menu card's ``tool:<name>`` option (``Router._click``: a fresh decision with that tool named,
    nothing of the card kept): the card's recorded policy input gives the tool menu (``P5``, ``ask = tool_menu``)
    and the clicked tool is one of the two it offered. Only for a click that executes nothing (a rounds-less one is
    a named round that asked nothing, which only a trace of jevtools ≤ 0.2.0 leaves unrecorded): fail closed."""
    chosen = (trace.tool or {}).get("chosen")
    if shown.policy_input is None or chosen == (shown.tool or {}).get("chosen") \
            or trace.outcome.get("value") == Outcome.EXECUTE.value:  # fmt: skip
        return False
    result = evaluate(PolicyInput.model_validate(shown.policy_input), policy or Policy())
    return result.ask == "tool_menu" and chosen in (result.tools or ()) and result.rule == shown.outcome.get("rule")


def _cancel_problems(trace: Trace, shown: Trace) -> list[str]:
    """A ``cancel`` click (``Router._click``): the card's ``NO_TOOL`` picked at ``p = 1`` (``with_cancel``), so no
    call is decoded, bound or made; the ``policy`` check replays P1 on the recorded input."""
    problems = _card_problems(trace, shown)
    if not math.isclose(1.0, (trace.tool or {}).get("p") or 0.0, abs_tol=TOLERANCE):
        problems.append("tool: a cancel picks NO_TOOL at p = 1")
    if trace.bindings or trace.call is not None:
        problems.append("a cancel binds and calls nothing")
    return problems


def _click_problems(
    trace: Trace,
    shown: Trace,
    catalog: Catalog | None,
    policy: Policy | None,
    context: Context | None,
    earlier: Sequence[Trace] = (),
) -> tuple[list[str], str]:
    """Where a click's bindings depart from what its card (``shown``) decided and offered (``Router._click``), and why
    some of it could not be checked (``""`` when all of it was). The click resumes the card and keeps its tool and
    slots. Each binding is one of:

    - the card's, at the card's value, ``p``, channel and provenance; a slot the card held (``C3.check.unstated``)
      may have become the user's (channel ``user``, ``prov.user``) on an ``ok``, and only on a confirm card when
      nothing was clicked;
    - the one slot the user clicked (``prov.user``, channel ``user``, ``p = 1``), whose value the card offered
      (:func:`_click_offered`), or that slot left ``⊥missing`` at ``p = 0`` (:func:`_unbound`: a clicked late-bound
      offer whose value failed to bind), which cannot execute and is not compared;
    - after such a click, a value recomputed from it (:func:`_recomputable`: the card's binding is the late-bound
      offer the card's rounds elected and its recipe reads the clicked slot, or the slot's ``default_from`` names the
      clicked slot), at the card's channel. Only the card's rounds and the catalog say which slots those are, never
      the click's trace. With the card's context the click is replayed on the card's re-decode
      (:func:`_replayed_click`) and each such value, ``p`` and channel is compared with the replay (so is a
      recomputable value the click left at the card's); without it they are not checked, which the result says.

    A card that was itself a click's outcome is held to the decode its options were built from: the cards before it
    (``earlier``) re-decoded and their clicks replayed (:func:`_card_decode`).

    ``policy_input.confirmed`` needs a confirm (an ``ok`` on a confirm card, nothing clicked) or a pick that showed
    the complete call (a menu or runner-up option of an external or critical tool; never a yes/no)."""
    problems = _card_problems(trace, shown)
    clicked_tool, card_tool = (trace.tool or {}).get("chosen"), (shown.tool or {}).get("chosen")
    if clicked_tool != card_tool:
        problems.append(f"tool: {clicked_tool} is not the card's {card_tool}")
    if set(trace.bindings) != set(shown.bindings):
        problems.append("the bindings are not the card's slots")
    tool = catalog.get(str(card_tool)) if catalog is not None and card_tool in catalog else None
    held = set(_held(shown.outcome))
    clicked: list[str] = []
    unbound: list[str] = []
    changed: list[str] = []
    relabelled: list[str] = []
    kept: list[str] = []
    for name, binding in trace.bindings.items():
        before = shown.bindings.get(name)
        user = bool((binding.get("prov") or {}).get("user")) and binding.get("channel") == Channel.USER.value
        same = before is not None and _same_value_and_p(before, binding)
        if same and before is not None and binding.get("channel") == before.get("channel") \
                and binding.get("prov") == before.get("prov"):  # fmt: skip
            kept.append(name)
            continue
        if same and name in held and user:
            relabelled.append(name)
        elif user and math.isclose(1.0, binding.get("p") or 0.0, abs_tol=TOLERANCE):
            clicked.append(name)
        elif _unbound(binding) and before is not None and before.get("value") is not None:
            unbound.append(name)
        elif same:
            problems.append(f"{name}: the card's value at its p, but not its channel and provenance")
        elif before is not None and binding.get("channel") == before.get("channel"):
            changed.append(name)
        else:
            problems.append(f"{name}: neither the card's binding nor one the user clicked")
    if len(clicked + unbound) > 1:
        problems.append(f"one click binds one slot, not {clicked + unbound}")
    if relabelled and (clicked or unbound or shown.outcome.get("value") != Outcome.CONFIRM.value):
        problems.append(f"{relabelled}: made the user's, but the click did not confirm the card")
    redecoded = _Redecoded([])
    if (clicked or unbound) and catalog is not None and tool is not None:
        redecoded = _card_decode(shown, earlier, catalog, context, policy)
    recomputed = [name for name in changed
                  if _recomputable(tool, name, shown.bindings[name], (clicked + unbound)[:1], redecoded)]  # fmt: skip
    problems += [f"{name}: neither the card's binding nor one the user clicked, nor recomputed from a click"
                 for name in changed if name not in recomputed]  # fmt: skip
    unchecked = [f"{name}: the clicked value did not bind (⊥missing), so it is not compared" for name in unbound]
    for name in clicked[:1]:
        problem, why = _click_offered(trace.bindings[name], name, shown, tool, catalog, policy, redecoded, context)
        problems += [problem] if problem else []
        unchecked += [why] if why else []
    if recomputed and not problems and unbound:
        unchecked.append(f"{', '.join(recomputed)}: recomputed from a click whose value did not bind")
    elif recomputed and not problems:
        mismatched, why = _replayed_click(trace, clicked[0], recomputed, redecoded, context)
        problems += mismatched
        unchecked += [why] if why else []
    if clicked and not problems and context is not None:  # a value the click recomputes cannot stay the card's
        stale = [name for name in kept if _recomputable(tool, name, shown.bindings[name], clicked[:1], redecoded)]
        problems += _replayed_click(trace, clicked[0], stale, redecoded, context)[0] if stale else []
    if (trace.policy_input or {}).get("confirmed"):
        if clicked or unbound:
            if shown.outcome.get("shape") == "flag_band" or (tool is not None and tool.tier < Tier.EXTERNAL):
                problems.append("policy_input: confirmed, but the click showed no complete call")
        elif shown.outcome.get("value") != Outcome.CONFIRM.value:
            problems.append("policy_input: confirmed, but the card was not a confirm card")
    return problems, "; ".join(unchecked)


def _card_decode(
    shown: Trace,
    earlier: Sequence[Trace],
    catalog: Catalog,
    context: Context | None,
    policy: Policy | None,
) -> _Redecoded:
    """The decode a card's options were built from: its rounds' re-decode; for a card that was itself a click's
    outcome (no rounds of its own), the decode of the card before it (``earlier``) with that click replayed:
    ``Router._click`` binds the clicked value as the user's at ``p = 1`` (``bind_value``) over the earlier card's
    state, which holds the earlier clicks. A link's clicked slot is the one its click made the user's; that the card
    offered its value is checked when the link itself is verified against its card (:func:`_card_verifies`)."""
    from jevtools.decode import bind_value

    if shown.rounds or not earlier:
        return _check_redecode(shown, _stored_ballots(shown), catalog, context, policy)
    before = _card_decode(earlier[-1], earlier[:-1], catalog, context, policy)
    td, rc = before.decision, before.rc
    if td is None or rc is None:
        return before
    prior = earlier[-1].bindings
    for name, binding in shown.bindings.items():
        user = bool((binding.get("prov") or {}).get("user")) and binding.get("channel") == Channel.USER.value
        if name in td.slots and user and binding != prior.get(name) and binding.get("value") is not None \
                and math.isclose(1.0, binding.get("p") or 0.0, abs_tol=TOLERANCE):  # fmt: skip
            td = bind_value(td, name, binding["value"], rc, p=1.0, label=binding.get("label"), prov={"user": True})
    return _Redecoded(before.checks, td, rc)


def _unbound(binding: Mapping[str, Any]) -> bool:
    """A binding the router left ``⊥missing`` at ``p = 0`` (nothing bound: it can never execute)."""
    return binding.get("value") is None and binding.get("bottom") == Bottom.MISSING.value \
        and math.isclose(binding.get("p") or 0.0, 0.0)  # fmt: skip


def _recomputable(
    tool: ToolSpec | None, name: str, before: Mapping[str, Any], clicked: Sequence[str], redecoded: _Redecoded
) -> bool:
    """A value a click on another slot recomputes (``decode.rebuild_tool``): a ``default_from`` of the clicked slot
    (:func:`~jevtools.plan.sibling_source`), or one the card bound from the late-bound entry its own rounds elected
    (a template, a derivation: :func:`_elected_late_entry`) whose recipe reads the clicked slot or such a default.
    A late-bound value that reads neither (an observation handle, a template over another slot) is filled again
    from what the card filled it from, so it stays the card's and is compared with it. Neither the click's nor the
    card's ``late`` flag is read: both are claims of a trace."""
    from jevtools.kinds.late import late_dependencies
    from jevtools.plan import sibling_source

    if tool is None or not clicked or name not in tool.slot_names:
        return False
    defaults = [s.name for s in tool.slots if (source := sibling_source(tool, s)) is not None and source[0] in clicked]
    moved = {*clicked, *defaults}  # the clicked slot, and the defaults ``_refresh_late_defaults`` re-resolves from it
    if name in defaults:
        return True
    elected = _elected_late_entry(tool, name, before, redecoded.rc)
    if elected is None:
        return False
    recipe = elected[1]
    reads = late_dependencies(recipe) | {str(path).split(".", 1)[0] for path in (recipe.get("fill") or {}).values()}
    return bool(reads & moved)


def _replayed_click(
    trace: Trace, clicked: str, recomputed: Sequence[str], redecoded: _Redecoded, context: Context | None
) -> tuple[list[str], str]:
    """Replay ``Router._click`` on the card's re-decode: bind the clicked value (``bind_value``, ``p = 1``, the user's)
    and compare the values recomputed from it with the click's bindings (value, ``p``, channel). Only with the card's
    context: without it the rows' attributes a recomputed value is built from are unknown, so the values are not
    checked (returned as the reason). A recomputed value the replay cannot compute either (a bottom: the card's round
    was not rebuilt) is not checked."""
    from jevtools.decode import bind_value

    names = ", ".join(recomputed)
    td, rc = redecoded.decision, redecoded.rc
    if context is None or td is None or rc is None or clicked not in td.slots:
        return [], f"{names}: recomputed from the click, which is replayed only with the card's context"
    binding = trace.bindings[clicked]
    replay = bind_value(td, clicked, binding.get("value"), rc, p=1.0, label=binding.get("label"),
                        prov={"user": True})  # fmt: skip
    problems: list[str] = []
    skipped: list[str] = []
    for name in recomputed:
        result, stored = replay.slots.get(name), trace.bindings[name]
        if result is None or (result.is_bottom and stored.get("value") is not None):
            skipped.append(name)
            continue
        value = None if result.is_bottom else Redactor(rc.catalog).value(td.tool, name, jsonable(result.value))
        p = result.factor if result.factor is not None else result.p
        channel = result.channel.value if result.channel is not None else None
        if value_key(value) != value_key(stored.get("value")) or channel != stored.get("channel") \
                or not math.isclose(p, stored.get("p") or 0.0, abs_tol=TOLERANCE):  # fmt: skip
            problems.append(f"{name}: not the value the click recomputes")
    why = f"{', '.join(skipped)}: the replayed click does not compute it" if skipped else ""
    return problems, why


def _click_offered(
    binding: Mapping[str, Any],
    name: str,
    shown: Trace,
    tool: ToolSpec | None,
    catalog: Catalog | None,
    policy: Policy | None,
    redecoded: _Redecoded,
    context: Context | None,
) -> tuple[str, str]:
    """The clicked value must be one the card offered for the slot, as ``Router._prompt`` built its options from the
    card's decode, which the card's stored rounds re-decode (``redecoded``): on a confirm card the slot's runner-up
    (``alt:<slot>:1``); on a menu of the card's bottleneck its top values (``pick:<slot>:<i>``, ``ambiguous_k`` of
    them), its grid (§4.2.4), or ``True``/``False`` on a yes/no card. Returns ``(problem, why unchecked)``. A click
    on a late-bound offer (an observation's text, a template, a derivation) binds a value filled from the context:
    without a context it is not compared, and only a binding that is that offer filled (:func:`_names_late`) is taken
    for one."""
    if catalog is None or tool is None:
        return "", "needs a catalog to check the clicked value against the card"
    result = redecoded.slots.get(name)
    if result is None:
        return "", f"the card's rounds do not re-decode {name}: the clicked value is not checked"
    policy = policy or Policy()
    outcome = shown.outcome
    offered: list[tuple[Any, str | None]] = []
    late: list[LateOffer] = []
    if outcome.get("value") == Outcome.CONFIRM.value:
        runner = next((a for a in result.alternatives if a.part is None), None)
        offered = [(runner.value, runner.label)] if runner is not None else []
        entry = result.entries.get(value_key(runner.value)) if runner is not None else None
        late = [(entry.label, runner.value)] if runner is not None and entry is not None and entry.late else []
    elif outcome.get("value") == Outcome.CLARIFY.value and outcome.get("bottleneck") == name:
        if outcome.get("shape") == "flag_band":
            offered = [(True, None), (False, None)]
        else:
            ranked = sorted((result.dist.get(k, 0.0) for k in result.values if result.dist.get(k, 0.0) > 0),
                            reverse=True)  # fmt: skip
            floor = ranked[policy.shapes.ambiguous_k - 1] if len(ranked) >= policy.shapes.ambiguous_k else 0.0
            for key, value in result.values.items():
                if result.dist.get(key, 0.0) > 0 and result.dist[key] >= floor:
                    entry = result.entries.get(key)
                    offered.append((value, entry.label if entry is not None else None))
                    late += [(entry.label, value)] if entry is not None and entry.late is not None else []
            first = next((entry for entry in _stored_ballots(shown) if entry is not None), None)
            if first is not None:
                rc = ResolveContext(ctx=_minimal_context(shown, first[0], catalog), catalog=catalog, policy=policy)
                offered += _offered(tool, name, (), rc, None)[0]
    key, label = value_key(binding.get("value")), binding.get("label")
    redactor = Redactor(catalog)
    offered = [(redactor.value(tool, name, jsonable(v)), lb) for v, lb in offered]
    if not any(value_key(v) == key and (not lb or lb == label) for v, lb in offered):
        if context is None and _names_late(binding, late):  # the card's late offers that its menu showed
            return "", f"{name}: the click picked a late-bound offer, which is filled only with the card's context"
        return f"{name}: the clicked value is not one the card offered", ""
    return "", ""


def _same_p(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    return math.isclose(a.get("p") or 0.0, b.get("p") or 0.0, abs_tol=TOLERANCE)


def _same_value_and_p(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    return value_key(a.get("value")) == value_key(b.get("value")) and _same_p(a, b)


def _card_problems(trace: Trace, shown: Trace) -> list[str]:
    """A click trace resumes ``shown``: the card's pending id is ``resumed_from`` and the card is a card."""
    problems = []
    if "pnd_" + shown.trace_id.removeprefix("tr_") != trace.resumed_from:
        problems.append(f"the card is {shown.trace_id}, not the one of {trace.resumed_from}")
    if shown.outcome.get("value") not in (Outcome.CONFIRM.value, Outcome.CLARIFY.value):
        problems.append(f"the card's outcome is {shown.outcome.get('value')}, not a card")
    return problems


def _card_context(shown: Trace, context: Context | None, catalog: Catalog | None) -> Context | None:
    """The context a click was verified with is the card's when its hash is the one the card recorded (a click
    resumes in the card's context): the card is then verified, and re-decoded, with it."""
    if context is None or context_sha256(context, catalog) != shown.context.get("sha256"):
        return None
    return context


NO_CATALOG = "needs a catalog to re-decode the card's rounds"
"""Why a click checked against its card without a catalog is not verified (``redecode`` SKIP)."""


def _card_verifies(
    shown: Trace,
    catalog: Catalog | None,
    policy: Policy | None,
    context: Context | None = None,
    earlier: Sequence[Trace] = (),
) -> tuple[list[str], str]:
    """``(problems, why the click is unverified)``: the card's trace must verify (a failure is a problem), and a click
    is held to what the card's rounds decided, so a card whose ``redecode`` was skipped rather than passed (bodies not
    stored, a late-bound value without the context, itself a click whose own cards were not passed in ``earlier``, …)
    cannot vouch for it: the click is then reported unverified, never passed (as without ``card=``). A card that is
    itself a click is verified against the cards before it (``earlier``, the chain ``verify(card=[...])`` was given).
    Without a catalog nothing is re-decoded, the card's rounds included: the caller reports the click unverified
    (:data:`NO_CATALOG`)."""
    report = verify(shown, catalog=catalog, policy=policy, context=context, card=list(earlier) or None)
    if report.failures:
        return [f"the card's trace does not verify ({', '.join(c.name for c in report.failures)})"], ""
    redecode = next((c for c in report.checks if c.name == "redecode"), None)
    if redecode is None:
        return ["the card's trace is not re-decoded (no redecode)"], ""
    if redecode.ok is True or catalog is None:
        return [], ""
    if not shown.rounds and shown.resumed_from is not None and not earlier:
        return [], (f"the card is itself a click on {shown.resumed_from}: unverified without that card's trace too "
                    "(card=[that card, this card])")  # fmt: skip
    return [], f"the card's trace is not fully re-decoded ({redecode.detail}): the click is unverified"


def _opened(trace: Trace) -> bool:
    """The trace of a click on a card's ``open`` option (``Change…`` on a confirm card, ``Something else`` on a
    menu): ``Router._open`` answers it with an open clarify of the option's slot, reason ``change``, without a Jev
    call or a policy decision (the policy never gives that reason)."""
    outcome = trace.outcome
    return (trace.resumed_from is not None and not trace.rounds and outcome.get("value") == Outcome.CLARIFY.value
            and outcome.get("rule") == RULE_SLOT_SHAPE and outcome.get("shape") == "missing"
            and outcome.get("reason") == "change")  # fmt: skip


OPEN_CLICK_KEPT = ("policy", "policy_input", "composition", "factors", "gates")
"""What an open click records as the card did: ``Router._open`` asks no Jev and decides nothing."""


def _check_open_click(
    trace: Trace,
    card: CardArg,
    catalog: Catalog | None,
    policy: Policy | None,
    context: Context | None = None,
) -> Check:
    """A click on an ``open`` option changes nothing the card decided: with the card's trace (``card``), the click
    resumes that card, keeps its tool (and ``p``), every binding (value, ``p``, channel, bottom), its policy (version
    and hash), policy input, composition, factors and gates, opens the slot the card's option named (a confirm card's
    ``Change…``: the weakest slot of its policy input; a menu's ``Something else``: its bottleneck), and the card's
    trace verifies. Without it the click is unverifiable. The one change: a click resumes with nothing confirmed
    (``Router._click``), so the policy input of a card that was confirmed (itself a click on a complete-call option)
    is recorded with ``confirmed`` false."""
    shown, earlier = _cards(card)
    if shown is None:
        detail = (f"an open click on {trace.resumed_from} has no rounds of its own: unverifiable without its card's "
                  "trace (card=)")  # fmt: skip
        return Check(name="redecode", ok=None, detail=detail)
    problems = _card_problems(trace, shown)
    tool, card_tool = trace.tool or {}, shown.tool or {}
    if tool.get("chosen") != card_tool.get("chosen") or tool.get("call_map") != card_tool.get("call_map") \
            or not _same_p(tool, card_tool):  # fmt: skip
        problems.append(f"tool: {tool.get('chosen')} is not the card's {card_tool.get('chosen')}")
    if set(trace.bindings) != set(shown.bindings):
        problems.append("the bindings are not the card's")
    for name, binding in trace.bindings.items():
        before = shown.bindings.get(name)
        if before is None:
            continue
        kept = all(before.get(k) == binding.get(k) for k in ("channel", "bottom"))
        if not (kept and _same_value_and_p(before, binding)):
            problems.append(f"{name}: not the card's binding")
    for field in OPEN_CLICK_KEPT:
        kept_value = getattr(shown, field)
        if field == "policy_input" and isinstance(kept_value, dict) and "confirmed" in kept_value:
            kept_value = {**kept_value, "confirmed": False}
        if jsonable(getattr(trace, field)) != jsonable(kept_value):
            problems.append(f"{field}: not the card's")
    offered = {shown.outcome.get("bottleneck")}
    if shown.policy_input is not None:
        weakest = PolicyInput.model_validate(shown.policy_input).bottleneck()
        offered.add(weakest.name if weakest is not None else None)
    else:
        offered.add(None)
    if trace.outcome.get("bottleneck") not in offered:
        problems.append(f"opened {trace.outcome.get('bottleneck')}, a slot the card offered no open option for")
    card_problems, unchecked = _card_verifies(shown, catalog, policy, _card_context(shown, context, catalog), earlier)
    problems += card_problems
    if not problems and (catalog is None or unchecked):
        return Check(name="redecode", ok=None, detail=unchecked or NO_CATALOG)
    return Check(name="redecode", ok=not problems, detail="; ".join(problems))


def _redecode_tail(
    trace: Trace,
    ballots: Sequence[tuple[Ballot, list[DecisionResponse]] | None],
    catalog: Catalog | None,
    context: Context | None,
    policy: Policy | None,
    *,
    end: int,
    confirmed: bool = False,
) -> _Redecoded:
    """Re-decode the decode tail of ``trace.rounds[:end]`` and compare it with the bindings. ``confirmed``: the
    rounds are a check card's whose ``ok`` a reply confirmed (no Ballot rebuild: the context is the reply's).

    Replayed as the router decoded: the slot families a 422 isolation dropped (:func:`_dropped_families`), a resume
    round's reading of the reply (:func:`_with_reply`), and a round whose responses fail the answer-shape guards
    (:func:`_failed_round`)."""
    from jevtools.backends.errors import JevProtocolError
    from jevtools.decode import collect_answers, decode_answers
    from jevtools.plan import compile_round, first_stage, is_two_stage, merge_ballots

    if catalog is None or end == 0:
        return _Redecoded([Check(name="redecode", ok=None, detail="needs a catalog and stored rounds")])
    tail = _decode_tail(trace, end)
    stored = [ballots[i] for i in tail]
    if any(s is None for s in stored):
        return _Redecoded([Check(name="redecode", ok=None, detail="bodies not stored")])
    checks: list[Check] = []
    policy = policy or Policy()
    pools = {}
    first_mode = trace.rounds[tail[0]].mode
    plain = tail[0] == 0 and first_mode in ("turn", "loop") and not confirmed
    if context is not None and not plain and context_sha256(context, catalog) != trace.context.get("sha256"):
        # a resume or re-plan round is not rebuilt (no Ballot hash ties the context to it): only the context the
        # trace records supplies its rows, as only the card's context verifies a click (:func:`_card_context`)
        context = None
    ctx = context or _minimal_context(trace, stored[0][0], catalog)  # type: ignore[index]
    if context is not None and not confirmed and tail[0] == 0 and first_mode in ("turn", "loop"):
        # only a decision's first round is a plain compile (later ones: re-plans, escalation gates, resumes)
        ballot = stored[0][0]  # type: ignore[index]
        mode: Mode = "loop" if first_mode == "loop" else "turn"
        rebuilt = compile_round(catalog, context, policy, mode=mode, tool_choice=_tool_choice_of(ballot))
        if _check_round(trace, ballot):  # its pools are the compile's, its Ballot holds drafted values: not rebuilt
            checks.append(Check(name="ballot_rebuild", ok=None, detail=CHECK_ROUND))
        else:
            # a two-stage round (§3.5.5) sent only its first stage as round 1; the pools are the whole compile's
            staged = is_two_stage(rebuilt.ballot, policy)
            sent = first_stage(rebuilt.ballot, rebuilt.rc.limits) if staged else rebuilt.ballot
            detail = "" if sent.sha256 == trace.rounds[tail[0]].ballot_sha256 else "rebuilt Ballot differs"
            if staged and not detail:  # and the second stage, from the compile and round 1's stored tool answer
                responses = stored[0][1]  # type: ignore[index]
                detail = _second_stage_problem(trace, rebuilt.ballot, sent, responses, policy, rebuilt.rc.limits)
            checks.append(Check(name="ballot_rebuild", ok=not detail, detail=detail))
        pools = rebuilt.pools
    rows_known = bool(pools)
    if context is not None and not confirmed and not pools and first_mode == "resume":
        pools = _sibling_rows(stored[0][0], catalog, context, policy)  # type: ignore[index]
    merged = None
    answers: dict[str, Any] = {}
    for k, (index, entry) in enumerate(zip(tail, stored, strict=True)):
        assert entry is not None
        ballot, responses = entry
        merged = ballot if merged is None else merge_ballots(merged, ballot)
        try:
            round_answers, _ = collect_answers(ballot, responses)
        except JevProtocolError as exc:
            checks.append(_failed_round(trace, ballots, catalog, context, policy, index=index, decoded_before=k > 0,
                                        error=exc, confirmed=confirmed))  # fmt: skip
            return _Redecoded(checks)
        answers.update(round_answers)
    assert merged is not None
    rc = ResolveContext(ctx=ctx, catalog=catalog, policy=policy, state=merged.state if isinstance(merged.state, dict)
                        else None, mode=merged.mode, replay=True)  # fmt: skip
    decoded = decode_answers(merged, answers, rc, pools=pools, dropped=_dropped_families(trace, catalog, merged))
    proposed = _proposed(trace, merged, answers, confirmed=confirmed, redactor=Redactor(catalog))
    decoded, unrowed = _with_omitted(trace, decoded, merged, rc, pools, proposed)
    problems = _misplaced_replies(trace, ballots[:end])
    reply = _reply_reading(trace, ballots)
    rc = replace(rc, questions=merged.by_qid)
    decoded, replayed, reply_confirmed, unchecked = _with_reply(decoded, reply, trace, rc, rows=context is not None)
    decoded = _with_menu_click(decoded, trace, ballots, rc)
    problems += replayed
    if (trace.policy_input or {}).get("confirmed") and not (confirmed or reply_confirmed):
        problems.append("policy_input: confirmed, but no reply confirmed the card's call")
    compared, late = _compare_decoded(trace, decoded, with_rows=context is not None, proposed=proposed,
                                      rows_known=rows_known, rc=rc, unrowed=unrowed)  # fmt: skip
    problems += compared
    unchecked = "; ".join([unchecked] * bool(unchecked) + late)
    if problems or not unchecked:
        checks.append(Check(name="redecode", ok=not problems, detail="; ".join(problems)))
    else:
        checks.append(Check(name="redecode", ok=None, detail=unchecked))
    return _Redecoded(checks, decoded.decision, rc)


def _sibling_rows(ballot: Ballot, catalog: Catalog, context: Context, policy: Policy) -> dict[PoolKey, Pool]:
    """The rows a resume round's late defaults read (``default_from <sibling>.<attr>``, R3's currency from the
    account), rebuilt from the ``context``. The router compiled the round with the reply in its context and kept those
    pools; the replay does not rebuild them (the reply's own candidates are not in a compile of the context), so a late
    default would find no row and decode to ``⊥missing``. A plain compile of the context gives the registry's rows;
    only a candidate whose label the stored round offered for the sibling, at the same value, is kept, so a row comes
    only from the auditor's context and only where the round asked about exactly that value. Every other pool is
    left out, as before (``rows_known`` stays false)."""
    from jevtools.plan import compile_round, sibling_source

    mode: Mode = "loop" if ballot.mode == "loop" else "turn"
    asked = {question.tool for question in ballot.questions}
    heads = {(tool.name, tool.slot(source[0]).path) for tool in catalog if tool.name in asked
             for slot in tool.slots if (source := sibling_source(tool, slot)) is not None}  # fmt: skip
    if not heads:
        return {}
    rebuilt = compile_round(catalog, context, policy, mode=mode).pools
    rows: dict[PoolKey, Pool] = {}
    for key in heads:
        pool = rebuilt.get(key)
        offered = {option.label: value_key(option.value) for question in ballot.questions
                   if (question.tool, question.path) == key and question.family == "slot"
                   for option in question.options}  # fmt: skip
        kept = [c for c in (pool.candidates if pool is not None else []) if offered.get(c.label) == value_key(c.value)]
        if pool is not None and kept:
            rows[key] = pool.model_copy(update={"candidates": kept})
    return rows


CHECK_ROUND = ("a check round (Router.check: only the authorized and verify Nouls of the proposed call, compiled with "
               "its drafted values) is not rebuilt")  # fmt: skip
"""Why ``ballot_rebuild`` is skipped for a ``Router.check`` round."""


def _check_round(trace: Trace, ballot: Ballot) -> bool:
    """Whether round 1 is a ``Router.check`` round: it asks only the ``authorized`` and ``verify`` Nouls of the
    trace's call, and the bindings are the proposed call's (``prov["proposed"]``; a call without arguments has
    none). A plain compile asks a tool or slot question; this one is compiled with the drafted values of the call
    (``Router._drafted``), which the trace does not hold, so its Ballot is not rebuilt."""
    name = (trace.call or {}).get("name") or (trace.tool or {}).get("chosen")
    questions = ballot.questions
    if not questions or any(q.family not in ("authorized", "verify") or q.tool != name for q in questions):
        return False
    proposed = [bool((b.get("prov") or {}).get("proposed")) for b in trace.bindings.values()
                if not (b.get("prov") or {}).get("omitted")]  # fmt: skip
    return all(proposed)


def _second_stage_problem(
    trace: Trace, compiled: Ballot, first: Ballot, responses: Sequence[DecisionResponse], policy: Policy, limits: Limits
) -> str:
    """What is wrong with the second stage of a two-stage decision whose first stage (round 1, ``first``) was
    rebuilt (§3.5.5), or ``""``. The router asks the second stage (merged, in round 1's mode) exactly when the
    stored ``tool`` answer favours a tool owning questions; its Ballot, rebuilt from the compile and that answer
    (:func:`~jevtools.plan.second_stage`), must be the stored one, so its questions, options, values and channels
    are bound to the context as a single-stage round's are. Later same-state follow-ups (``widen``, ``fill``,
    ``verify``) are not second stages. A first stage whose responses fail the answer-shape guards asks none (the
    router failed the round closed)."""
    from jevtools.backends.errors import JevProtocolError
    from jevtools.decode import collect_answers
    from jevtools.plan import favoured_tools, second_stage

    claimed = trace.rounds[1] if len(trace.rounds) > 1 and trace.rounds[1].merged \
        and trace.rounds[1].mode == first.mode else None  # fmt: skip
    try:
        answers, _ = collect_answers(first, list(responses))
    except JevProtocolError:
        expected = None
    else:
        _, expected = second_stage(compiled, first, favoured_tools(compiled, answers.get(TOOL_QID), policy), limits)
    if claimed is None:
        return "" if expected is None else "round 2: the second stage the first stage's tool answer asks is missing"
    if expected is None:
        return f"round {claimed.round}: a second stage the first stage's tool answer does not ask"
    if claimed.ballot_sha256 != expected.sha256:
        return f"round {claimed.round}: rebuilt second stage differs"
    return ""


def _failed_round(
    trace: Trace,
    ballots: Sequence[tuple[Ballot, list[DecisionResponse]] | None],
    catalog: Catalog | None,
    context: Context | None,
    policy: Policy | None,
    *,
    index: int,
    decoded_before: bool,
    error: Exception,
    confirmed: bool,
) -> Check:
    """Round ``index``'s stored responses fail the answer-shape guards (§8.2: a missing answer, a type mismatch, a
    probability outside [0, 1]), as they did when the router collected them: ``Router._ask`` failed the round closed
    (I5), so the trace is that of a fail-closed decision. That round is the last one, the policy input is a failed
    one (the ``policy`` check replays its rule and outcome), and the tool and bindings are what the same-state rounds
    before it decoded (``decoded_before``; nothing when it opened the state). A check card's rounds, which a reply
    confirmed, were shown, so none of them failed."""
    number = trace.rounds[index].round
    problems = []
    if confirmed:
        problems.append(f"round {number} of the confirmed card fails the answer-shape guards ({error})")
    if index != len(trace.rounds) - 1:
        problems.append(f"round {number} fails the answer-shape guards ({error}), yet later rounds follow")
    if not (trace.policy_input or {}).get("failed"):
        problems.append(f"round {number} fails the answer-shape guards ({error}), but the policy input did not fail")
    if trace.tool is not None or trace.bindings:
        if not decoded_before:
            problems.append(f"a tool or bindings, though round {number} decoded nothing")
        else:
            earlier = _redecode_tail(trace, ballots, catalog, context, policy, end=index, confirmed=confirmed)
            problems += [c.detail for c in earlier.checks if c.name == "redecode" and c.ok is False]
    if problems:
        return Check(name="redecode", ok=False, detail="; ".join(problems))
    return Check(name="redecode", ok=True, detail=f"round {number} fails the answer-shape guards ({error}): the "
                                                  "decision failed closed, as recorded")  # fmt: skip


def _dropped_families(trace: Trace, catalog: Catalog, ballot: Ballot) -> set[tuple[str, tuple[str, ...]]]:
    """The slot families of the chosen tool a 422 isolation dropped (§5.6): ``Router._isolate`` records the trimmed
    Ballot, and the slot's binding is :func:`~jevtools.decode.dropped_result` (flag ``invalid``, which nothing else
    sets). A drop is taken only for a family the stored Ballot did not ask, so a slot that was asked and answered
    cannot be claimed dropped; a drop claimed for a slot never asked decodes it as a failed answer (factor 0), which
    only fails the decision closed. (A dropped leaf family of a composite slot is not a top-level drop:
    :func:`_trimmed`.)"""
    chosen = (trace.tool or {}).get("chosen")
    if not isinstance(chosen, str) or chosen not in catalog:
        return set()
    tool = catalog.get(chosen)
    out: set[tuple[str, tuple[str, ...]]] = set()
    for name, binding in trace.bindings.items():
        if "invalid" not in (binding.get("flags") or ()) or name not in tool.slot_names:
            continue
        path = tool.slot(name).path
        if not any(q.tool == tool.name and q.path == path for q in ballot.questions):
            out.add((tool.name, path))
    return out


_ISOLATION_NOTE = re.compile(r"422 isolation: dropped \[([^\[\]]*)\] \(logged as a bug\)")
"""``Router._isolate``'s note (``f"422 isolation: dropped {sorted(qids)} (logged as a bug)"``): the qids whose
families a 422 isolation dropped (the trace's only record of them)."""
_NOTED_QID = re.compile(r"'([A-Za-z0-9_.\-]{1,512})'")
"""One qid of that list, as ``repr`` writes it (qids are dotted identifiers)."""
NOTE_MAX = 65_536
"""Longer notes are not read for qids (notes are free text the hashes do not cover)."""


def _isolated_qids(trace: Trace) -> set[str]:
    """The qids the router's isolation notes name. Read with a pattern, never evaluated: a note is unhashed free text,
    and whatever it holds, verify reports rather than raises."""
    out: set[str] = set()
    for note in trace.notes:
        if len(note) > NOTE_MAX:
            continue
        match = _ISOLATION_NOTE.fullmatch(note)
        if match is not None:
            out |= set(_NOTED_QID.findall(match.group(1)))
    return out


def _trimmed(trace: Trace, tool: ToolSpec, name: str, binding: Mapping[str, Any]) -> bool:
    """A failed answer in a composite slot one of whose leaf families a 422 isolation dropped (a record's
    ``shipping.city``; the router's note names the qids). The decoder's drop matches top-level slots only, so the
    router decoded the slot from its pool, which still asks the trimmed leaf question, and found no answer (factor
    0); without the round's pools (no context) verify cannot regenerate that question, so, as for late-bound values,
    it does not compare the binding. Only a failed answer qualifies (``p = 0`` and a factor of 0, which
    ``composition`` and ``decision`` tie to the rest of the trace): skipping it can hide nothing that executes."""
    if name not in tool.slot_names or not math.isclose(binding.get("p") or 0.0, 0.0):
        return False
    if not math.isclose(trace.factors.get(name, 1.0), 0.0):
        return False
    prefix = f"{tool.id}.{tool.slot(name).qpath}."
    return any(qid.startswith(prefix) for qid in _isolated_qids(trace))


def _resume_round(trace: Trace, index: int) -> bool:
    """Round ``index`` is a resume round of a resumed decision: only such a round asks the ``reply`` Choice."""
    return trace.resumed_from is not None and 0 <= index < len(trace.rounds) and trace.rounds[index].mode == "resume"


def _misplaced_replies(trace: Trace, ballots: Sequence[tuple[Ballot, list[DecisionResponse]] | None]) -> list[str]:
    """A ``reply`` question in a round that is not a resume round of a resumed decision: the router never asks one
    there, so a trace that carries one claims a reply nobody gave."""
    return [f"round {trace.rounds[i].round} asks a reply, but is not a resume round of a resumed decision"
            for i, entry in enumerate(ballots) if entry is not None and "reply" in entry[0].by_qid
            and not _resume_round(trace, i)]  # fmt: skip


def _reply_reading(
    trace: Trace, ballots: Sequence[tuple[Ballot, list[DecisionResponse]] | None]
) -> tuple[str | None, float, Ballot | None]:
    """How a resume round read the user's free-text reply: the ``reply`` Choice of the first round (only a resume
    session's first round asks it), when that round is a resume round of a resumed decision, as ``(option id |
    "OTHER" | "CANCEL", p, that round's Ballot)``; ``(None, 0, None)`` without one."""
    from jevtools.backends.errors import JevProtocolError
    from jevtools.decode import collect_answers, decode_reply

    entry = ballots[0] if ballots else None
    if entry is None or "reply" not in entry[0].by_qid or not _resume_round(trace, 0):
        return None, 0.0, None
    try:
        answers, _ = collect_answers(entry[0], entry[1])
    except JevProtocolError:
        return None, 0.0, None
    choice, p, _ = decode_reply(entry[0], answers)
    return choice, p, entry[0]


def _with_reply(
    decoded: Decoded,
    reading: tuple[str | None, float, Ballot | None],
    trace: Trace,
    rc: ResolveContext,
    *,
    rows: bool = True,
) -> tuple[Decoded, list[str], bool, str]:
    """Replay ``Router._apply_reply``, which the router re-applies after every round of the session
    (``Router._apply_bindings``). Only the stored reply answer decides what is replayed, never the trace's own tool
    or binding claims, at ``p ≥ 0.5``; returns the replayed decode, its problems, whether the reply confirmed and why
    the picked value could not be checked (``""`` when it was):

    - ``CANCEL`` picks ``NO_TOOL`` at ``max(p, P(NO_TOOL))`` with every other tool below it
      (:func:`~jevtools.decode.with_cancel`), so the round's ``tool`` answer cannot outvote it; a cancel cannot be
      claimed for a reply that did not cancel, nor a tool for one that did;
    - ``ok`` (a confirm card's one ``confirm`` action) confirms the card's call: only such a reply lets the policy
      input claim ``confirmed``;
    - a tool-menu option (``tool:<name>``) sets that tool's ``P`` to ``p`` (:func:`~jevtools.decode.with_tool`);
    - a menu or runner-up option (``pick:<slot>:<i>``, ``alt:<slot>:<i>``) binds the slot as the user's at ``p``
      (:func:`~jevtools.decode.bind_value`, ``prov.user``, channel ``user``). The option's value is the card's, which
      the trace does not hold, so the binding must name a value the session's stored rounds offer for the slot
      (:func:`_picked`), and the bound value is that offered one. A late-bound offer (an observation's text, a
      template) is filled from the rows and observations: without a context (``rows`` false) it cannot be, so a
      binding that is the late offer filled (:func:`_names_late`: its label, and its template) keeps its value,
      unchecked, unless the picked option's text names another offered label; any other value must be an offered one;
    - ``yes``/``no`` (a yes/no menu of a flag in the Noul dead band) binds the flag the card asked about
      (:func:`_yes_no_slot`) to ``True``/``False``, likewise.

    The ``p``, channel and every value computed from a bound value are re-derived."""
    from jevtools.decode import bind_value, with_cancel, with_decision, with_tool

    choice, p, ballot = reading
    if choice is None or ballot is None or p < 0.5:
        return decoded, [], False, ""
    if choice == CANCEL:
        return with_cancel(decoded, p), [], False, ""
    if choice == CONFIRM_OPTION:
        return decoded, [], True, ""
    kind, _, rest = choice.partition(":")
    if kind == "tool" and rest:
        return with_tool(decoded, rest, p), [], False, ""
    td = decoded.decision
    if td is None:
        return decoded, [], False, ""
    label: str | None = None
    unchecked = ""
    if kind in ("pick", "alt"):
        slot = rest.rpartition(":")[0]
        if slot not in td.slots:
            return decoded, [], False, ""
        offered, late = _offered(td.tool, slot, (rc.questions or {}).values(), rc, td.slots[slot])
        binding = trace.bindings.get(slot)
        text = _reply_text(ballot, choice)
        picked, problem = _picked(slot, binding, offered, text)
        if picked is None and not rows and binding is not None and binding.get("value") is not None \
                and _names_late(binding, late):  # fmt: skip
            named = {lb for _, lb in offered if lb and text and lb in text}
            if not named or binding.get("label") in named:
                picked = (binding["value"], binding.get("label"))
                unchecked = f"{slot}: the reply picked a late-bound offer, which is filled only with a context"
        elif picked is None and binding is not None and binding.get("value") is None:
            # the router bound the late offer's template, and late binding failed: replay that exactly
            shown = {(value_key(template), lb): (template, lb) for lb, template in late if lb and text and lb in text}
            picked = next(iter(shown.values())) if len(shown) == 1 else None
        if picked is None:
            return decoded, [problem], False, ""
        value, label = picked
    elif choice in ("yes", "no"):
        found = _yes_no_slot(td.tool, ballot)
        if found is None:
            return decoded, [f"the reply answered {choice!r}, but the card asked about no single flag"], False, ""
        if found not in td.slots:
            return decoded, [], False, ""
        slot, value = found, choice == "yes"
    else:
        return decoded, [], False, ""
    rebound = bind_value(td, slot, value, rc, p=p, label=label, prov={"user": True})
    return with_decision(decoded, rebound), [], False, unchecked


def _with_menu_click(
    decoded: Decoded,
    trace: Trace,
    ballots: Sequence[tuple[Ballot, list[DecisionResponse]] | None],
    rc: ResolveContext,
) -> Decoded:
    """Replay ``Router._bind_unspeculated``: a menu pick for a tool that was not speculated (P6) runs one round with
    the tool named, whose pool holds the clicked value as a ``user`` candidate (``prov.source`` ``click``), and binds
    that value with ``p = 1`` after every round of the session. Taken only from the stored first round of a resumed
    decision that is not a resume round (a free-text reply's round may carry that candidate from the card's pool, but
    binds nothing of it), never from the trace's claims."""
    from jevtools.decode import bind_value, with_decision

    td = decoded.decision
    first = ballots[0] if ballots else None
    if td is None or first is None or trace.resumed_from is None or _resume_round(trace, 0):
        return decoded
    for question in first[0].questions:
        if question.tool != td.tool.name or len(question.path) != 1 or question.path[0] not in td.slots:
            continue
        for option in question.options:
            if (option.prov or {}).get("source") == "click" and option.channel == Channel.USER.value:
                td = bind_value(td, question.path[0], option.value, rc, p=1.0, prov={"user": True})
    return with_decision(decoded, td)


def _offered(
    tool: ToolSpec, name: str, questions: Iterable[Any], rc: ResolveContext, result: SlotResult | None
) -> tuple[list[tuple[Any, str | None]], list[LateOffer]]:
    """The values a card or a resume round offered for slot ``name`` as ``(value, label)``: the options and the
    accept/verify candidates of the slot's stored questions, the values its decode elected among (``result``; whole
    values of composite slots), and the grid of a slot without candidates (``clarify_values``, §4.2.4). All come from
    the stored rounds or the catalog, never from the trace's claims. Also the late-bound offers (their values are filled
    from rows or observations at decode time) as :data:`LateOffer` entries."""
    from jevtools.kinds.base import get_resolver

    slot = tool.slot(name)
    out: list[tuple[Any, str | None]] = []
    late: list[LateOffer] = []
    for question in questions:
        if question.tool != tool.name or question.path != slot.path:
            continue
        for option in question.options:
            late += [(option.label, option.value)] if option.late is not None else []
            out += [(option.value, option.label)] if option.late is None else []
        candidate = question.meta.get("candidate") if isinstance(question.meta, dict) else None
        if isinstance(candidate, dict) and "value" in candidate:
            late += [(None, candidate["value"])] if candidate.get("late") else []
            out += [] if candidate.get("late") else [(candidate["value"], None)]
    if result is not None:
        for key, value in result.values.items():
            entry = result.entries.get(key)
            late += [(entry.label, value)] if entry is not None and entry.late is not None else []
            out.append((value, entry.label if entry is not None else None))
    hook = getattr(get_resolver(slot.kind), "clarify_values", None)
    if callable(hook):
        out += [(c.value, c.label or None) for c in hook(tool, slot, None, rc)]
    return out, late


LateOffer = tuple[str | None, Any]
"""A late-bound offer of a stored question or a re-decode, ``(label, template)``: the option's or entry's label
(``None`` for an accept/verify candidate) and its unfilled value, whose ``⟨…⟩`` placeholders the rows or observations
fill at decode time."""
_PLACEHOLDER = re.compile(r"⟨[^⟨⟩]{0,512}⟩")


def _names_late(binding: Mapping[str, Any], late: Sequence[LateOffer]) -> bool:
    """The binding is one of the ``late`` offers, filled: its label is the offer's (where the offer has one) and its
    value is the offer's template with each placeholder filled by anything (:func:`_fills`). A binding's own ``late``
    flag is never read: it is a claim of the trace."""
    label, value = binding.get("label"), binding.get("value")
    return any((lb is None or lb == label) and _fills(value, template) for lb, template in late)


def _fills(value: Any, template: Any) -> bool:
    """``value`` is ``template`` with each ``⟨…⟩`` placeholder replaced by any text (a template wholly one placeholder,
    such as an observation's text or a derived amount, admits any value). Matched as a glob, by literal pieces in
    order, never as a regular expression built from the (unhashed, forgeable) template."""
    if not isinstance(template, str) or not _PLACEHOLDER.search(template):
        return value_key(value) == value_key(template)
    pieces = _PLACEHOLDER.split(template)
    if not any(pieces):
        return True
    if not isinstance(value, str) or not value.startswith(pieces[0]):
        return False
    end = len(value) - len(pieces[-1])
    if end < len(pieces[0]) or not value.endswith(pieces[-1]):
        return False
    at = len(pieces[0])
    for piece in pieces[1:-1]:
        found = value.find(piece, at, end)
        if found < 0:
            return False
        at = found + len(piece)
    return True


def _picked(
    name: str, binding: Mapping[str, Any] | None, offered: Sequence[tuple[Any, str | None]], text: str | None
) -> tuple[tuple[Any, str | None] | None, str]:
    """The offered value a pick bound: the binding's value and label must be an offered one (the label only where the
    offer has one). When the picked option's text (the card's option, shown to Jev) names offered labels, the
    binding's must be one of them: a reply that picked Anna Rossi cannot be rewritten into Anna Keller."""
    if binding is None or binding.get("value") is None:
        return None, f"{name}: the reply picked a value, but the slot is not bound"
    key, label = value_key(binding["value"]), binding.get("label")
    match = next(((v, lb) for v, lb in offered if value_key(v) == key and (not lb or lb == label)), None)
    if match is None:
        return None, f"{name}: the reply picked a value no stored option offers"
    named = {lb for _, lb in offered if lb and text and lb in text}
    if named and match[1] not in named:
        return None, f"{name}: the picked option names {sorted(named)}, not {match[1]!r}"
    return (match[0], match[1] or label), ""


def _reply_text(ballot: Ballot, choice: str) -> str | None:
    """The card option's text a ``reply`` option carries (its label, and the full text when the label shortens it)."""
    question = ballot.by_qid.get("reply")
    option = next((o for o in question.options if o.value == choice), None) if question is not None else None
    return None if option is None else f"{option.label}\n{option.text or ''}"


def _yes_no_slot(tool: ToolSpec, ballot: Ballot) -> str | None:
    """The flag a yes/no card asked about: ``Router._with_reply`` records the card's text as the last assistant turn
    of the resume round's state, and ``prompts.yes_no_menu`` renders it from the flag's noun; with no such turn, the
    tool's only flag. ``None`` when neither names exactly one flag."""
    from jevtools import templates
    from jevtools.prompts import CLARIFY_YES_NO

    flags = [slot for slot in tool.slots if slot.kind == "flag"]
    state = ballot.state if isinstance(ballot.state, dict) else {}
    history = state.get("history") or []
    last = history[-1] if history and isinstance(history[-1], dict) else {}
    asked = last.get("text") if last.get("role") == "assistant" else None
    named = [slot.name for slot in flags if asked == templates.render(CLARIFY_YES_NO, noun=slot.noun)]
    if len(named) == 1:
        return named[0]
    return flags[0].name if asked is None and len(flags) == 1 else None


def _with_omitted(
    trace: Trace,
    decoded: Decoded,
    ballot: Ballot,
    rc: ResolveContext,
    pools: Mapping[PoolKey, Pool],
    proposed: Mapping[str, tuple[Any, float, bool]],
) -> tuple[Decoded, frozenset[str]]:
    """Replay ``Router.check``'s rule for an argument the proposed call left out (:func:`~jevtools.decode.bind_unasked`:
    the default, else omitted): only on a check round, whose questions about the call's tool are its ``authorized``
    and ``verify`` Nouls, and only for a slot no stored question asks about. The expected binding is computed from the
    catalog and the context, never taken from the trace.

    A ``default_from <sibling>.<attr>`` is resolved, as the router resolved it, against the sibling's proposed value
    (:func:`_proposed`, the call's argument), bound first with its row's attributes from the rebuilt ``pools``.
    Without them (no context) a scalar value's row is unknown: those slots are returned as ``unrowed`` and, like
    late-bound values, not compared (:func:`_compare_decoded`)."""
    from jevtools.decode import bind_unasked, bind_value, with_decision
    from jevtools.plan import sibling_source

    td = decoded.decision
    name = (trace.call or {}).get("name")
    if td is None or td.tool.name != name:
        return decoded, frozenset()
    asked = [q for q in ballot.questions if q.tool == name]
    if any(q.family not in ("authorized", "verify") for q in asked):
        return decoded, frozenset()
    omitted = [n for n, b in trace.bindings.items() if (b.get("prov") or {}).get("omitted") and n in td.slots
               and not any(q.path == (n,) for q in asked)]  # fmt: skip
    if not omitted:
        return decoded, frozenset()
    unrowed: set[str] = set()
    rc = replace(rc, questions=ballot.by_qid)
    bound: set[str] = set()
    for slot_name in omitted:
        source = sibling_source(td.tool, td.tool.slot(slot_name))
        if source is None or source[0] not in proposed or source[0] in omitted:
            continue
        head = source[0]
        value, p, _ = proposed[head]
        slot = td.tool.slot(head)
        scalar = slot.kind != "list" and not isinstance(value, (list, Mapping))
        pool = pools.get((td.tool.name, slot.path))
        rows = [c for c in (pool.candidates if pool is not None else []) if value_key(c.value) == value_key(value)]
        if scalar and pool is None:
            unrowed.add(slot_name)
        if head in bound:
            continue
        bound.add(head)
        recorded = trace.bindings[head].get("channel")
        channel = Channel(recorded) if recorded in {c.value for c in Channel} else Channel.GENERATED
        attrs = rows[-1].attrs if scalar and rows else None  # Router.check's admitted pool keeps the last match
        td = bind_value(td, head, value, rc, p=p, channel=channel, attrs=attrs)
    return with_decision(decoded, bind_unasked(td, omitted, rc)), frozenset(unrowed)


def _tool_choice_of(ballot: Ballot) -> str | dict[str, Any]:
    """The ``tool_choice`` a stored Ballot was compiled with: no ``tool`` question and one tool considered (or one
    speculated) → that tool named (a named tool that was not speculated asks nothing); a ``tool`` Choice without
    ``NO_TOOL`` → ``required``; else ``auto``."""
    tool_question = ballot.by_qid.get("tool")
    if tool_question is None:
        speculated = [t.name for t in ballot.tools if t.speculated]
        considered = [t.name for t in ballot.tools]
        named = considered if len(considered) == 1 else speculated
        if len(named) == 1:
            return {"type": "function", "function": {"name": named[0]}}
        return "auto"
    return "auto" if NO_TOOL in tool_question.sentinels else "required"


def _decode_tail(trace: Trace, end: int | None = None) -> list[int]:
    """Indices of the rounds decoded together for the final decision (the last round plus merged predecessors);
    ``end``: of ``trace.rounds[:end]``."""
    tail = [(len(trace.rounds) if end is None else end) - 1]
    while tail[0] > 0 and trace.rounds[tail[0]].merged:
        tail.insert(0, tail[0] - 1)
    return tail


def _minimal_context(trace: Trace, ballot: Ballot, catalog: Catalog | None = None) -> Context:
    """The context re-decoding runs in without the decision's: the stored request, ``now`` and ``tz``, and a profile
    whose secret fields (every ``user.<path>`` a secret slot of the catalog reads, :mod:`jevtools.redact`) hold the
    marker the trace holds, so a secret binding re-decodes to what was recorded: verified by provenance (the slot's
    kind and source, the marker, its channel) rather than by value."""
    state = ballot.state if isinstance(ballot.state, dict) else {}
    now = trace.context.get("now")
    moment = datetime.fromisoformat(now) if now else None
    tz = trace.context.get("tz")
    if moment is not None and not tz:
        moment, tz = moment.astimezone(timezone.utc), "UTC"
    return Context(messages=str(state.get("request", "")), now=moment, tz=tz, user=_secret_profile(trace, catalog))


def _secret_profile(trace: Trace, catalog: Catalog | None) -> dict[str, Any]:
    """A profile holding the marker at every ``user.<path>`` a secret slot of the trace's tool reads."""
    chosen = (trace.tool or {}).get("chosen") or (trace.call or {}).get("name")
    if catalog is None or not isinstance(chosen, str) or chosen not in catalog:
        return {}
    tool = catalog.get(chosen)
    fields = Redactor(catalog).fields
    user: dict[str, Any] = {}
    for slot in tool.walk():
        head, _, rest = (slot.default_from or "").partition(".")
        if head != "user" or not rest or head in tool.slot_names or not is_secret_slot(tool, slot, fields):
            continue
        *parents, leaf = rest.split(".")
        node = user
        for part in parents:
            child = node.get(part)
            if not isinstance(child, dict):
                child = node[part] = {}
            node = child
        node.setdefault(leaf, SECRET_MARKER)
    return user


def _proposed(
    trace: Trace,
    ballot: Ballot,
    answers: Mapping[str, Any],
    *,
    confirmed: bool = False,
    redactor: Redactor | None = None,
) -> dict[str, tuple[Any, float, bool]]:
    """What re-decoding expects of each binding ``Router.check`` bound from the proposed call (``prov["proposed"]``)
    rather than decoded: ``(value, p, verified another value)``. The value is the call's argument; ``p`` is the
    product of the slot's ``verify`` answers (1 when none was asked). A slot whose own questions were asked (a
    ``slot`` Choice, not only ``verify`` Nouls) is decoded as usual: a proposed binding is not taken there.
    ``confirmed``: the card's ``ok`` was confirmed, which made a held proposed value the user's (``prov["user"]``,
    same value and ``p``). A slot holding a secret records the marker: the value a ``verify`` question carried is
    compared redacted as well (``redactor``, :mod:`jevtools.redact`)."""
    from jevtools.wire import NoulAnswer

    call = trace.call or {}
    arguments = call.get("arguments") or {}
    out: dict[str, tuple[Any, float, bool]] = {}
    for name, binding in trace.bindings.items():
        prov = binding.get("prov") or {}
        if not (prov.get("proposed") or (confirmed and prov.get("user"))) or name not in arguments:
            continue
        asked = [q for q in ballot.questions if q.tool == call.get("name") and q.path == (name,)]
        if any(q.family != "verify" for q in asked):
            continue
        value = arguments[name]
        parts = {value_key(v) for v in (value if isinstance(value, list) else [value])}
        p = 1.0
        other = False
        tool = str(call.get("name"))
        for question in asked:
            answer = answers.get(question.qid)
            p *= answer.noul if isinstance(answer, NoulAnswer) else 0.0
            candidate = (question.meta.get("candidate") or {}).get("value")
            if redactor is not None and redactor.holds(tool, name):
                candidate = redactor.part(tool, name, "[]" if isinstance(value, list) else None, candidate)
            other |= value_key(candidate) not in parts
        out[name] = (value, p, other)
    return out


def _compare_decoded(
    trace: Trace,
    decoded: Any,
    *,
    with_rows: bool,
    proposed: Mapping[str, tuple[Any, float, bool]] | None = None,
    rows_known: bool = True,
    rc: ResolveContext | None = None,
    unrowed: frozenset[str] = frozenset(),
) -> tuple[list[str], list[str]]:
    """Differences between the stored and the re-decoded tool and bindings (value, ``p``, and the channel of a
    value), and the bindings whose value could not be compared. Without a context (``with_rows`` false) registry
    attributes are unknown, so the text of a late-bound value (placeholders, derivations, an observation's text) is
    not compared, and the round's pools are unknown, so neither are failed answers to questions a 422 isolation
    trimmed (:func:`_trimmed`). With a context whose pools were not rebuilt (``rows_known`` false: a resume or
    re-plan round), a late-bound value the re-decode could not compute (a bottom: the rows' attributes are unknown)
    is not compared either; one it computes is. A binding is late-bound only when it fills the late-bound entry the
    stored answers elected for its slot, at that entry's label and channel (:func:`_elected_late`), never because it
    says so or because the slot offered some late-bound value; its ``p`` is still compared. A proposed binding
    (:func:`_proposed`) is compared with the call's argument and its ``verify`` answers instead. An omitted argument
    whose sibling default needs a row the replay does not have (``unrowed``, :func:`_with_omitted`: no rebuilt pools)
    is not compared either, and is reported as unchecked."""
    problems: list[str] = []
    unchecked: list[str] = []
    if trace.tool is not None:
        chosen = decoded.chosen
        if chosen != trace.tool.get("chosen"):
            problems.append(f"tool: {chosen} != {trace.tool.get('chosen')}")
        elif not math.isclose(decoded.tool_dist.get(chosen, 0.0), trace.tool.get("p") or 0.0, abs_tol=TOLERANCE):
            problems.append("tool probability differs")
    td = decoded.decision
    if td is None:
        return problems, unchecked
    redactor = Redactor(rc.catalog if rc is not None else (td.tool,))
    for name, binding in trace.bindings.items():
        if name in unrowed:
            if problem := _unrowed_problem(trace, td.tool, name, binding):
                problems.append(f"{name}: {problem}")
            else:
                unchecked.append(f"{name}: a default from a sibling's row the re-decode does not have (pass the "
                                 "context): its value is not compared")  # fmt: skip
            continue
        if proposed and name in proposed:
            value, p, other = proposed[name]
            if value_key(value) != value_key(binding.get("value")):
                problems.append(f"{name}: value differs")
            if not math.isclose(p, binding.get("p") or 0.0, abs_tol=TOLERANCE):
                problems.append(f"{name}: p differs")
            if other:
                problems.append(f"{name}: verified another value")
            channel, prov = binding.get("channel"), binding.get("prov") or {}
            if prov.get("user") and not prov.get("proposed"):  # a reply confirmed the card: the user's
                if channel != Channel.USER.value:
                    problems.append(f"{name}: channel {channel} is not the confirming user's")
            elif channel != Channel.GENERATED.value and channel != _proposed_channel(value, name, rc, with_rows):
                unchecked.append(f"{name}: the channel {channel} of a proposed value, which Router.check derived "
                                 "from the sources it matched, is not re-derived: not compared")  # fmt: skip
            continue
        result = td.slots.get(name)
        replayed = result is not None and bool(result.prov.get("user"))  # a reply's or a click's binding, replayed
        late = None if replayed or name not in td.tool.slot_names else _elected_late(td.tool, name, binding, rc)
        if late is None and not with_rows and _trimmed(trace, td.tool, name, binding):
            continue
        if result is None:
            problems.append(f"{name}: not decoded")
            continue
        if late is not None and (not with_rows or (not rows_known and result.is_bottom)):
            if not math.isclose(late, binding.get("p") or 0.0, abs_tol=TOLERANCE):
                problems.append(f"{name}: p differs")
            else:
                unchecked.append(f"{name}: a late-bound value, filled from rows or observations the re-decode does "
                                 "not have (pass the context): its text is not compared")  # fmt: skip
            continue
        value = None if result.is_bottom else redactor.value(td.tool, name, jsonable(result.value))
        if _rowless_late_default(result, value, binding):
            unchecked.append(f"{name}: a late default from a sibling's row the re-decode does not have (pass the "
                             "context the round was decided in): the value it supplies is not compared")  # fmt: skip
            continue
        if value_key(value) != value_key(binding.get("value")):
            problems.append(f"{name}: value differs")
        p = result.factor if result.factor is not None else result.p
        if not math.isclose(p, binding.get("p") or 0.0, abs_tol=TOLERANCE):
            problems.append(f"{name}: p differs")
        channel = result.channel.value if result.channel is not None else None
        if value is not None and channel != binding.get("channel"):
            problems.append(f"{name}: channel {binding.get('channel')} is not the re-decoded {channel}")
    return problems, unchecked


def _rowless_late_default(result: SlotResult, value: Any, binding: Mapping[str, Any]) -> bool:
    """The replay could not resolve the slot's late default (``default_from <sibling>.<attr>``: no row for the
    sibling's value, so its ``NOT_STATED`` mass stays on ``⊥default`` or ``decode._drop_late`` moved it to
    ``⊥missing``), and the binding is what the router makes of the same answers with the row: the replayed value at
    the replayed ``p`` (the row supplied another value) or at ``p`` plus the late default's mass (the row supplied
    this one). Anything else is compared, and differs. A resume or re-plan round whose pools are not rebuilt (no
    context, or a row no compile of the context holds) needs this; the value the row supplies is then not checked."""
    from jevtools.candidates import NOT_STATED
    from jevtools.kinds.base import LATE_DEFAULT

    pending = LATE_DEFAULT in result.dist
    if not (pending or "late default unresolved" in result.notes) or binding.get("value") is None:
        return False
    late = result.dist[LATE_DEFAULT] if pending else float(result.sentinels.get(NOT_STATED, 0.0))
    recorded = binding.get("p") or 0.0
    if value is None:
        # the late default's mass won the replay (a bottom): the router bound the value the row supplies, at its own
        # mass plus the late default's (an unstated currency that Savings' row fills)
        if not result.is_bottom or str(result.value) not in (LATE_DEFAULT, Bottom.MISSING.value):
            return False
        own = float(result.dist.get(value_key(binding.get("value")), 0.0))
        return math.isclose(recorded, min(1.0, own + late), abs_tol=TOLERANCE)
    if value_key(value) != value_key(binding.get("value")):
        return False
    p = result.factor if result.factor is not None else result.p
    return any(math.isclose(recorded, q, abs_tol=TOLERANCE) for q in (p, min(1.0, p + late)))


def _proposed_channel(value: Any, name: str, rc: ResolveContext | None, with_rows: bool) -> str | None:
    """The channel ``Router.check`` gives a proposed value that it composes from the user's turns (or, with the
    context, a trusted lookup's results): ``router._composed`` over the grounding sources, without a value the user
    only repeated after the assistant (``router._echoed``). Without the context the user's turns are the stored
    round's ``request`` and ``history``. ``None`` when it composes nothing: the value was matched in a pool the
    replay does not rebuild (only ``generated``, the least trusted channel, is then taken as recorded)."""
    from jevtools.router import _composed, _echoed, _grounding_sources

    if rc is None:
        return None
    ctx = rc.ctx
    if not with_rows:
        state = rc.state if isinstance(rc.state, Mapping) else {}
        history = [{"role": turn.get("role"), "content": str(turn.get("text", ""))}
                   for turn in state.get("history") or [] if isinstance(turn, Mapping)
                   and turn.get("role") in ("user", "assistant")]  # fmt: skip
        ctx = Context(messages=[*history, {"role": "user", "content": str(state.get("request", ""))}])
    sources = _grounding_sources(ctx)
    parts = value if isinstance(value, list) else [value]
    found = [_composed(part, sources, name) for part in parts]
    if not found or any(c is None for c in found) or any(_echoed(c.value, ctx, sources) for c in found if c):
        return None
    channels = {c.effective_channel.value for c in found if c is not None}
    return channels.pop() if len(channels) == 1 else None


def _unrowed_problem(trace: Trace, tool: ToolSpec, name: str, binding: Mapping[str, Any]) -> str | None:
    """What an omitted argument's binding whose default needs the sibling's row (``unrowed``) gets wrong in the parts
    that need no row: ``bind_unasked`` binds a default or an omission at ``p = 1`` (``⊥missing`` at 0 when nothing
    binds), and a default taken from the sibling's row keeps the sibling's channel, ``registry`` or a declared
    default's ``author``."""
    from jevtools.plan import sibling_source

    p, value, channel = binding.get("p") or 0.0, binding.get("value"), binding.get("channel")
    allowed_p = (1.0,) if value is not None else (0.0, 1.0)
    if not any(math.isclose(p, q, abs_tol=TOLERANCE) for q in allowed_p):
        return "p differs from an unasked default's"
    source = sibling_source(tool, tool.slot(name)) if name in tool.slot_names else None
    sibling = (trace.bindings.get(source[0]) or {}).get("channel") if source is not None else None
    if value is not None and channel not in {sibling, Channel.REGISTRY.value, Channel.AUTHOR.value}:
        return f"channel {channel} is neither the sibling's nor a default's"
    return None


def _channel_name(channel: Any) -> str | None:
    return None if channel is None else str(getattr(channel, "value", channel))


def _elected_late(tool: ToolSpec, name: str, binding: Mapping[str, Any], rc: ResolveContext | None) -> float | None:
    """:func:`_elected_late_entry`'s ``p``."""
    elected = _elected_late_entry(tool, name, binding, rc)
    return elected[0] if elected is not None else None


def _elected_late_entry(
    tool: ToolSpec, name: str, binding: Mapping[str, Any], rc: ResolveContext | None
) -> tuple[float, Mapping[str, Any]] | None:
    """``(p, recipe)``: the ``p`` the binding of slot ``name`` has when it is the late-bound value the stored answers
    elected, filled, and that entry's late recipe; ``None`` when it is not. Replays ``decode.late_bind`` on the slot's
    result before late binding (``decode_tool`` keeps it in ``rc.cache["slot_results"]``; late binding without the rows
    discards it): the elected entry must be a late-bound one (a template, a derivation, an observation handle), and the
    binding its template filled (:func:`_fills`) at its label and channel, re-keyed to the filled value
    (``decode.rekey``: its ``p`` is the entry's mass, pooled with an equal value). An entry the router could not fill (a
    row lacking the attribute) is discarded and the next elected entry taken, as late binding does; the walk stops at
    the first value late binding keeps as it is (any binding of it is compared). Taken from the stored rounds only:
    neither the binding's ``late`` flag nor any other late-bound offer of the slot makes it late."""
    from jevtools.decode import discard_values, rekey

    cache = rc.cache.get("slot_results") if rc is not None else None
    result = cache.get((tool.name, name)) if isinstance(cache, dict) else None
    value = binding.get("value")
    if rc is None or not isinstance(result, SlotResult) or value is None:
        return None
    slot = tool.slot(name)
    for _ in range(len(result.values) + 1):
        key = value_key(result.value) if not result.is_bottom else None
        if key is None or key not in result.values:
            return None
        entry = result.entries.get(key)
        recipe = entry.late if entry is not None else result.late
        if not recipe or not {"placeholders", "fill", "derive"} & set(recipe):
            return None  # a value late binding keeps as it is
        channel = _channel_name(result.channel)
        if binding.get("label") == result.label and binding.get("channel") == channel \
                and _fills(value, result.values[key]):  # fmt: skip
            filled = rekey(result, key, value)
            return (filled.factor if filled.factor is not None else filled.p), recipe
        after = discard_values(slot, result, [key], rc, note="late binding failed")
        if not after.is_bottom and len(after.values) >= len(result.values):
            return None
        result = after
    return None


def _check_values(
    trace: Trace, ballots: Sequence[tuple[Ballot, list[DecisionResponse]] | None], catalog: Catalog | None = None
) -> Check:
    questions = {q.qid: q for entry in ballots if entry is not None for q in entry[0].questions}
    if not questions:
        return Check(name="values", ok=None, detail="no stored Ballot")
    problems = []
    redactor = Redactor(catalog)
    for name, binding in trace.bindings.items():
        question = questions.get(binding.get("qid") or "")
        option = next((o for o in question.options if o.label == binding.get("label")), None) if question else None
        if question is None or option is None or option.late is not None or binding.get("value") is None:
            continue
        expected = redactor.value(question.tool, name, jsonable(option.value))
        if value_key(expected) != value_key(binding["value"]) and not (binding.get("prov") or {}).get("late"):
            problems.append(f"{name}: value is not its option's value")
    return Check(name="values", ok=not problems, detail="; ".join(problems))


def _check_secrets(trace: Trace, catalog: Catalog, context: Context | None = None) -> Check:
    """Secrets are recorded as the marker, and only secrets (:mod:`jevtools.redact`; DECISIONS "§3.5.1 / §14 secrets
    never leave the host"). Where the router records them:

    - in each binding and in the call's arguments, every secret path of the tool (which the catalog alone says) that
      holds a value holds :data:`~jevtools.redact.SECRET_MARKER`, and the marker appears at no other path;
    - in each stored Ballot, a sentinel marked ``secret`` and every sentinel of a question asked of a secret slot
      carry the marker as their value, and the state's ``user`` holds no secret profile field;
    - the router's own notes about a secret slot (``check: <slot> proposed …``, ``TOCTOU: <path>: …``) quote no value.

    - a binding of a slot that holds a secret, bound from anywhere but the user's own text (a profile field, a
      schema default), shows no value in its ``label``, ``alternatives`` or ``prov``: only the marker or nothing;
      the label and prov of a tool result's option that a stored Ballot offered are that option's
      (:func:`_offered_from_tool_output`).

    A trace that records a secret's value in one of these places, or claims a slot that is not secret is one, fails;
    the marker in a slot that is not secret is a profile secret the outward view hid there, recorded only with the
    policy input's ``hidden_value`` flag (which :func:`_policy_input_problems` requires). Free text elsewhere (a
    stored request body, the state's history) is not read for values without the context. With ``context`` (the
    decision's), every string and key of the trace, and every number but those of its structure (under a
    :data:`~jevtools.redact.STRUCTURAL_KEYS` key, which the router leaves alone), is searched for every profile secret
    the outward view hides (:func:`_profile_secret_leaks`): any clear copy fails (DECISIONS "§3.5.1 / §14 secrets in
    every outward text")."""
    call = trace.call or {}
    name = call.get("name") or (trace.tool or {}).get("chosen")
    redactor = Redactor(catalog)
    problems: list[str] = []
    if context is not None:
        problems += _profile_secret_leaks(trace, context, Redactor.of(catalog, context))
    # a value outside the secret paths held a profile secret: the policy input's flag, or without a policy input
    # (Router.check without verify) the trace's own flags, where the router records it then
    flags = (trace.policy_input or {}).get("flags") or () if trace.policy_input is not None else trace.flags
    hidden = HIDDEN_VALUE_FLAG in flags
    if isinstance(name, str) and name in catalog:
        paths = redactor.paths(catalog.get(name))
        for slot, binding in trace.bindings.items():
            if redactor.holds(name, slot) and binding.get("channel") != Channel.USER.value:
                offered = _offered_from_tool_output(trace, name, slot, binding)
                problems += [f"{slot}: {p}" for p in _binding_shows_secret(binding, offered=offered)]
        values = [(slot, b.get("value")) for slot, b in trace.bindings.items()]
        values += [(f"call: {slot}", v) for slot, v in (call.get("arguments") or {}).items()]
        for where, value in values:
            slot = where.removeprefix("call: ")
            if value is None:
                continue
            if any(_holds_value(value, p[1:]) for p in paths if p[:1] == (slot,)):
                problems.append(f"{where}: a secret recorded as its value")
            if not hidden and any(not under((slot, *p), paths) for p in marker_paths(value)):
                problems.append(f"{where}: the secret marker in a slot that is not secret")
        problems += _note_secrets(trace.notes, paths)
        if context is not None and SECRET_VALUE_CAP not in flags:
            problems += _uncapped_secret(trace, catalog.get(name), catalog, context)
    elif not any(isinstance(r.ballot, Mapping) for r in trace.rounds):
        return Check(name="secrets", ok=None, detail="no tool of the catalog to read the secret slots of")
    for rnd in trace.rounds:
        if isinstance(rnd.ballot, Mapping):
            problems += [f"round {rnd.round}: {p}" for p in _ballot_secrets(rnd.ballot, redactor, catalog)]
    return Check(name="secrets", ok=not problems, detail="; ".join(problems))


def _uncapped_secret(trace: Trace, tool: ToolSpec, catalog: Catalog, context: Context) -> list[str]:
    """With the decision's ``context``: an execute of a write-side ``tool`` whose call shows the marker outside the
    tool's secret paths where the conversation's one hidden secret it stands for is beyond guessing
    (:func:`jevtools.redact.unguessable`), recorded without the ``secret_value`` cap. The router shows every such call
    on a card first (``Router.check``, verified or not; the policy's cap for a decided call), and records the cap; an
    unsigned trace could otherwise drop both. A marker that may stand for more than one secret is not traced (the
    flag's absence is then not checked)."""
    if trace.outcome.get("value") != Outcome.EXECUTE.value or tool.tier < Tier.WRITE:
        return []
    arguments = (trace.call or {}).get("arguments")
    if not isinstance(arguments, Mapping) or not holds_marker(arguments):
        return []
    full = Redactor.of(catalog, context)
    if not full.unguessable:
        return []
    restored, ok = full.restore_in(dict(arguments), context)
    if not ok or not isinstance(restored, Mapping):
        return []
    if any(full.holds_unguessable(redact_value(value, full.slot_paths(tool, str(name))))
           for name, value in restored.items()):  # fmt: skip
        return [
            "call: an execute of a write-side call carrying a secret beyond guessing, without the secret_value "
            "cap (the router shows such a call on a card first)"
        ]
    return []


def _binding_shows_secret(binding: Mapping[str, Any], *, offered: bool = False) -> list[str]:
    """Where a binding of a secret slot that the user did not type shows a value: its ``label`` or an alternative's
    ``label`` or ``value`` other than the marker or a sentinel's name, or a string in its ``prov`` but the marker.
    With ``offered`` (:func:`_offered_from_tool_output`) its label and prov are a stored Ballot's option of a tool
    result, and only its alternatives are read."""
    problems: list[str] = []
    sentinels = binding.get("sentinels")
    allowed = {None, SECRET_MARKER, *(sentinels if isinstance(sentinels, Mapping) else ())}
    if not offered and binding.get("label") not in allowed:
        problems.append("its label shows a secret")
    for alt in binding.get("alternatives") or ():
        if isinstance(alt, Mapping) and any(alt.get(k) not in allowed for k in ("label", "value")):
            problems.append("an alternative shows a secret")
            break
    if not offered and any(s != SECRET_MARKER for s in _string_leaves(binding.get("prov"))):
        problems.append("its prov shows a secret")
    return problems


def _offered_from_tool_output(trace: Trace, tool: str, slot: str, binding: Mapping[str, Any]) -> bool:
    """Whether ``binding`` of ``tool``'s secret ``slot`` is a span of a tool result that a stored Ballot offered: its
    channel is ``tool_output`` and the question its ``qid`` names, asked of that slot, holds an option with the
    binding's label, channel and prov. A tool result is conversation text, as the user's own is: the outward view
    hides every profile secret in it before extraction (DECISIONS "§3.5.1 / §14 secrets in every outward text"), and
    the stored Ballot records the option in clear (its own secrets are :func:`_ballot_secrets`'), so the binding's
    label and prov show nothing the trace does not hold already. A profile field or a schema default (``registry``,
    ``author``) is never a tool result's option, and a label or prov no option has is read as before."""
    qid, label = binding.get("qid"), binding.get("label")
    if binding.get("channel") != Channel.TOOL_OUTPUT.value or not isinstance(qid, str) or not isinstance(label, str):
        return False
    for rnd in trace.rounds:
        questions = rnd.ballot.get("questions") if isinstance(rnd.ballot, Mapping) else None
        for question in questions or ():
            if not isinstance(question, Mapping) or question.get("qid") != qid or question.get("tool") != tool \
                    or question.get("path") != [slot]:  # fmt: skip
                continue
            for option in question.get("options") or ():
                if isinstance(option, Mapping) and option.get("label") == label \
                        and option.get("channel") == Channel.TOOL_OUTPUT.value \
                        and option.get("prov") == binding.get("prov"):  # fmt: skip
                    return True
    return False


def _string_leaves(value: Any) -> Iterator[str]:
    """Every string leaf of a JSON document (mapping keys are not leaves)."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for v in value.values():
            yield from _string_leaves(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _string_leaves(v)


_ID_FIELDS: dict[tuple[str, ...], frozenset[str]] = {
    (): frozenset(
        {"trace_id", "decision_id", "idempotency_key", "catalog_sha256", "ballot_sha256", "resumed_from", "signature"}
    ),
    ("context",): frozenset({"sha256"}),
    ("context", "sources"): frozenset({"*"}),
    ("rounds", "[]"): frozenset({"ballot_sha256"}),
    ("rounds", "[]", "calls", "[]"): frozenset({"request_sha256", "response_sha256"}),
}
"""The trace's own digests and ids (by where they sit in the document; ``*``: every key of that mapping), which the
profile scan does not read when they have the form of an id or a digest (:data:`_ID_FORM`): a slot or argument whose
name ends in ``_id`` is read like any other, and so is an id field holding anything else."""

_ID_FORM = re.compile(r"[a-z]+_[0-9a-f]{8,64}|sha256:[0-9a-f]{64}|hmac-sha256:[0-9a-f]{64}")
"""An id the router derives (``tr_…``, ``pnd_…``, ``idem_…``), a digest (``sha256:<hex>``) or a signature."""

_CLOCK_FIELDS = frozenset({("created_at",), ("context", "now")})
"""Where the trace records the clock (read like any other string when it is no ISO timestamp)."""

_ISO_TIME = re.compile(r"\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?")
"""A string that is a date or an ISO timestamp (``created_at``, the clock in ``context.now`` and every state)."""

_STEP_PREFIX = re.compile(r"Step -?\d+: ")
"""The step a progress line opens with (``Observation.progress_line``): a number of the state's structure."""

_BOUND_FIELDS = frozenset({"value", "label", "alternatives"})
"""The fields of a binding that hold the bound value or its rivals."""


def _profile_secret_leaks(trace: Trace, context: Context, redactor: Redactor) -> list[str]:
    """Where the trace document holds a profile secret of ``context`` that the outward view hides
    (:attr:`jevtools.redact.Redactor.secrets` of ``Redactor.of(catalog, context)``: the values a secret slot reads,
    under a secret name at any depth or a declared path, of at least :data:`~jevtools.redact.MIN_SECRET_TEXT`
    characters, none a catalog or template text) as a whole token (:func:`~jevtools.redact.secret_pattern`) in any
    string or mapping key, or as a number but one of the document's structure (under a
    :data:`~jevtools.redact.STRUCTURAL_KEYS` key: a span, a step, ``usage``, ``latency_ms``, a probability), but the
    trace's own digests and ids in their form (:data:`_ID_FIELDS`) and the clock at its two places. The router hides
    every copy, weak ones (a PIN) and the ones the user typed too, in the stored rounds, bindings, call, notes and
    context hash alike (DECISIONS "§3.5.1 / §14 secrets in every outward text"), so any clear copy is a leak; a
    number of the trace's structure is no copy, and the router leaves it alone."""
    if not redactor.secrets:
        return []
    found: list[str] = []
    # a formatted or cut copy (copy_patterns) that the conversation itself writes is the writer's own text, which the
    # router shows LLMs and Jev as it is (Redactor.outward hides whole tokens only): no leak
    said = [t for item in [*context.messages, *context.observations]
            for t in _string_leaves(item.model_dump(mode="json"))]  # fmt: skip
    written = {copy for t in said for copy in redactor.copies_in(t)}  # the same copy pattern, never a substring

    def leaks(text: str) -> bool:
        if not redactor.hides(text):
            return False
        if redactor.scrub_doc(text, copies=False) != text:
            return True
        return any(copy not in written for copy in redactor.copies_in(text))

    def walk(node: Any, path: str, where: tuple[str, ...], mode: int) -> None:
        if isinstance(node, Mapping):
            skipped = _ID_FIELDS.get(where, frozenset())
            for k, v in node.items():
                key, here = str(k), f"{path}.{k}" if path else str(k)
                if redactor.hides(key):
                    found.append(f"a key of {path or '(root)'}")
                if (key in skipped or "*" in skipped) and (v is None or isinstance(v, str) and _ID_FORM.fullmatch(v)):
                    continue
                walk(v, here, (*where, key), number_mode(mode, key))
        elif isinstance(node, (list, tuple)):
            for i, v in enumerate(node):
                walk(v, f"{path}[{i}]", (*where, "[]"), mode)
        elif isinstance(node, str):
            if where in _CLOCK_FIELDS and _ISO_TIME.fullmatch(node):
                return
            if where[-2:] == ("progress", "[]"):
                node = _STEP_PREFIX.sub("", node, count=1)  # an observation's step is structure, kept by the router
            if leaks(node):
                found.append(path or "(root)")
        elif isinstance(node, (int, float)) and not isinstance(node, bool) and scrubs_numbers(mode):
            if redactor.hides(node):
                found.append(path or "(root)")

    walk(trace.to_doc(), "", (), DOCUMENT)
    return [f"{where}: holds a secret value of the profile" for where in dict.fromkeys(found)]


def _ballot_secrets(ballot: Mapping[str, Any], redactor: Redactor, catalog: Catalog) -> list[str]:
    """Where a stored Ballot document holds a secret: a sentinel value (marked ``secret``, or of a question asked of
    a secret slot) other than the marker, a secret profile field in ``state.user``, or a value other than the marker
    under a secret-named key deeper in it (:func:`jevtools.kinds.base.secret_key`)."""
    problems: list[str] = []
    state = ballot.get("state")
    user = state.get("user") if isinstance(state, Mapping) else None
    if isinstance(user, Mapping):
        problems += [f"state.user.{key}: a secret profile field" for key in user
                     if secret_field(str(key), redactor.fields)]  # fmt: skip
        problems += [f"state.user.{path}: a secret profile value" for path in _named_secrets(user)]
    for question in ballot.get("questions") or ():
        if not isinstance(question, Mapping):
            continue
        tool, path = question.get("tool"), question.get("path")
        whole = (isinstance(tool, str) and tool in catalog and isinstance(path, list)
                 and under([str(p) for p in path], redactor.paths(tool)))  # fmt: skip
        sentinels = question.get("sentinels")
        for sid, sentinel in sentinels.items() if isinstance(sentinels, Mapping) else ():
            if not isinstance(sentinel, Mapping) or sentinel.get("value") is None:
                continue
            if (whole or sentinel.get("secret") is True) and sentinel["value"] != SECRET_MARKER:
                problems.append(f"{question.get('qid')}: {sid} holds a secret's value")
    return problems


def _named_secrets(value: Any, path: str = "", parent: str | None = None) -> Iterator[str]:
    """The paths of the nested values under a secret-named key (:func:`jevtools.kinds.base.secret_nested`: a secret
    value's name, or any name with a secret word) that are neither ``None`` nor the marker (the top level is
    :func:`secret_field`'s)."""
    from jevtools.kinds.base import secret_nested

    if isinstance(value, Mapping):
        for k, v in value.items():
            here = f"{path}.{k}" if path else str(k)
            if path and secret_nested(str(k), parent) and v is not None and v != SECRET_MARKER:
                yield here
            else:
                yield from _named_secrets(v, here, str(k))
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _named_secrets(v, path, parent)


_CHECK_NOTE = re.compile(r"check: (\S+) proposed (.*?); offered (.*)\Z", re.DOTALL)
_TOCTOU_NOTE = re.compile(r"TOCTOU: (\S+): (.*)\Z", re.DOTALL)
_SECRET_GONE = "a secret value no longer available"


def _note_secrets(notes: Sequence[str], paths: Sequence[Sequence[str]]) -> list[str]:
    """The router's notes about a secret slot that quote a value: a ``check`` note on a slot that is itself secret
    shows the marker proposed and offered, and a ``TOCTOU`` note on a secret path says only that it is gone."""
    problems: list[str] = []
    marker = repr(SECRET_MARKER)
    whole = {tuple(p) for p in paths}
    for i, note in enumerate(notes):  # named by index: the report must not quote the secret it found
        if (m := _CHECK_NOTE.match(note)) and (m.group(1),) in whole:
            offered = [o.strip() for o in m.group(3).strip("[]").split(",") if o.strip()]
            if m.group(2) != marker or any(o != marker for o in offered):
                problems.append(f"notes[{i}]: a secret quoted")
        elif (m := _TOCTOU_NOTE.match(note)) and under(m.group(1).split("."), paths) and m.group(2) != _SECRET_GONE:
            problems.append(f"notes[{i}]: a secret quoted")
    return problems


def _holds_value(value: Any, path: Sequence[str]) -> bool:
    """Whether ``value`` holds something other than the marker (or ``None``) at ``path`` (``[]``: any item)."""
    if value is None:
        return False
    if not path:
        return bool(value != SECRET_MARKER)
    head, rest = path[0], path[1:]
    if head == "[]":
        return isinstance(value, list) and any(_holds_value(item, rest) for item in value)
    return isinstance(value, Mapping) and head in value and _holds_value(value[head], rest)


def _check_channels(trace: Trace, catalog: Catalog | None) -> Check:
    if catalog is None or trace.call is None:
        return Check(name="channels", ok=None, detail="needs a catalog and a call")
    tool = catalog.get(trace.call["name"])
    held = _held_channels(trace.outcome) or _overridden_hold(trace.outcome)
    problems = []
    for name, channel in _violations(trace, tool).items():
        # a C3 card holds the proposer's numbers (generated), a C6 card values only a tool result showed, shown
        if held.get(name) != channel:
            problems.append(f"{name}: channel {channel} not allowed")
    return Check(name="channels", ok=not problems, detail="; ".join(problems))


def _violations(trace: Trace, tool: ToolSpec) -> dict[str, str]:
    """Bound slots whose channel is outside the slot's allow-list (I2), with that channel."""
    out: dict[str, str] = {}
    for name, binding in trace.bindings.items():
        channel = binding.get("channel")
        if channel is None or binding.get("value") is None or (binding.get("prov") or {}).get("default"):
            continue
        if channel not in {c.value for c in tool.slot(name).channels}:
            out[name] = channel
    return out


def _overridden_hold(outcome: Mapping[str, Any]) -> dict[str, str]:
    """The slots a ``Router.check`` hold would have held (``outcome["unstated"]``/``["relayed"]``) when the policy's
    verdict was neither an execute nor a confirm, so no hold was made (an ``authorized`` doubt abstains: P4): the
    router records them, and the replay and the channel check read them like a hold's (:func:`_check_overridden_hold`).
    Empty for a hold itself (:func:`_held_channels`) and for an execute or a confirm, which a computed hold always
    turns into the hold."""
    from jevtools.router import RULE_CHECK_RELAYED, RULE_CHECK_UNSTATED

    if outcome.get("rule") in (RULE_CHECK_UNSTATED, RULE_CHECK_RELAYED):
        return {}
    if outcome.get("value") in (Outcome.EXECUTE.value, Outcome.CONFIRM.value):
        return {}
    held = {str(name): Channel.GENERATED.value for name in outcome.get("unstated") or []}
    held.update({str(name): Channel.TOOL_OUTPUT.value for name in outcome.get("relayed") or []})
    return held


def _held(outcome: Mapping[str, Any]) -> list[str]:
    """The slots a stored ``C3.check.unstated`` or ``C6.check.relayed`` card holds (``outcome["unstated"]``, then
    ``outcome["relayed"]``); empty for any other outcome."""
    return list(_held_channels(outcome))


def _held_channels(outcome: Mapping[str, Any]) -> dict[str, str]:
    """:func:`_held`, each slot with the channel its held value carries: ``generated`` (a number only the proposer
    states, ``unstated``) or ``tool_output`` (a value only a tool result showed before the user typed it,
    ``relayed``)."""
    from jevtools.router import RULE_CHECK_RELAYED, RULE_CHECK_UNSTATED

    if outcome.get("rule") not in (RULE_CHECK_UNSTATED, RULE_CHECK_RELAYED):
        return {}
    if outcome.get("value") != Outcome.CONFIRM.value:
        return {}
    held = {str(name): Channel.GENERATED.value for name in outcome.get("unstated") or []}
    held.update({str(name): Channel.TOOL_OUTPUT.value for name in outcome.get("relayed") or []})
    return held


def _check_composition(
    trace: Trace, policy: Policy | None, calibrators: Mapping[str, IsotonicCalibrator] | None = None
) -> Check:
    """W, Π and L recompute from the factors, and C from them, the tier's composition rule and, when the trace names
    a calibrator, that calibrator (``calibrators``, by tier, as the router was given them; ``confidence.finalize``).
    A calibrated C is never above W (the coherence cap). Without the named calibrator C is not recomputed: an
    execute then fails (its C, which the policy replays, would be free), any other outcome is reported unchecked.
    With ``calibrators`` fitted for the composition's tier, the composition must name that calibrator: the router
    always applies it, so one that names none (C back at the uncalibrated prior) or another one fails."""
    comp = trace.composition
    if comp is None or not trace.factors:
        return Check(name="composition", ok=None, detail="no composition recorded")
    policy = policy or Policy()
    recomputed = compose(trace.factors, comp.get("J"))
    problems = [f"{key} differs" for key in ("W", "PI", "L") if not math.isclose(getattr(recomputed, key), comp[key],
                                                                                 abs_tol=TOLERANCE)]  # fmt: skip
    name = comp.get("calibrator")
    unchecked = ""
    if name is not None and _is_number(comp.get("C")) and comp["C"] > recomputed.W + TOLERANCE:
        problems.append("C is above W")
    if comp.get("tier"):
        prior = prior_of(recomputed, policy.tier(Tier(comp["tier"])).composition)
        fitted = (calibrators or {}).get(str(comp["tier"]))
        c: float | None = None
        if fitted is not None and fitted.fitted and fitted.name != name:
            # the router applies a fitted calibrator of the tier whenever it has one (confidence.finalize): a
            # composition naming none, or another one, was not made with these calibrators
            problems.append(f"C was calibrated by {name!r}, but {fitted.name!r} is fitted for its tier")
        elif name is None:
            c = min(prior, recomputed.W)
        elif fitted is not None and fitted.fitted and fitted.name == name:
            c = min(fitted.predict(prior), recomputed.W)
        else:
            unchecked = f"C was calibrated by {name!r}, which verify was not given (pass calibrators)"
        if c is not None and not math.isclose(c, comp["C"], abs_tol=TOLERANCE):
            problems.append("C differs")
    if unchecked and trace.outcome.get("value") == Outcome.EXECUTE.value:
        problems.append(f"an execute whose {unchecked}")
    if problems or not unchecked:
        return Check(name="composition", ok=not problems, detail=", ".join(problems))
    return Check(name="composition", ok=None, detail=unchecked)


def _check_decision(trace: Trace, catalog: Catalog | None) -> Check:
    """The decision's own claims agree with each other, so none can be swapped in alone: the policy only replays its
    recorded input, re-decoding sees only the tool and the bindings, and the hashes are no signatures. An execute
    has a call of the chosen tool and the idempotency key of that call; the call's arguments are exactly the bound
    bindings' values (no other key, none left out); the policy input elected the trace's tool at its probabilities,
    with the bindings' slots, factors and channels, the composition's ``C``, the ``authorized`` gate and the tool's
    tier."""
    problems: list[str] = []
    tool = trace.tool or {}
    chosen = tool.get("chosen")
    call = trace.call
    if trace.outcome.get("value") == Outcome.EXECUTE.value:
        if call is None:
            problems.append("an execute without a call")
        elif trace.idempotency_key != idempotency_key(trace.trace_id, call["name"], call.get("arguments") or {}):
            problems.append("idempotency_key is not the call's")
    elif trace.idempotency_key is not None:
        problems.append("an idempotency key without an execute")
    if call is not None and trace.tool is not None and call.get("name") != chosen:
        problems.append(f"call: {call.get('name')} is not the chosen {chosen}")
    if call is not None and trace.tool is not None:
        arguments = call.get("arguments") or {}
        bound = {name for name, binding in trace.bindings.items() if binding.get("value") is not None}
        if set(arguments) - bound:
            problems.append(f"call: {sorted(set(arguments) - bound)} bound by no binding")
        if bound - set(arguments):
            problems.append(f"call: bound {sorted(bound - set(arguments))} missing")
        for name in sorted(bound & set(arguments)):
            if value_key(arguments[name]) != value_key(trace.bindings[name]["value"]):
                problems.append(f"call: {name} is not the bound value")
    if trace.policy_input is not None:
        problems += _policy_input_problems(trace, PolicyInput.model_validate(trace.policy_input), catalog)
    if catalog is not None and trace.catalog_sha256 != catalog.sha256:
        # the tiers, channels and secret paths verify reads are this catalog's: a trace of another tool list (or one
        # whose digest field was edited) is not checked against it
        problems.append("catalog_sha256 is not the catalog's")
    return Check(name="decision", ok=not problems, detail="; ".join(problems))


def _policy_input_problems(trace: Trace, inp: PolicyInput, catalog: Catalog | None) -> list[str]:
    """Where the recorded policy input disagrees with the trace's tool, bindings, factors and composition (a failed
    round's input carries none of them, and :func:`~jevtools.policy.evaluate` never executes it)."""
    if inp.failed:
        return []
    problems: list[str] = []
    tool = trace.tool or {}
    if inp.chosen != tool.get("chosen"):
        problems.append(f"policy_input: chosen {inp.chosen} is not the tool {tool.get('chosen')}")
    elif trace.tool is not None:
        if not math.isclose(inp.chosen_p, tool.get("p") or 0.0, abs_tol=TOLERANCE):
            problems.append("policy_input: the tool's probability differs")
        rivals = {k: v for k, v in inp.tools.items() if k != inp.chosen and v >= 0.01}
        listed = tool.get("alternatives") or {}
        if set(rivals) != set(listed) or any(not math.isclose(v, listed[k], abs_tol=TOLERANCE)
                                             for k, v in rivals.items()):  # fmt: skip
            problems.append("policy_input: the alternatives differ")
        if inp.call_map != tool.get("call_map"):
            problems.append("policy_input: call_map differs")
    if {s.name for s in inp.slots} != set(trace.bindings):
        problems.append("policy_input: its slots are not the bindings")
    for slot in inp.slots:
        binding = trace.bindings.get(slot.name)
        if binding is None:
            continue
        if slot.factor is not None and not math.isclose(slot.factor, binding.get("p") or 0.0, abs_tol=TOLERANCE):
            problems.append(f"policy_input: {slot.name} factor differs")
        bottom = binding.get("bottom")
        if slot.channel != (binding.get("channel") if bottom is None else None):
            problems.append(f"policy_input: {slot.name} channel differs")
        if slot.bottom != (None if bottom == Bottom.OMIT.value else bottom):
            problems.append(f"policy_input: {slot.name} bottom differs")
    for name, factor in trace.factors.items():
        binding = trace.bindings.get(name)
        if binding is not None and not math.isclose(factor, binding.get("p") or 0.0, abs_tol=TOLERANCE):
            problems.append(f"factors: {name} is not the binding's p")
    comp = trace.composition
    if inp.C is not None and comp is not None and comp.get("C") is not None \
            and not math.isclose(inp.C, comp["C"], abs_tol=TOLERANCE):  # fmt: skip
        problems.append("policy_input: C is not the composition's")
    if inp.tier is not None and comp is not None and comp.get("tier") is not None and comp["tier"] != inp.tier.value:
        problems.append("policy_input: tier is not the composition's")  # no catalog needed: the two must agree
    if trace.outcome.get("value") == Outcome.EXECUTE.value and inp.chosen_is_tool:
        # an honest execute of a tool records the tool's tier in both: two nulls would agree, replay as the external
        # tier (whose replies confirm) and skip the composition's C
        if inp.tier is None:
            problems.append("policy_input: an execute of a tool without its tier")
        if comp is None or comp.get("tier") is None:
            problems.append("composition: an execute of a tool without its tier")
    gate = trace.gates.get("authorized")
    if inp.authorized is not None and gate is not None and not math.isclose(inp.authorized, gate, abs_tol=TOLERANCE):
        problems.append("policy_input: authorized is not the gate's")
    if catalog is not None and inp.chosen_is_tool and inp.chosen in catalog:
        if inp.tier is not catalog.get(str(inp.chosen)).tier:
            problems.append("policy_input: tier is not the tool's")
        paths = Redactor(catalog).paths(str(inp.chosen))
        hidden = [name for name, b in trace.bindings.items() if isinstance(b, Mapping) and b.get("value") is not None
                  and any(not under((name, *p), paths) for p in marker_paths(b["value"]))]  # fmt: skip
        if hidden and HIDDEN_VALUE_FLAG not in inp.flags:
            # the router flags every value it hid outside the secret paths; a marker without the flag is forged
            problems.append(f"policy_input: {hidden[0]} holds the secret marker without the hidden_value flag")
    return problems


def _check_policy(trace: Trace, policy: Policy | None, catalog: Catalog | None = None) -> Check:
    policy = policy or Policy()
    if _opened(trace) or trace.policy_input is not None:
        other = _other_policy(trace, policy)
        if other is not None:
            return other
    if _opened(trace):  # its policy, policy input and composition are the card's (redecode, with card=)
        return Check(name="policy", ok=True, detail="an open click (Change…, Something else): the clarify is the "
                                                    "user's, not the policy's")  # fmt: skip
    if trace.policy_input is None:
        if "gate_rounds" in trace.outcome:
            return Check(name="policy", ok=False, detail="gate_rounds, but no policy input that escalated")
        if trace.outcome.get("value") == Outcome.EXECUTE.value:
            return _check_grounded(trace, catalog)
        return Check(name="policy", ok=None, detail="no policy input recorded")
    inp = PolicyInput.model_validate(trace.policy_input)
    if trace.outcome.get("value") == Outcome.EXECUTE.value and inp.chosen_is_tool and (
            catalog is None or inp.chosen not in catalog):  # fmt: skip
        # only the catalog ties the tier, and so the rule replayed, to the tool: a forged execute relabelled to a tier
        # whose replies confirm (in the policy input and the composition alike) is otherwise self-consistent
        return Check(name="policy", ok=False, detail=f"an execute of {inp.chosen}: its tier, and so its rule, needs "
                                                     "the catalog (pass catalog)")  # fmt: skip
    result = evaluate(inp, policy)
    if _reply_confirmed(trace, inp):
        result = require_click(result, inp, policy)
    if result.outcome is Outcome.ESCALATE:
        return _check_escalation(trace, inp, result, policy)
    if "gate_rounds" in trace.outcome:
        return Check(name="policy", ok=False, detail=f"gate_rounds, but {result.rule} does not escalate")
    same = result.rule == trace.outcome.get("rule") and result.outcome.value == trace.outcome.get("value")
    if not same and result.outcome is Outcome.EXECUTE and _test_double_capped(trace.outcome, inp):
        return Check(name="policy", ok=True, detail=f"{result.rule} capped at confirm: test-double backend")
    if not same and result.outcome is Outcome.EXECUTE and _check_reply_capped(trace.outcome, inp):
        return Check(name="policy", ok=True, detail=f"{result.rule} capped at confirm: a reply to a check card")
    if not same and _held(trace.outcome):
        return _check_hold(trace, inp, result, policy, catalog)
    if not same and _overridden_hold(trace.outcome):
        return _check_overridden_hold(trace, inp, result, policy, catalog)
    detail ="" if same else f"{result.rule}/{result.outcome.value} != {trace.outcome.get('rule')}/" \
                             f"{trace.outcome.get('value')}"  # fmt: skip
    return Check(name="policy", ok=same, detail=detail)


def _check_grounded(trace: Trace, catalog: Catalog | None) -> Check:
    """An execute without a policy input: the only one the router makes is ``Router.check``'s grounded call
    (``C2.check.grounded``: nothing was asked, or ``verify=False``), and never of a critical tool (a grounded critical
    call is a confirm card) or of a write-side call with a secret beyond guessing (flagged ``secret_value``, a card
    too; with the context, :func:`_uncapped_secret` finds one whose flag was dropped). Anything else executed without
    the policy deciding it: a policy input removed from a forged execute fails here rather than skipping the replay.
    The tool's tier needs the ``catalog``."""
    from jevtools.router import RULE_CHECK_GROUNDED

    rule = trace.outcome.get("rule")
    if rule != RULE_CHECK_GROUNDED:
        return Check(name="policy", ok=False, detail=f"an execute ({rule}) without a policy input: only "
                                                     f"{RULE_CHECK_GROUNDED} executes without one")  # fmt: skip
    name = (trace.call or {}).get("name")
    if str((trace.composition or {}).get("tier")) == Tier.CRITICAL.value:
        # the trace's own record of the tier: a grounded critical call is a confirm card, catalog or not
        return Check(name="policy", ok=False, detail=f"{RULE_CHECK_GROUNDED} executes a tool its composition "
                                                     "records as critical: a grounded critical call is a confirm "
                                                     "card")  # fmt: skip
    if catalog is None or name not in catalog:
        # only the catalog ties the tier to the tool: a forged grounded execute relabelled to a lower tier (or with
        # no composition) is otherwise self-consistent, so it fails without the catalog, as an execute with a policy
        # input does (_check_policy)
        return Check(name="policy", ok=False, detail=f"an execute of {name} ({RULE_CHECK_GROUNDED}): its tier needs "
                                                     "the catalog (pass catalog)")  # fmt: skip
    if catalog.get(str(name)).tier >= Tier.CRITICAL:
        return Check(name="policy", ok=False, detail=f"{RULE_CHECK_GROUNDED} executes a critical tool: a grounded "
                                                     "critical call is a confirm card")  # fmt: skip
    if catalog.get(str(name)).tier >= Tier.WRITE and SECRET_VALUE_CAP in trace.flags:
        return Check(name="policy", ok=False, detail=f"{RULE_CHECK_GROUNDED} executes a write-side call flagged "
                                                     "secret_value: such a call is a confirm card")  # fmt: skip
    return Check(name="policy", ok=None, detail=f"{RULE_CHECK_GROUNDED}: no policy input recorded")


def _other_policy(trace: Trace, policy: Policy) -> Check | None:
    """The ``policy`` check when the trace cites another policy than the one it is replayed with (``None``: the same
    one, by hash and version). No hash covers ``trace.policy`` and no id is recomputed from it, so the cited version
    and hash are claims like any other: a version that is not the version of the hash it cites fails, and a trace
    that cites a policy verify was not given is not replayed. Such a trace may not execute: an execute is verified
    only by the policy it ran under (``verify(policy=...)``), so an edited version or hash cannot turn a forged
    execute's replay into a skip. Any other outcome is reported unreplayed (skipped), as before."""
    version, cited = trace.policy.get("version"), trace.policy.get("sha256")
    if cited == policy.sha256 and version == policy.version:
        return None
    if cited == policy.sha256:
        return Check(name="policy", ok=False, detail=f"policy version {version} is not the version of the policy "
                                                     f"whose hash it cites ({policy.version})")  # fmt: skip
    detail = f"policy {version} ({cited}) is not the one replayed, {policy.version} ({policy.sha256})"
    if trace.outcome.get("value") == Outcome.EXECUTE.value:
        return Check(name="policy", ok=False, detail=f"an execute under a policy verify was not given: {detail} "
                                                     "(pass it as policy)")  # fmt: skip
    return Check(name="policy", ok=None, detail=detail)


def _reply_confirmed(trace: Trace, inp: PolicyInput) -> bool:
    """The recorded confirmation (``policy_input.confirmed``) is Jev's reading of a free-text reply, which
    ``Router._build`` holds to :func:`~jevtools.policy.require_click`. A click resumes with no rounds of its own
    (``Router._click``), and a decision with rounds is confirmed only by its resume round's ``reply`` Choice, or, on a
    check card, by the reply round after the card's (``card_rounds``); ``redecode`` checks that the reply did. So a
    confirmed trace with rounds is a reply's, whatever else it claims."""
    return inp.confirmed and bool(trace.rounds)


def _check_escalation(trace: Trace, inp: PolicyInput, result: PolicyResult, policy: Policy) -> Check:
    """Replay ``Router._escalate`` (§4.7) on a recorded input the policy escalates. A gate round that took up the
    Escalator's draft records its own policy input (which escalates no more), so an escalating input is recorded only
    when the decision ended without one, and the outcome is then exactly (``outcome_doc``) one of:

    - the handoff itself (``escalate``): the Escalator gave no call, or gave one while Jev was unavailable (not bound);
    - a coverage escalation (``P6`` not speculated, ``P7`` uncovered) without a draft of the chosen tool: the clarify
      the policy gives without an Escalator (``ask = open``), under the same rule;
    - no call (the Escalator answered in text) while Jev answered: ``abstain``, reason ``escalated_text``;
    - a draft whose gate round (``tool.regate_escalation``) re-asked the tool and elected another one: the decision
      the policy makes of the same input without an Escalator, which never executes, with the gate's rounds recorded
      after the decision's (``outcome["gate_rounds"]``, which ``redecode`` leaves out).

    The trace's notes, which no hash covers, are not read."""
    from jevtools.policy import RULE_NOT_SPECULATED

    outcome = trace.outcome
    coverage = result.reason == "uncovered" or result.rule == RULE_NOT_SPECULATED
    expected: list[tuple[PolicyResult, str]] = []
    if "gate_rounds" not in outcome:
        expected.append((result, "escalated: handed to the Escalator"))
        if coverage:
            expected.append((result.model_copy(update={"outcome": Outcome.CLARIFY, "ask": "open"}),
                             "a coverage escalation without a draft of the chosen tool: clarified as without an "
                             "Escalator"))  # fmt: skip
        else:
            expected.append((result.model_copy(update={"outcome": Outcome.ABSTAIN, "reason": "escalated_text"}),
                             "escalated: the Escalator answered in text"))  # fmt: skip
    elif not coverage and policy.tool.regate_escalation and _gate_rounds(trace) is not None:
        plain = evaluate(inp.model_copy(update={"escalator": False}), policy)
        if plain.outcome is not Outcome.EXECUTE:
            expected.append((plain, "escalated, but the gate round did not elect the drafted tool: decided as "
                                    "without an Escalator"))  # fmt: skip
    recorded = {k: v for k, v in outcome.items() if k != "gate_rounds"}
    why = next((why for finished, why in expected if outcome_doc(finished) == recorded), None)
    if why is None:
        detail = (f"{result.rule}/escalate is not finished as {outcome.get('rule')}/{outcome.get('value')}: not how "
                  "Router._escalate ends it")  # fmt: skip
        return Check(name="policy", ok=False, detail=detail)
    return Check(name="policy", ok=True, detail=why)


def _check_hold(trace: Trace, inp: PolicyInput, result: PolicyResult, policy: Policy, catalog: Catalog | None) -> Check:
    """Replay ``Router._hold_unstated``: the held slots carry the proposer's numbers (``generated``) or values only a
    tool result showed (``tool_output``); when they are the only channel violations (I2, checked with the
    ``catalog``), the policy is evaluated without that violation, and an execute or a confirm is held at the ``C3``
    (``C6``) confirm with the caps, bottleneck and reason it records. Anything else (an ``authorized`` doubt, another
    slot's violation, a different hold) fails."""
    from jevtools.router import RULE_CHECK_UNSTATED

    channels = _held_channels(trace.outcome)
    held = list(channels)
    states = {slot.name: slot for slot in inp.slots}
    if any(name not in states or states[name].channel != channel for name, channel in channels.items()):
        return Check(name="policy", ok=False, detail=f"hold of {held}: not the values the hold names")
    reason = "unstated" if trace.outcome.get("rule") == RULE_CHECK_UNSTATED else "relayed"
    if (reason == "unstated") != bool(trace.outcome.get("unstated")):
        return Check(name="policy", ok=False, detail=f"hold of {held}: not what {trace.outcome.get('rule')} holds")
    unchecked = False
    if result.outcome is Outcome.REFUSE and result.reason == "channel_violation":
        if catalog is not None and trace.call is not None:
            violating = set(_violations(trace, catalog.get(trace.call["name"])))
            if not violating <= set(held):
                detail = f"channel violations outside the hold: {sorted(violating)}"
                return Check(name="policy", ok=False, detail=detail)
        else:
            unchecked = True
        slots = [s.model_copy(update={"flags": [f for f in s.flags if f != "channel_violation"]}) for s in inp.slots]
        flags = [f for f in inp.flags if f != "channel_violation"]
        result = evaluate(inp.model_copy(update={"slots": slots, "flags": flags}), policy)
    outcome = trace.outcome
    same = (result.outcome in (Outcome.EXECUTE, Outcome.CONFIRM) and outcome.get("caps") == [*result.caps, reason]
            and outcome.get("bottleneck") == held[0] and outcome.get("reason") == reason)  # fmt: skip
    if not same:
        return Check(name="policy", ok=False, detail=f"{result.rule}/{result.outcome.value} is not held as recorded")
    if unchecked:
        return Check(name="policy", ok=None, detail="hold: the catalog is needed to check its channel violations")
    what = "numbers only the proposer states" if reason == "unstated" else "values only a tool result showed"
    return Check(name="policy", ok=True, detail=f"{result.rule} held at confirm: {what}")


def _check_overridden_hold(trace: Trace, inp: PolicyInput, result: PolicyResult, policy: Policy,
                           catalog: Catalog | None) -> Check:  # fmt: skip
    """Replay ``Router._hold_unstated`` where its verdict was no hold (:func:`_overridden_hold`): the slots it would
    have held, and only they, violate the allow-list (I2, with the ``catalog``), and the policy without that violation
    gives the recorded outcome, which is neither an execute nor a confirm (an ``authorized`` doubt: P4)."""
    channels = _overridden_hold(trace.outcome)
    states = {slot.name: slot for slot in inp.slots}
    recorded = f"{trace.outcome.get('rule')}/{trace.outcome.get('value')}"
    if any(name not in states or states[name].channel != channel for name, channel in channels.items()):
        return Check(name="policy", ok=False, detail=f"hold of {list(channels)}: not the values the hold names")
    if not (result.outcome is Outcome.REFUSE and result.reason == "channel_violation"):
        return Check(name="policy", ok=False, detail=f"{result.rule}/{result.outcome.value} != {recorded}")
    if catalog is None or trace.call is None:
        return Check(name="policy", ok=None, detail="hold: the catalog is needed to check its channel violations")
    tool = catalog.get(trace.call["name"])
    # only Router.check holds, and only a write-side call: its bindings are the proposed values, and its notes name
    # the slots it held (a hold record on any other trace, or naming other slots, is no hold the router computed)
    if tool.tier < Tier.WRITE:
        return Check(name="policy", ok=False, detail=f"hold of {list(channels)}: {tool.name} is not write-side")
    if any(not (trace.bindings.get(name, {}).get("prov") or {}).get("proposed") for name in channels):
        return Check(name="policy", ok=False, detail=f"hold of {list(channels)}: not proposed values (Router.check)")
    if _noted_hold(trace.notes) != channels:
        return Check(name="policy", ok=False, detail=f"hold of {list(channels)}: not the slots the check notes name")
    violating = set(_violations(trace, tool))
    if not violating <= set(channels):
        return Check(name="policy", ok=False, detail=f"channel violations outside the hold: {sorted(violating)}")
    slots = [s.model_copy(update={"flags": [f for f in s.flags if f != "channel_violation"]}) for s in inp.slots]
    flags = [f for f in inp.flags if f != "channel_violation"]
    replayed = evaluate(inp.model_copy(update={"slots": slots, "flags": flags}), policy)
    same = (replayed.outcome not in (Outcome.EXECUTE, Outcome.CONFIRM)
            and f"{replayed.rule}/{replayed.outcome.value}" == recorded)  # fmt: skip
    detail = "" if same else f"{replayed.rule}/{replayed.outcome.value} != {recorded}"
    return Check(name="policy", ok=same, detail=detail)


_NOTED_HOLDS: tuple[tuple[str, str], ...] = (
    ("check: numbers neither the user nor a trusted lookup states: ", Channel.GENERATED.value),
    ("check: values only a tool result showed before the user typed them: ", Channel.TOOL_OUTPUT.value),
)
"""The notes ``Router.check`` writes for the slots it holds, with the channel each held value carries."""


def _noted_hold(notes: Sequence[str]) -> dict[str, str]:
    """The slots ``Router.check``'s notes name as held (:data:`_NOTED_HOLDS`), as :func:`_overridden_hold` reads the
    outcome: a relayed slot is ``tool_output`` even when its number is unstated too."""
    held: dict[str, str] = {}
    for prefix, channel in _NOTED_HOLDS:
        for note in notes:
            if note.startswith(prefix):
                held.update({name.strip(): channel for name in note[len(prefix) :].split(",") if name.strip()})
    return held


def _check_reply_capped(outcome: Mapping[str, Any], inp: PolicyInput) -> bool:
    """The stored outcome is the Router's cap of an execute after a free-text reply to a check card that did not
    confirm it (``P9.<tier>.capped``, cap ``check_reply``)."""
    from jevtools.router import CHECK_REPLY_CAP

    tier = inp.tier or Tier.EXTERNAL
    return (outcome.get("value") == Outcome.CONFIRM.value and not inp.confirmed
            and outcome.get("rule") == tier_rule(tier, "capped")
            and CHECK_REPLY_CAP in (outcome.get("caps") or []))  # fmt: skip


def _test_double_capped(outcome: Mapping[str, Any], inp: PolicyInput) -> bool:
    """The stored outcome is the Router's test-double cap of an execute (``Router(test_double_cap=True)``)."""
    tier = inp.tier or Tier.EXTERNAL
    return (outcome.get("value") == Outcome.CONFIRM.value and tier is not Tier.READ
            and outcome.get("rule") == tier_rule(tier, TEST_DOUBLE_BAND)
            and TEST_DOUBLE_BAND in (outcome.get("caps") or []))  # fmt: skip


__all__ = [
    "CallRecord",
    "Check",
    "RoundRecord",
    "StoreBodies",
    "Trace",
    "VerifyReport",
    "binding_doc",
    "build_trace",
    "call_record",
    "composition_doc",
    "outcome_doc",
    "sign_trace",
    "signature_problem",
    "trace_key_bytes",
    "verify",
]
