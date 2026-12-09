"""Typed exceptions (DECISIONS "§9.1 typed errors", "§9.1 / §14 error messages are records", "§8.4 a typed error raised
inside a backend"): each keeps the builtin it replaces, prints its message plainly, pickles with its attributes, and
says whether it propagates out of a backend call. Scripted answers drive the branches; nothing here is evidence
about Jev's accuracy."""

from __future__ import annotations

import builtins
import pickle
from collections.abc import Callable
from typing import Any

import pytest

import jevtools as jt
from jevtools import errors
from jevtools.adapters._router import ContextOverrideError
from jevtools.backends.cassette import CassetteMiss
from jevtools.errors import (
    AsyncContextError,
    BallotError,
    CatalogError,
    ConfigError,
    ConstraintError,
    ExecutionInDoubt,
    InvalidCallError,
    InvalidSelectionError,
    JevtoolsError,
    NotExecutableError,
    PendingClaimedError,
    PendingError,
    PendingScopeError,
    PendingSpentError,
    RunAdmissionError,
    RunRecordError,
    RunStoreError,
    ToolChoiceError,
    TraceStoreError,
    UnknownPendingError,
    UnknownToolError,
    UsageError,
)
from jevtools.fallback import FallbackError
from jevtools.feedback import _key_bytes as feedback_key_bytes
from jevtools.loop import MissingExecutor
from jevtools.plan import parse_tool_choice
from jevtools.policy import Outcome
from jevtools.serve.config import ServeConfigError
from jevtools.trace import trace_key_bytes
from tests.scenario import scripts
from tests.scenario.fixtures import scenario_messages, scenario_router
from tests.unit.test_critical_click import READ_AS_OK, card, reading

BUILTIN: dict[type[BaseException], type[BaseException] | None] = {
    ConfigError: ValueError,
    UsageError: ValueError,
    UnknownToolError: KeyError,
    InvalidCallError: ValueError,
    ToolChoiceError: ValueError,
    NotExecutableError: ValueError,
    AsyncContextError: RuntimeError,
    PendingError: None,
    UnknownPendingError: KeyError,
    PendingSpentError: KeyError,
    PendingClaimedError: KeyError,
    InvalidSelectionError: ValueError,
    PendingScopeError: PermissionError,
    ServeConfigError: ValueError,
    ContextOverrideError: ValueError,
    MissingExecutor: LookupError,
    FallbackError: RuntimeError,
    TraceStoreError: RuntimeError,
    RunStoreError: RuntimeError,
    RunRecordError: RuntimeError,
    ExecutionInDoubt: RuntimeError,
    RunAdmissionError: PermissionError,
}
"""Each typed class and the one builtin it keeps (``None``: a new family with none)."""

NEW = ["ConfigError", "UsageError", "UnknownToolError", "InvalidCallError", "ToolChoiceError", "NotExecutableError",
       "AsyncContextError", "PendingError", "UnknownPendingError", "PendingSpentError", "PendingClaimedError",
       "InvalidSelectionError", "TraceStoreError"]  # fmt: skip


def _builtins_of(cls: type[BaseException]) -> set[type[BaseException]]:
    """The most derived builtin exception classes in ``cls``'s MRO (``Exception``/``BaseException`` aside)."""
    found = {c for c in cls.__mro__ if c.__module__ == "builtins" and c not in (Exception, BaseException, object)}
    return {c for c in found if not any(o is not c and issubclass(o, c) for o in found)}


@pytest.mark.parametrize("cls", list(BUILTIN), ids=lambda c: c.__name__)
def test_every_typed_error_keeps_its_builtin_base(cls: type[BaseException]) -> None:
    assert issubclass(cls, JevtoolsError)
    expected = BUILTIN[cls]
    if expected is not None:
        assert issubclass(cls, expected)


@pytest.mark.parametrize("cls", list(BUILTIN), ids=lambda c: c.__name__)
def test_no_typed_error_gains_a_second_builtin(cls: type[BaseException]) -> None:
    expected = BUILTIN[cls]
    assert _builtins_of(cls) == ({expected} if expected is not None else set())
    assert all(getattr(builtins, c.__name__) is c for c in _builtins_of(cls))


def test_typed_errors_are_exported() -> None:
    for name in NEW:
        assert getattr(jt, name) is getattr(errors, name)
        assert name in jt.__all__ and name in errors.__all__
    assert issubclass(jt.PendingScopeError, jt.PendingError)


