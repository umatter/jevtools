"""Fail-closed edges of the ask stage (spec §5.6, §8.4; DECISIONS "§8.4 a backend that raises or returns garbage"):
an exception the backend object raises, a response that bypasses the wire models' validation (a NaN probability) and
a return value that is no ``DecisionResponse`` all end in rule P0, recorded in the trace, never an execute."""

from __future__ import annotations

import asyncio
import math
from pathlib import Path
from typing import Any

import pytest

from jevtools.adapters._router import ContextOverrideError
from jevtools.backends.cassette import CassetteMiss
from jevtools.backends.errors import BackendError, BackendFault
from jevtools.backends.scripted import ScriptedBackend
from jevtools.errors import (
    AsyncContextError,
    ConfigError,
    InvalidCallError,
    InvalidSelectionError,
    JevtoolsError,
    NotExecutableError,
    PendingClaimedError,
    PendingScopeError,
    PendingSpentError,
    RunRecordError,
    RunStoreError,
    ToolChoiceError,
    UnknownPendingError,
    UnknownToolError,
    UsageError,
)
from jevtools.fallback import FallbackError
from jevtools.loop import MissingExecutor
from jevtools.policy import RULE_FAIL_CLOSED, Outcome
from jevtools.validate import Limits
from jevtools.wire import ChoiceAnswer, DecisionRequest, DecisionResponse, NoulAnswer, Usage
from tests.scenario import scripts
from tests.scenario.fixtures import SCENARIO_MODEL, demo_router, scenario_context, scenario_messages


class Raising(ScriptedBackend):
    """The R1 script, raising ``exc`` on the requests ``hit`` selects (every request by default)."""

    def __init__(self, exc: BaseException, hit: Any = None) -> None:
        super().__init__(scripts.R1, model=SCENARIO_MODEL)
        self.exc = exc
        self.hit = hit or (lambda request: True)
        self.raised = 0

    def decide(self, request: DecisionRequest) -> DecisionResponse:
        if self.hit(request):
            self.raised += 1
            raise self.exc
        return super().decide(request)

    async def adecide(self, request: DecisionRequest) -> DecisionResponse:
        await asyncio.sleep(0)
        return self.decide(request)


class Returning(ScriptedBackend):
    """The R1 script, its responses replaced by ``make(response)``."""

    def __init__(self, make: Any) -> None:
        super().__init__(scripts.R1, model=SCENARIO_MODEL)
        self.make = make

    def decide(self, request: DecisionRequest) -> Any:
        return self.make(super().decide(request))


def _errors(decision: Any) -> list[str]:
    return [c.error for r in decision.trace.rounds for c in r.calls if c.error]


def test_the_r1_script_executes_without_a_fault() -> None:
    d = demo_router(ScriptedBackend(scripts.R1, model=SCENARIO_MODEL)).decide(scripts.R1_REQUEST)
    assert d.outcome is Outcome.EXECUTE and d.tool_calls


@pytest.mark.parametrize("exc", [RuntimeError("boom"), ValueError("bad json"), KeyError("answers"),
                                 TypeError("NoneType"), ConnectionError("reset"), ZeroDivisionError()])  # fmt: skip
@pytest.mark.parametrize("use_async", [False, True])
def test_an_exception_the_backend_raises_fails_closed_and_is_recorded(exc: Exception, use_async: bool) -> None:
    backend = Raising(exc)
    router = demo_router(backend)
    d = asyncio.run(router.adecide(scripts.R1_REQUEST)) if use_async else router.decide(scripts.R1_REQUEST)
    assert backend.raised >= 1
    assert (d.outcome, d.rule, d.tool_calls) == (Outcome.ABSTAIN, RULE_FAIL_CLOSED, [])
    (error,) = _errors(d)
    assert type(exc).__name__ in error and "backend raised" in error


TYPED_REPLACEMENTS = [
    ConfigError("a trace key must not be empty"),
    UsageError("resume() needs a selection or a reply"),
    UnknownToolError("unknown tool (a name of 4 characters)"),
    InvalidCallError("not a tool call"),
    ToolChoiceError("tool_choice names an unknown tool (a name of 4 characters)"),
    NotExecutableError("decision dec_1 has no tool call to execute"),
    AsyncContextError("provider 'p' is async"),
    UnknownPendingError("unknown pending id (a 8-character id)"),
    PendingSpentError("pending 'pnd_1' was answered", pending_id="pnd_1"),
    PendingClaimedError("pending 'pnd_1' is being resumed", pending_id="pnd_1"),
    InvalidSelectionError("a selection of 4 characters is not an option of pnd_1", pending_id="pnd_1"),
    PendingScopeError("pnd_1 was raised under another requester scope", pending_id="pnd_1"),
    MissingExecutor("send_email"),
    FallbackError("no API key: set OPENAI_API_KEY"),
    ContextOverrideError(["user"], []),
    RunStoreError("run pnd_1 does not round-trip: observation step 3 content"),
    RunRecordError("run:abc:pnd_1: mac", row_key="run:abc:pnd_1", check="mac"),
]
"""The typed errors that replaced a builtin raise (and every ``PendingError``): ``propagates_from_backend`` is off."""


