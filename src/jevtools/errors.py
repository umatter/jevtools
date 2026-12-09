"""Exception types shared across jevtools (backend errors live in ``jevtools.backends``).

Every class here is a :class:`JevtoolsError`. A class that replaces a builtin raise keeps exactly that builtin as its
other base (``UnknownPendingError`` is a ``KeyError``, ``InvalidSelectionError`` a ``ValueError``,
``PendingScopeError`` a ``PermissionError``), so an ``except`` clause written for the builtin still catches it.

Exception messages are records (logs, error trackers keep them), so no message and no attribute repeats text a caller
or a proposer wrote that is not a known id: a tool name not in the catalog, a selection, an argument key or value. A
name not in the catalog is given by its length and a suggestion from the catalog's own names (:func:`unknown_name`).

Backend errors are not ``JevtoolsError`` subclasses: a missing Jev API key raises
:class:`~jevtools.backends.errors.BackendConfigError`, which ``except ConfigError`` does not catch.
"""

from __future__ import annotations

import difflib
from collections.abc import Iterable
from typing import Any, ClassVar


class JevtoolsError(Exception):
    """Base class for jevtools errors that are not backend failures."""

    propagates_from_backend: ClassVar[bool] = True
    """Whether :meth:`Router._failed <jevtools.router.Router._failed>` lets this error propagate when a backend raises
    it (a replay cassette's miss, a golden mismatch: jevtools' own loud signals). False on the classes that replace a
    builtin raise and on every :class:`PendingError`: raised inside a backend they become a ``BackendFault`` and the
    round fails closed (P0) (DECISIONS "§8.4 a typed error raised inside a backend"). Backend configuration errors
    (``BackendConfigError``) stay in the ``BackendError`` family and are not :class:`ConfigError`."""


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


class ConfigError(JevtoolsError, ValueError):
    """Host configuration the library refuses (an empty signing key, a guard's unknown option, a bearer list without
    a token). Not raised for a missing Jev API key (``BackendConfigError``)."""

    propagates_from_backend = False


class UsageError(JevtoolsError, ValueError):
    """An argument a caller passed is not acceptable (a resume with neither a selection nor a reply, an unknown
    feedback label)."""

    propagates_from_backend = False


class _KeyMessage(KeyError):
    """A ``KeyError`` whose ``str()`` is its message, not the message's ``repr``."""

    def __str__(self) -> str:
        return str(self.args[0]) if len(self.args) == 1 else super().__str__()


class UnknownToolError(JevtoolsError, _KeyMessage):
    """A tool lookup (``Catalog.get``) names no tool of the catalog. ``suggestion``: the closest catalog tool name,
    or ``None``; the name looked up is not kept."""

    propagates_from_backend = False

    def __init__(self, message: str, *, suggestion: str | None = None) -> None:
        super().__init__(message)
        self.suggestion = suggestion


class InvalidCallError(UsageError):
    """``Router.check`` was handed something that is no call of a catalog tool. ``suggestion``: the closest catalog
    tool name, or ``None``; neither the proposed name nor its arguments are kept."""

    def __init__(self, message: str, *, suggestion: str | None = None) -> None:
        super().__init__(message)
        self.suggestion = suggestion


class ToolChoiceError(UsageError):
    """A ``tool_choice`` names no bound tool or is malformed. ``suggestion``: the closest bound tool name, or
    ``None``; the name given is not kept."""

    def __init__(self, message: str, *, suggestion: str | None = None) -> None:
        super().__init__(message)
        self.suggestion = suggestion


class NotExecutableError(UsageError):
    """An executor adapter was handed a decision that is not ``execute`` (no tool call to run)."""

    def __init__(self, message: str, *, decision_id: str | None = None, outcome: str | None = None,
                 rule: str | None = None) -> None:  # fmt: skip
        super().__init__(message)
        self.decision_id = decision_id
        self.outcome = outcome
        self.rule = rule