def test_key_errors_print_their_message_plainly() -> None:
    """A ``KeyError`` prints the repr of its argument (quotes and escapes); the typed ones print the message."""
    for exc in (UnknownToolError("unknown tool (a name of 4 characters)"),
                UnknownPendingError("unknown pending id (a 20-character id)"),
                PendingSpentError("pending 'pnd_1' was answered", pending_id="pnd_1"),
                PendingClaimedError("pending 'pnd_1' is being resumed", pending_id="pnd_1")):  # fmt: skip
        assert str(exc) == exc.args[0]
        with pytest.raises(KeyError):
            raise exc
    assert str(MissingExecutor("send_email")) == "send_email"  # unchanged: LookupError prints its argument


def test_typed_errors_pickle_with_their_attributes() -> None:
    samples: list[BaseException] = [
        UnknownToolError("unknown tool", suggestion="send_email"),
        InvalidCallError("not a call of a known tool", suggestion="get_weather"),
        ToolChoiceError("tool_choice names an unknown tool", suggestion=None),
        NotExecutableError("no call", decision_id="dec_1", outcome="confirm", rule="P9.external.confirm_band"),
        UnknownPendingError("unknown pending id"),
        PendingSpentError("pending 'pnd_1' was answered", pending_id="pnd_1"),
        PendingClaimedError("pending 'pnd_1' is being resumed", pending_id="pnd_1", sibling=True),
        InvalidSelectionError("a selection of 3 characters is not an option", pending_id="pnd_1", options=("ok",)),
        PendingScopeError("pnd_1 was raised under another requester scope", pending_id="pnd_1"),
        ConfigError("a trace key must not be empty"),
        AsyncContextError("inside an event loop"),
        TraceStoreError(
            cause_type="OSError",
            trace_id="tr_0123abcd",
            decision_id="dec_0123abcd",
            outcome="execute",
            rule="P9.read.execute",
        ),  # fmt: skip
        RunStoreError("run pnd_1 does not round-trip: observation step 3 content"),
        RunRecordError("run:abc:pnd_1: mac", row_key="run:abc:pnd_1", check="mac"),
        ExecutionInDoubt("the key idem_1 is running elsewhere, or may have run"),
        RunAdmissionError("pnd_1 was paused under another policy", pending_id="pnd_1"),
    ]
    for exc in samples:
        back = pickle.loads(pickle.dumps(exc))
        assert type(back) is type(exc) and str(back) == str(exc) and vars(back) == vars(exc), type(exc)


def test_unknown_names_are_given_by_length_and_a_catalog_suggestion() -> None:
    message, suggestion = errors.unknown_name("unknown tool", "send_emial", ["send_email", "get_weather"])
    assert message == "unknown tool (a name of 10 characters); did you mean 'send_email'?"
    assert suggestion == "send_email"
    message, suggestion = errors.unknown_name("unknown tool", "sk-live-SECRET", ["send_email"])
    assert "sk-live" not in message and suggestion is None
    assert errors.unknown_name("unknown tool", 5, ["x"]) == ("unknown tool (a int value)", None)
    long = errors.unknown_name("unknown tool", "send_email" * 50, ["send_email"])
    assert long == ("unknown tool (a name of 500 characters)", None)


# --------------------------------------------------------------------------------------------------------------------
# Every changed raise site, and whether its class propagates from a backend
# --------------------------------------------------------------------------------------------------------------------


def _r1_router() -> Any:
    return scenario_router(scripts.R1)[0]


def _r3_card() -> tuple[Any, Any]:
    router, _, d = card(reading(READ_AS_OK))
    return router, d


def _spent() -> None:
    router, d = _r3_card()
    back = router.resume(d.pending_id, reply="sure, go ahead")
    assert back.rule == "P9.critical.click_required"
    router.resume(d.pending, selection="ok")


def _claimed(sibling: bool) -> Callable[[], None]:
    def run() -> None:
        router, d = _r3_card()
        if sibling:
            router._call_of["pnd_other"] = router._call_of[d.pending_id]
            router._resuming.add("pnd_other")
        else:
            router._resuming.add(d.pending_id)
        router.resume(d.pending_id, selection="ok")

    return run


def _scope() -> None:
    router = scenario_router(scripts.R2)[0]
    d = router.decide(scenario_messages(scripts.R2_REQUEST, history=True), scope="alice")
    router.resume(d.pending_id, selection="ok", scope="mallory")


def _shared_spent() -> None:
    from jevtools.adapters.pending import InMemoryPendingStore
    from tests.adapters.test_pending_shared import REQUEST, worker

    store = InMemoryPendingStore()
    a, b = worker(store), worker(store)
    d = a.decide(REQUEST)
    a.resume(d.pending_id, reply="sure, go ahead")
    b.resume(d.pending, selection="ok")