@pytest.mark.parametrize("exc", TYPED_REPLACEMENTS, ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("use_async", [False, True])
def test_a_backend_raising_a_typed_error_that_replaced_a_builtin_still_fails_closed(
    exc: Exception, use_async: bool
) -> None:
    """DECISIONS "§8.4 a typed error raised inside a backend": the builtins these classes replaced became a fault and
    failed the round closed; the typed classes are ``JevtoolsError`` subclasses, which propagate only when their class
    says so, and these do not: P0, recorded, no tool call."""
    assert isinstance(exc, JevtoolsError) and not type(exc).propagates_from_backend
    backend = Raising(exc)
    router = demo_router(backend)
    d = asyncio.run(router.adecide(scripts.R1_REQUEST)) if use_async else router.decide(scripts.R1_REQUEST)
    assert backend.raised >= 1
    assert (d.outcome, d.rule, d.tool_calls) == (Outcome.ABSTAIN, RULE_FAIL_CLOSED, [])
    (error,) = _errors(d)
    assert type(exc).__name__ in error and "backend raised" in error


@pytest.mark.parametrize("use_async", [False, True])
def test_one_raising_call_of_a_split_round_fails_the_round(use_async: bool) -> None:
    """A split round runs its calls in a thread pool (sync) or gathered (async): one call that raises fails it."""
    backend = Raising(RuntimeError("boom"), hit=lambda request: "tool" not in request.questions)
    router = demo_router(backend, limits=Limits(max_questions=2))
    d = asyncio.run(router.adecide(scripts.R1_REQUEST)) if use_async else router.decide(scripts.R1_REQUEST)
    assert backend.raised >= 1 and len(d.trace.rounds[0].calls) > 1
    assert (d.outcome, d.rule, d.tool_calls) == (Outcome.ABSTAIN, RULE_FAIL_CLOSED, [])


def test_a_raise_while_resuming_fails_closed() -> None:
    script = ScriptedBackend(scripts.R2, model=SCENARIO_MODEL)
    router = demo_router(script, context=scenario_context(history=True))
    card = router.decide(scenario_messages(scripts.R2_REQUEST, history=True))
    assert card.outcome is Outcome.CONFIRM and card.pending is not None

    def explode(request: DecisionRequest) -> DecisionResponse:
        raise OSError("socket closed")

    script.decide = explode  # type: ignore[method-assign]
    d = router.resume(card.pending, reply="hmm, go on then I guess")
    assert d.rule == RULE_FAIL_CLOSED and d.tool_calls == []


def test_base_exceptions_and_jevtools_own_errors_still_propagate() -> None:
    """Only ``Exception``s become P0: a ``KeyboardInterrupt`` or ``SystemExit`` is never swallowed, and a jevtools
    error the backend raises on purpose (a replay cassette's miss, which fails CI loudly) propagates as before."""
    with pytest.raises(KeyboardInterrupt):
        demo_router(Raising(KeyboardInterrupt())).decide(scripts.R1_REQUEST)
    with pytest.raises(CassetteMiss):
        demo_router(Raising(CassetteMiss("sha256:0", Path("x.jsonl")))).decide(scripts.R1_REQUEST)


def test_the_golden_replay_mismatch_propagates() -> None:
    """The conformance harness's own loud signal (a replayed request that differs from the stored bytes) is a jevtools
    error, so it fails the golden test instead of becoming a P0 decision that would pass it."""
    from tests.golden.cases import GoldenMismatch

    assert issubclass(GoldenMismatch, JevtoolsError) and issubclass(GoldenMismatch, AssertionError)
    for use_async in (False, True):
        router = demo_router(Raising(GoldenMismatch("request 1 differs from the stored request")))
        with pytest.raises(GoldenMismatch):
            asyncio.run(router.adecide(scripts.R1_REQUEST)) if use_async else router.decide(scripts.R1_REQUEST)


def test_backend_fault_is_a_backend_error_holding_its_cause() -> None:
    cause = RuntimeError("boom")
    fault = BackendFault.of(cause)
    assert isinstance(fault, BackendError) and fault.__cause__ is cause and fault.status is None
    assert str(fault) == "backend raised RuntimeError: boom"


def _nan_choice(response: DecisionResponse) -> DecisionResponse:
    answers = dict(response.answers)
    qid, answer = next((q, a) for q, a in answers.items() if isinstance(a, ChoiceAnswer))
    probs = {**answer.probabilities, next(iter(answer.probabilities)): math.nan}
    answers[qid] = ChoiceAnswer.model_construct(type="choice", choice=answer.choice, confidence=0.5,
                                                probabilities=probs)  # fmt: skip
    return response.model_copy(update={"answers": answers})


def _nan_noul(response: DecisionResponse) -> DecisionResponse:
    answers = {q: NoulAnswer.model_construct(type="noul", noul=math.nan) if isinstance(a, NoulAnswer) else a
               for q, a in response.answers.items()}  # fmt: skip
    return response.model_copy(update={"answers": answers})


def _nan_cost(response: DecisionResponse) -> DecisionResponse:
    return response.model_copy(update={"usage": Usage.model_construct(input_tokens=1, output_tokens=1, cost=math.inf)})


@pytest.mark.parametrize(
    "make",
    [_nan_choice, _nan_noul, _nan_cost, lambda r: r.model_dump(), lambda r: None, lambda r: "{}"],
    ids=["nan-choice", "nan-noul", "inf-cost", "dict", "none", "str"],
)
def test_a_response_the_wire_models_did_not_validate_fails_closed(make: Any) -> None:
    """A custom backend that builds answers with ``model_construct`` (a NaN probability, Noul or cost) or returns
    something that is no ``DecisionResponse`` makes a protocol error of its call: P0, recorded, not raised."""
    d = demo_router(Returning(make)).decide(scripts.R1_REQUEST)
    assert (d.outcome, d.rule, d.tool_calls) == (Outcome.ABSTAIN, RULE_FAIL_CLOSED, [])
    assert any("protocol" in e or "DecisionResponse" in e for e in _errors(d)), _errors(d)
    assert d.trace.to_json()  # the trace serializes: nothing non-finite was recorded


def test_an_honest_response_is_recorded_unchanged() -> None:
    plain = demo_router(ScriptedBackend(scripts.R1, model=SCENARIO_MODEL)).decide(scripts.R1_REQUEST)
    passed = demo_router(Returning(lambda r: r)).decide(scripts.R1_REQUEST)
    assert [c.response for r in plain.trace.rounds for c in r.calls] == \
        [c.response for r in passed.trace.rounds for c in r.calls]  # fmt: skip


def _dict_answers(response: DecisionResponse, change: Any = None) -> DecisionResponse:
    """``response`` rebuilt with ``model_construct`` and every answer a plain dict (its dump, edited by ``change``)."""
    answers = {q: a.model_dump() for q, a in response.answers.items()}
    if change is not None:
        change(answers)
    return DecisionResponse.model_construct(model=response.model, answers=answers, usage=response.usage, id=None,
                                            provider=None)  # fmt: skip


def test_a_response_of_plain_dict_answers_decides_as_its_validated_models() -> None:
    """A custom backend that builds a response with ``model_construct`` and plain-dict answers: the router decodes
    the response the wire models validate (never the unvalidated object, whose dicts crashed the decoder), so it decides
    as the honest response and records the same bytes."""
    plain = demo_router(ScriptedBackend(scripts.R1, model=SCENARIO_MODEL)).decide(scripts.R1_REQUEST)
    raw = demo_router(Returning(_dict_answers)).decide(scripts.R1_REQUEST)
    assert (raw.outcome, raw.rule, [c.arguments for c in raw.tool_calls]) == \
        (plain.outcome, plain.rule, [c.arguments for c in plain.tool_calls])  # fmt: skip
    assert [c.response for r in plain.trace.rounds for c in r.calls] == \
        [c.response for r in raw.trace.rounds for c in r.calls]  # fmt: skip


def _first_noul(answers: dict[str, Any], update: dict[str, Any]) -> None:
    qid = next(q for q, a in answers.items() if a["type"] == "noul")
    answers[qid] = {**answers[qid], **update}


@pytest.mark.parametrize(
    "change",
    [lambda a: _first_noul(a, {"noul": math.nan}), lambda a: _first_noul(a, {"noul": "yes"}),
     lambda a: _first_noul(a, {"type": "bogus"}), lambda a: a.update({next(iter(a)): ["not", "an", "answer"]})],
    ids=["dict-nan", "dict-str", "dict-type", "list"],
)  # fmt: skip
def test_a_plain_dict_answer_that_does_not_validate_fails_closed(change: Any) -> None:
    d = demo_router(Returning(lambda r: _dict_answers(r, change))).decide(scripts.R1_REQUEST)
    assert (d.outcome, d.rule, d.tool_calls) == (Outcome.ABSTAIN, RULE_FAIL_CLOSED, [])
    assert any("protocol" in e for e in _errors(d)), _errors(d)