class AsyncContextError(JevtoolsError, RuntimeError):
    """A synchronous API was called where it cannot run: inside a running event loop, or on an async provider."""

    propagates_from_backend = False


class PendingError(JevtoolsError):
    """Base of every refusal to resume a pending prompt. ``pending_id``: the card's id when it is a known handle's
    (``None`` for an id the router does not know)."""

    propagates_from_backend = False

    def __init__(self, message: str, *, pending_id: str | None = None) -> None:
        super().__init__(message)
        self.pending_id = pending_id


class UnknownPendingError(PendingError, _KeyMessage):
    """The pending id names no card this router holds (expired and forgotten, never raised, or answered)."""

    @classmethod
    def for_id(cls, pending: object) -> UnknownPendingError:
        """The refusal of an id never issued, the same for every id of one length: the id is the caller's text, so
        the message gives its length only (exception messages are records) and ``pending_id`` is ``None``."""
        size = f"a {len(pending)}-character id" if isinstance(pending, str) else f"a {type(pending).__name__}"
        return cls(f"unknown pending id ({size})")


class PendingSpentError(PendingError, _KeyMessage):
    """The card was answered, or another card of its call was: one call keeps one live card. The message names the
    live card only when the resuming router verified the scope of the spent card's handle."""


class PendingClaimedError(PendingError, _KeyMessage):
    """Another resume holds the card (or, with ``sibling``, another card of the same call) right now; resume the
    decision that resume returns."""

    def __init__(self, message: str, *, pending_id: str | None = None, sibling: bool = False) -> None:
        super().__init__(message, pending_id=pending_id)
        self.sibling = sibling


class InvalidSelectionError(PendingError, UsageError):
    """A click names no option of the card. ``options``: the card's own option ids (router-made); the selection
    given is not kept."""

    def __init__(self, message: str, *, pending_id: str | None = None, options: tuple[str, ...] = ()) -> None:
        super().__init__(message, pending_id=pending_id)
        self.options = tuple(options)


class PendingScopeError(PendingError, PermissionError):
    """A pending prompt was resumed with the context of a different requester (another user profile or source set
    than the decision that raised it). The handle stays pending for its own requester."""


class TraceStoreError(JevtoolsError, RuntimeError):
    """The trace store (``Router(trace_store=...)``) failed to record a decision: the router returns no decision and
    commits nothing (no card remembered, none spent, no feedback card kept). Raised ``from None``: the store's own
    exception is not chained, since its message may quote the record (conversation text); ``cause_type`` names its
    class. ``outcome`` and ``rule`` are what the router reached, never served (DECISIONS "§3.9 / §9.1 the trace store
    is stored inside the flow, before the card").

    A ``RuntimeError`` (a store's own failure surfaced as whatever it raised, usually an ``OSError``): not a
    ``ValueError``, ``KeyError`` or ``PermissionError``, so no handler written for a usage or resume refusal
    (``decide_turn``'s ``PendingScopeError`` fallback, a 400 mapping of ``ValueError``) reads a lost decision as the
    caller's mistake. ``propagates_from_backend`` is False: only the router's own store raises it truthfully; a backend
    that raises one is a fault and the round fails closed (P0), and that round's trace is still stored."""

    propagates_from_backend = False

    def __init__(self, *, cause_type: str, trace_id: str, decision_id: str, outcome: str, rule: str) -> None:
        self.cause_type = cause_type
        self.trace_id = trace_id
        self.decision_id = decision_id
        self.outcome = outcome
        self.rule = rule
        super().__init__(f"the trace store failed ({cause_type}); the decision {decision_id} was not returned")

    def __reduce__(self) -> tuple[Any, ...]:
        return (_trace_store_error, (self.cause_type, self.trace_id, self.decision_id, self.outcome, self.rule))