def _feedback_label() -> None:
    from jevtools.feedback import FeedbackRecord

    router, d = _r3_card()
    FeedbackRecord.of(d, "bogus")  # type: ignore[arg-type]


def _mcp() -> None:
    from jevtools.adapters.mcp import _call

    router, d = _r3_card()
    _call(d, 0)


def _client_kwargs() -> None:
    from jevtools.serve.config import EndpointConfig

    EndpointConfig(base_url="http://localhost:1/v1").client_kwargs()


def _bearer() -> None:
    from jevtools.serve.app import BearerAuth

    BearerAuth(())


def _guard(**kw: Any) -> Callable[[], None]:
    def run() -> None:
        from jevtools.guard import Guard
        from tests.adapters.support import WEATHER_TOOL

        Guard([WEATHER_TOOL], **kw)

    return run


def _langchain_tool_choice() -> None:
    pytest.importorskip("langchain_core")
    from jevtools.adapters.langchain import tool_choice_to_openai

    tool_choice_to_openai("get_wether", [{"type": "function", "function": {"name": "get_weather"}}])


def _langchain_node() -> None:
    pytest.importorskip("langchain_core")
    from jevtools.adapters.langchain import GuardedToolNode

    GuardedToolNode([], guard=object(), trusted_tools=["x"])


def _anthropic_tool_choice() -> None:
    from jevtools.adapters.anthropic import tool_choice_to_openai

    tool_choice_to_openai({"type": "sk-live-SECRET"})


def _provider() -> None:
    import asyncio

    from jevtools.sources.base import SourceQuery
    from jevtools.sources.provider import Provider

    async def fetch(q: Any) -> list[Any]:
        return []

    async def inside() -> None:
        Provider(fetch, name="async_users").candidates(SourceQuery())

    asyncio.run(inside())


SITES: list[tuple[str, type[BaseException], Callable[[], Any] | None]] = [
    ("router.check: not a tool call", InvalidCallError, lambda: _r1_router().check("hi", 5)),
    (
        "router.check: unknown tool",
        InvalidCallError,
        lambda: _r1_router().check("hi", {"name": "get_wether", "arguments": {}}),
    ),
    ("router._refuse_scope", PendingScopeError, _scope),
    ("router._claimed: being resumed", PendingClaimedError, _claimed(sibling=False)),
    ("router._claimed: another card of the call", PendingClaimedError, _claimed(sibling=True)),
    ("router._pending: unknown id", UnknownPendingError, lambda: _r1_router().resume("pnd_nope", selection="ok")),
    ("router._resume_flow: spent", PendingSpentError, _spent),
    (
        "router._resume_flow: no selection or reply",
        UsageError,
        lambda: (lambda r, d: r.resume(d.pending_id))(*_r3_card()),
    ),
    (
        "router._click: no option",
        InvalidSelectionError,
        lambda: (lambda r, d: r.resume(d.pending_id, selection="nope"))(*_r3_card()),
    ),
    ("marks.claim: spent", PendingSpentError, _shared_spent),
    ("marks.claim: being resumed", PendingClaimedError, None),  # tests/adapters/test_pending_shared.py
    ("marks.claim: another card of the call", PendingClaimedError, None),  # the shared store's sibling claim
    ("Catalog.get", UnknownToolError, lambda: _r1_router().catalog.get("get_wether")),
    (
        "plan.parse_tool_choice: unknown tool",
        ToolChoiceError,
        lambda: parse_tool_choice({"type": "function", "function": {"name": "nope"}}, _r1_router().catalog),
    ),
    ("plan.parse_tool_choice: unsupported", ToolChoiceError, lambda: parse_tool_choice(5, _r1_router().catalog)),
    ("langchain.tool_choice_to_openai", ToolChoiceError, _langchain_tool_choice),
    ("anthropic.tool_choice_to_openai", ToolChoiceError, _anthropic_tool_choice),
    ("mcp._call", NotExecutableError, _mcp),
    ("langchain.GuardedToolNode", ConfigError, _langchain_node),
    ("Guard(verify=True) without a backend", ConfigError, _guard(verify=True)),
    ("Guard(confirm=...)", ConfigError, _guard(confirm="maybe")),
    ("Guard(trusted_tools=...)", ConfigError, _guard(trusted_tools=["nope"])),
    ("trace.trace_key_bytes", ConfigError, lambda: trace_key_bytes("")),
    ("feedback._key_bytes", ConfigError, lambda: feedback_key_bytes(b"")),
    ("feedback.FeedbackRecord.of", UsageError, _feedback_label),
    ("serve.config.EndpointConfig.client_kwargs", ConfigError, _client_kwargs),
    ("serve.app.BearerAuth", ConfigError, _bearer),
    ("loop.Agent._perform", AsyncContextError, None),  # needs a claim held by a coroutine of the running loop
    ("sources.provider.Provider.candidates", AsyncContextError, _provider),
]
"""Every raise site the typed errors changed (site, class, a call that reaches it; ``None``: reached elsewhere)."""


