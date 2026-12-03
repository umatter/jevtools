"""The backend interface: anything that answers a Jev ``DecisionRequest`` (spec §8.1)."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from jevtools.backends.errors import BackendError
from jevtools.wire import DecisionRequest, DecisionResponse


@runtime_checkable
class Backend(Protocol):
    """Answers typed questions about a state. Implemented by HTTP and offline backends.

    ``model`` is the model id the backend sends (``Ballot.to_requests(model=backend.model)``); ``name`` identifies
    the backend in traces and keys the token-estimate correction (``typesafe``, ``openrouter_decisions``…).
    """

    model: str
    name: str

    def decide(self, request: DecisionRequest) -> DecisionResponse: ...

    async def adecide(self, request: DecisionRequest) -> DecisionResponse: ...


TEST_DOUBLE_NAMES = frozenset({"simulator", "scripted", "oracle"})
"""``name`` of the offline test doubles; a replay-only :class:`~jevtools.backends.cassette.Cassette` whose records
came from one of them is a test double too."""


def is_test_double(backend: object) -> bool:
    """Whether ``backend`` declares itself an offline test double (``test_double = True``: ``LexicalSimulator``,
    ``ScriptedBackend``, the bench ``OracleBackend``; wrappers ask what they wrap). Its answers are never Jev's, so
    ``jevtools serve`` does not let it execute a non-read call without ``dev`` (``Router(test_double_cap=True)``).
    A backend that declares nothing is taken as real: the attribute is optional and not part of :class:`Backend`."""
    return getattr(backend, "test_double", False) is True


__all__ = ["TEST_DOUBLE_NAMES", "Backend", "BackendError", "is_test_double"]
