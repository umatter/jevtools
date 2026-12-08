"""Exception types shared across jevtools (backend errors live in ``jevtools.backends``)."""

from __future__ import annotations

from typing import Any


class JevtoolsError(Exception):
    """Base class for jevtools errors that are not backend failures."""


class CatalogError(JevtoolsError, ValueError):
    """A tool definition cannot be compiled: bad schema, unknown ``x-jev`` key, name clash (spec §3.2)."""


class ConstraintError(JevtoolsError, ValueError):
    """A cross-slot constraint expression cannot be parsed (spec §3.2 ``constraints``)."""


class BallotError(JevtoolsError):
    """A Ballot violates a pre-send rule (spec §3.5.6). Always a code bug, never a model issue.

    ``qid`` names the offending question (``None`` for ballot-level rules) and ``rule`` is the
    rule id, e.g. ``"choice.options"`` or ``"call.tokens"`` (see :mod:`jevtools.validate`).
    """

    def __init__(self, qid: str | None, rule: str, message: str = "") -> None:
        self.qid = qid
        self.rule = rule
        self.message = message
        where = qid if qid is not None else "<ballot>"
        super().__init__(f"{where}: {rule}" + (f": {message}" if message else ""))


class PendingScopeError(JevtoolsError, PermissionError):
    """A pending prompt was resumed with the context of a different requester (another user profile or source set
    than the decision that raised it). The handle stays pending for its own requester."""


class TraceStoreError(JevtoolsError):
    """The trace store (``Router(trace_store=...)``) failed to record a decision: the router returns no decision and
    commits nothing (no card remembered, none spent, no feedback card kept). Raised ``from None``: the store's own
    exception is not chained, since its message may quote the record (conversation text); ``cause_type`` names its
    class. ``outcome`` and ``rule`` are what the router reached, never served (DECISIONS "§3.9 / §9.1 the trace store
    is stored inside the flow, before the card")."""

    def __init__(self, *, cause_type: str, trace_id: str, decision_id: str, outcome: str, rule: str) -> None:
        self.cause_type = cause_type
        self.trace_id = trace_id
        self.decision_id = decision_id
        self.outcome = outcome
        self.rule = rule
        super().__init__(f"the trace store failed ({cause_type}); the decision {decision_id} was not returned")

    def __reduce__(self) -> tuple[Any, ...]:
        return (_trace_store_error, (self.cause_type, self.trace_id, self.decision_id, self.outcome, self.rule))


def _trace_store_error(cause_type: str, trace_id: str, decision_id: str, outcome: str, rule: str) -> TraceStoreError:
    return TraceStoreError(cause_type=cause_type, trace_id=trace_id, decision_id=decision_id, outcome=outcome,
                           rule=rule)  # fmt: skip


__all__ = ["BallotError", "CatalogError", "ConstraintError", "JevtoolsError", "PendingScopeError", "TraceStoreError"]