@pytest.mark.parametrize(("site", "cls", "run"), SITES, ids=[s[0] for s in SITES])
def test_propagation_flags_keep_the_old_backend_behaviour(site: str, cls: type[BaseException],
                                                          run: Callable[[], Any] | None) -> None:  # fmt: skip
    """Every changed site raised a builtin, which a backend that hit it turned into a fault (P0): its typed class
    must not propagate from a backend either. The site still raises that class (and so the builtin it replaced)."""
    assert issubclass(cls, JevtoolsError) and cls.propagates_from_backend is False  # type: ignore[attr-defined]
    if run is not None:
        with pytest.raises(cls):
            run()


@pytest.mark.parametrize("cls", [CatalogError, ConstraintError, BallotError, CassetteMiss, ServeConfigError],
                         ids=lambda c: c.__name__)  # fmt: skip
def test_jevtools_errors_that_propagated_still_do(cls: type[JevtoolsError]) -> None:
    assert cls.propagates_from_backend is True


@pytest.mark.parametrize("cls", [ContextOverrideError, MissingExecutor, FallbackError], ids=lambda c: c.__name__)
def test_rebased_builtins_do_not_propagate(cls: type[JevtoolsError]) -> None:
    assert cls.propagates_from_backend is False


# --------------------------------------------------------------------------------------------------------------------
# Messages are records: no caller text in them
# --------------------------------------------------------------------------------------------------------------------


def test_resume_of_an_unknown_id_raises_unknown_pending_error() -> None:
    with pytest.raises(UnknownPendingError) as raised:
        _r1_router().resume("pnd_sk-live-SECRET-1", selection="ok")
    assert str(raised.value) == "unknown pending id (a 20-character id)" and raised.value.pending_id is None
    assert "SECRET" not in repr(raised.value) and isinstance(raised.value, KeyError)


def test_resume_of_a_spent_card_names_its_replacement() -> None:
    """A handle this router holds, whose scope it checked: the message names the live card (as before)."""
    router, d = _r3_card()
    back = router.resume(d.pending_id, reply="sure, go ahead")
    with pytest.raises(PendingSpentError) as raised:
        router.resume(d.pending, selection="ok")
    assert raised.value.pending_id == d.pending_id and str(back.pending_id) in str(raised.value)
    assert str(raised.value).startswith(f"pending {d.pending_id!r} was answered")


def test_a_concurrent_resume_raises_pending_claimed_error() -> None:
    router, d = _r3_card()
    router._resuming.add(d.pending_id)
    with pytest.raises(PendingClaimedError, match="being resumed") as raised:
        router.resume(d.pending_id, selection="ok")
    assert raised.value.pending_id == d.pending_id and raised.value.sibling is False


def test_a_click_on_no_option_raises_invalid_selection_error() -> None:
    router, d = _r3_card()
    with pytest.raises(InvalidSelectionError, match="is not an option") as raised:
        router.resume(d.pending_id, selection="send it to acc_9999 please")
    assert "acc_9999" not in str(raised.value) and "acc_9999" not in repr(vars(raised.value))
    assert raised.value.options == tuple(d.pending.options) and raised.value.pending_id == d.pending_id
    assert isinstance(raised.value, ValueError)
    assert router.resume(d.pending_id, selection="ok").outcome is Outcome.EXECUTE  # the card is still live


def test_resume_without_selection_or_reply_raises_usage_error() -> None:
    router, d = _r3_card()
    with pytest.raises(UsageError, match="needs a selection or a reply"):
        router.resume(d.pending_id)


def test_run_store_errors_stay_in_the_module_only() -> None:
    """DECISIONS "§6.5 paused runs across processes": the run store's errors are ``jevtools.errors`` names, not
    top-level ones, and none propagates out of a backend call."""
    for cls in (RunStoreError, RunRecordError, ExecutionInDoubt, RunAdmissionError):
        assert cls.__name__ in errors.__all__ and not hasattr(jt, cls.__name__)
        assert not cls.propagates_from_backend
    assert issubclass(RunRecordError, RunStoreError) and issubclass(ExecutionInDoubt, RunStoreError)
    assert issubclass(RunAdmissionError, PendingScopeError) and not issubclass(RunAdmissionError, RunStoreError)
