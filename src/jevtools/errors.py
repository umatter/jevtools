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
from typing import ClassVar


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
    "InvalidCallError",
    "InvalidSelectionError",
    "JevtoolsError",
    "NotExecutableError",
    "PendingClaimedError",
    "PendingError",
    "PendingScopeError",
    "PendingSpentError",
    "ToolChoiceError",
    "UnknownPendingError",
    "UnknownToolError",
    "UsageError",
]