class RunStoreError(JevtoolsError, RuntimeError):
    """An agent run store (``Agent(runs=...)``, :mod:`jevtools.runs`) failed, or cannot keep a run (it does not
    round-trip, a tombstone holds its key). Never leads to an execution: the loop escalates ``loop.store_error`` and
    :meth:`Agent.execute <jevtools.loop.Agent.execute>` raises it (DECISIONS "§6.5 paused runs across processes").

    A ``RuntimeError``, as :class:`TraceStoreError` is: a store's own failure, not the caller's mistake, so no handler
    written for a usage or resume refusal reads it as one. The message names a row key, a check or a part of a run,
    never a value the run holds (user text, tool output). ``propagates_from_backend`` is False: raised inside a
    backend it is a fault and the round fails closed (P0)."""

    propagates_from_backend = False


class RunRecordError(RunStoreError):
    """A run store row does not verify (another key, changed or moved bytes, another format, a decode invariant), or
    a handle given to resume differs from the one sealed with the run. ``row_key`` and ``check`` name the row and the
    failed check; the message repeats them and nothing of the row's content. A resume refuses such a row and claims
    nothing; an execution row that does not verify is in doubt, never absent."""

    def __init__(self, message: str, *, row_key: str | None = None, check: str | None = None) -> None:
        super().__init__(message)
        self.row_key = row_key
        self.check = check

    def __reduce__(self) -> tuple[Any, ...]:
        return (_run_record_error, (str(self.args[0]) if self.args else "", self.row_key, self.check))


class ExecutionInDoubt(RunStoreError):
    """:meth:`Agent.execute <jevtools.loop.Agent.execute>`: the idempotency key is running elsewhere, was interrupted
    while its executor ran, or its ledger row does not verify, so it may have run. It is never executed again
    automatically; the host resolves it (DECISIONS "§6.5 idempotency across processes")."""


class RunAdmissionError(PendingScopeError):
    """A run another Agent paused was refused for another policy or catalog, or for host settings wider than the
    pausing Agent's (a ``trusted_tools`` entry it lacked, a ``secret_fields`` entry it had and the resumer lacks).
    Another scope or requester stays a plain :class:`PendingScopeError`. Nothing is claimed: the run stays paused for
    its own requester."""


def _run_record_error(message: str, row_key: str | None, check: str | None) -> RunRecordError:
    return RunRecordError(message, row_key=row_key, check=check)


def _trace_store_error(cause_type: str, trace_id: str, decision_id: str, outcome: str, rule: str) -> TraceStoreError:
    return TraceStoreError(cause_type=cause_type, trace_id=trace_id, decision_id=decision_id, outcome=outcome,
                           rule=rule)  # fmt: skip


def unknown_name(what: str, name: object, known: Iterable[str]) -> tuple[str, str | None]:
    """``(message, suggestion)`` for a name that is not among ``known``: ``"{what} (a name of 12 characters); did you
    mean 'send_email'?"``. The name itself is never repeated (it may be a secret an injected proposer wrote); the
    suggestion is one of ``known``."""
    text = name if isinstance(name, str) else None
    size = f"a name of {len(text)} characters" if text is not None else f"a {type(name).__name__} value"
    # a long text names no tool anyway, and difflib is quadratic in it
    matches = difflib.get_close_matches(text, sorted(set(known)), n=1) if text and len(text) <= 128 else []
    suggestion = matches[0] if matches else None
    return f"{what} ({size})" + (f"; did you mean {suggestion!r}?" if suggestion else ""), suggestion


__all__ = [
    "AsyncContextError",
    "BallotError",
    "CatalogError",
    "ConfigError",
    "ConstraintError",
    "ExecutionInDoubt",
    "InvalidCallError",
    "InvalidSelectionError",
    "JevtoolsError",
    "NotExecutableError",
    "PendingClaimedError",
    "PendingError",
    "PendingScopeError",
    "PendingSpentError",
    "RunAdmissionError",
    "RunRecordError",
    "RunStoreError",
    "ToolChoiceError",
    "TraceStoreError",
    "UnknownPendingError",
    "UnknownToolError",
    "UsageError",
]
