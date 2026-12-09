"""Where the trace store and decision log (DECISIONS "Operability: decision log and trace store") meet explain, the
one-line repr and the typed errors (DECISIONS "§3.10 / §14 explain is a record", "§9.1 typed errors"): a trace read
back from a store explains as the decision it came from did, a check refusal's bottleneck stays hidden in every record
the store and the log keep, ``TraceStoreError`` is a typed error no resume or usage handler mistakes for the caller's
fault, and the router's store-failure warning is one line that names no call. Scripted answers only; nothing here is
evidence about Jev's accuracy."""

from __future__ import annotations

import io
import json
import logging
import pickle
from pathlib import Path
from typing import Any

import pytest

import jevtools as jt
from jevtools.backends.scripted import ScriptedBackend
from jevtools.canonical import canonical_str
from jevtools.cli import main as cli_main
from jevtools.errors import JevtoolsError, PendingError, TraceStoreError, UsageError
from jevtools.explain import explain_trace
from jevtools.policy import Outcome
from jevtools.redact import SECRET_MARKER, Redactor
from jevtools.router import RULE_CHECK_SECRET, RULE_CHECK_UNDECLARED, Router
from jevtools.serve.records import DecisionLog, decision_record
from jevtools.trace import Trace
from jevtools.trace_store import DirectoryTraceStore
from jevtools.wire import DecisionRequest
from tests.scenario import scripts
from tests.scenario.fixtures import scenario_messages, scenario_router
from tests.support import record_texts
from tests.unit.test_secret_redaction import API_KEY, NOTE, PASSWORD, _router

REQUEST = "Post a note that the deploy is done"


def _store(tmp_path: Path) -> DirectoryTraceStore:
    return DirectoryTraceStore(tmp_path / "traces", fsync=False)


def _stored_bytes(tmp_path: Path) -> str:
    return "".join(p.read_text(encoding="utf-8") for p in sorted((tmp_path / "traces").rglob("*.json")))


def _cli_explain(trace_id: str, store: Path) -> tuple[int, str]:
    out, err = io.StringIO(), io.StringIO()
    code = cli_main(["explain", trace_id, "--store", str(store)], out=out, err=err)
    return code, out.getvalue() + err.getvalue()


# --------------------------------------------------------------------------------------------------------------------
# explain over a trace read back from the store
# --------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("name", "script", "messages"), [
    ("execute", scripts.R1, scenario_messages(scripts.R1_REQUEST)),
    ("clarify", scripts.R2, scenario_messages(scripts.R2_REQUEST, history=True)),
], ids=["execute", "clarify"])  # fmt: skip
def test_a_trace_read_back_from_the_store_explains_as_the_decision_did(
    tmp_path: Path, name: str, script: Any, messages: list[dict[str, str]]
) -> None:
    store = _store(tmp_path)
    router, _ = scenario_router(script, trace_store=store)
    d = router.decide(messages)
    assert d.trace is not None
    [back] = store.get(d.trace_id)
    assert back.to_doc() == d.trace.to_doc()
    account = d.trace.explain()
    assert back.explain() == account == explain_trace(back) == explain_trace(back.to_doc())
    # with the policy that decided, the decision's account opens with exactly what the stored trace explains to
    assert back.explain(router.policy) == d.trace.explain(router.policy)
    assert d.explain(router.policy).startswith(back.explain(router.policy))
    code, printed = _cli_explain(d.trace_id, tmp_path / "traces")
    assert code == 0 and account in printed and "not verified" in printed


def test_a_click_read_back_from_the_store_explains_as_the_click_did(tmp_path: Path) -> None:
    store = _store(tmp_path)
    router, _ = scenario_router(scripts.R2, trace_store=store)
    card = router.decide(scenario_messages(scripts.R2_REQUEST, history=True))
    assert card.pending_id is not None
    click = router.resume(card.pending_id, selection="ok")
    assert click.outcome is Outcome.EXECUTE and click.trace is not None
    [back] = store.get(click.trace_id)
    assert back.resumed_from == card.pending_id
    assert back.explain() == click.trace.explain()
    assert click.explain(router.policy).startswith(back.explain(router.policy))


# --------------------------------------------------------------------------------------------------------------------
# a check refusal's bottleneck in the store and the decision log
# --------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("secret", [API_KEY, PASSWORD], ids=["unguessable", "guessable"])
def test_a_secret_argument_key_stays_hidden_in_the_store_and_the_decision_log(tmp_path: Path, secret: str) -> None:
    """A proposer that used a profile secret as an undeclared argument key (``C4.check.undeclared``): the stored
    file, ``explain`` of the trace read back (in code and from the CLI), and the decision-log record of the decision
    hold the marker. A guessable secret stays as written on the requester's side only (no oracle), so the log takes
    the record view of the bottleneck and does not rely on its scrub alone."""
    store = _store(tmp_path)
    router, _ = _router(NOTE, script={"post_note.authorized": 0.97}, trace_store=store)
    d = router.check(REQUEST, {"name": "post_note", "arguments": {"text": "deploy done", secret: 1}})
    assert (d.outcome, d.rule) == (Outcome.REFUSE, RULE_CHECK_UNDECLARED)
    [back] = store.get(d.trace_id)
    code, printed = _cli_explain(d.trace_id, tmp_path / "traces")
    assert code == 0
    texts = {"stored": _stored_bytes(tmp_path), "explain(back)": back.explain(), "cli": printed,
             **record_texts(d)}  # fmt: skip
    # the request's scrub (what the proxy uses), and a scrub that knows no profile (only tokens): both hide it
    profile = DecisionLog("off").scrubber(Redactor.of(router.catalog, router.context))
    blind = DecisionLog("off", tokens=("bearer-token-0123456789",)).scrubber(Redactor.of(router.catalog, None))
    for label, scrub in (("log", profile), ("log, blind scrub", blind)):
        record = decision_record(d, stored={d.trace_id: None}, store=True, scrub=scrub)
        assert record["bottleneck"] == {"slot": SECRET_MARKER, "shape": "undeclared"}, label
        texts[label] = json.dumps(record, ensure_ascii=False)
    assert {where: where for where, text in texts.items() if secret in text} == {}
    assert SECRET_MARKER in back.explain()


def test_a_copied_secret_refusal_is_stored_and_logged_without_the_secret(tmp_path: Path) -> None:
    store = _store(tmp_path)
    router, _ = _router(NOTE, script={"post_note.authorized": 0.97}, trace_store=store)
    d = router.check(REQUEST, {"name": "post_note", "arguments": {"text": f"deploy done, key {API_KEY}"}})
    assert d.rule == RULE_CHECK_SECRET
    [back] = store.get(d.trace_id)
    scrub = DecisionLog("off").scrubber(Redactor.of(router.catalog, router.context))
    record = decision_record(d, stored={}, store=True, scrub=scrub)
    for text in (_stored_bytes(tmp_path), back.explain(), json.dumps(record, ensure_ascii=False)):
        assert API_KEY not in text


def test_an_ordinary_bottleneck_is_logged_as_the_records_show_it(tmp_path: Path) -> None:
    router, _ = _router(NOTE, script={"post_note.authorized": 0.97}, trace_store=_store(tmp_path))
    d = router.check(REQUEST, {"name": "post_note", "arguments": {"text": "deploy done", "colour": 1}})
    scrub = DecisionLog("off").scrubber(Redactor.of(router.catalog, router.context))
    record = decision_record(d, stored={}, store=True, scrub=scrub)
    assert record["bottleneck"] == {"slot": "colour", "shape": "undeclared"}
    assert "bottleneck=colour" in str(d)


# --------------------------------------------------------------------------------------------------------------------
# TraceStoreError among the typed errors
# --------------------------------------------------------------------------------------------------------------------


def test_trace_store_error_is_a_typed_runtime_error_no_usage_handler_catches() -> None:
    exc = TraceStoreError(cause_type="OSError", trace_id="tr_0123abcd", decision_id="dec_0123abcd", outcome="execute",
                          rule="P9.read.execute")  # fmt: skip
    assert isinstance(exc, JevtoolsError) and isinstance(exc, RuntimeError)
    assert not isinstance(exc, (ValueError, KeyError, LookupError, PermissionError, PendingError, UsageError))
    assert TraceStoreError.propagates_from_backend is False
    assert jt.TraceStoreError is TraceStoreError and "TraceStoreError" in jt.__all__
    back = pickle.loads(pickle.dumps(exc))
    assert type(back) is TraceStoreError and vars(back) == vars(exc) and str(back) == str(exc)
    assert "\n" not in str(exc) and "\n" not in repr(exc)


def test_a_backend_that_raises_trace_store_error_fails_the_round_closed_and_its_trace_is_stored(
    tmp_path: Path,
) -> None:
    """Only the router's own store raises ``TraceStoreError`` truthfully. A backend raising one is a fault: the round
    fails closed (P0) instead of reaching the host as a lost decision with ids the router never made, and the round's
    own trace is stored."""

    def backend(_: DecisionRequest) -> Any:
        raise TraceStoreError(cause_type="OSError", trace_id="tr_deadbeef", decision_id="dec_deadbeef",
                              outcome="execute", rule="P9.read.execute")  # fmt: skip

    store = _store(tmp_path)
    router, _ = scenario_router(backend, trace_store=store)
    d = router.decide(scenario_messages(scripts.R1_REQUEST))
    assert d.outcome is not Outcome.EXECUTE and d.rule.startswith("P0") and d.tool_calls == []
    assert d.decision_id != "dec_deadbeef"
    assert d.trace is not None
    [back] = store.get(d.trace_id)
    assert back.explain() == d.trace.explain()


def test_a_store_failure_is_not_read_as_a_resume_refusal_or_turned_into_p0(tmp_path: Path) -> None:
    """The router's own store failing during a resume raises ``TraceStoreError`` (no ``except KeyError`` or
    ``except PendingError`` around a resume catches it), and the card stays answerable."""

    class Flaky:
        def __init__(self) -> None:
            self.fail = False
            self.inner = _store(tmp_path)

        def put(self, trace: Trace) -> str | None:
            if self.fail:
                raise OSError(f"disk full writing {API_KEY}")
            return self.inner.put(trace)

    store = Flaky()
    router, _ = scenario_router(scripts.R2, trace_store=store)
    card = router.decide(scenario_messages(scripts.R2_REQUEST, history=True))
    assert card.pending_id is not None
    store.fail = True
    with pytest.raises(TraceStoreError) as raised:
        try:
            router.resume(card.pending_id, selection="ok")
        except (KeyError, ValueError, PendingError):  # pragma: no cover - the failure must not land here
            pytest.fail("a store failure was read as a resume refusal")
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
    assert API_KEY not in str(raised.value) and raised.value.cause_type == "OSError"
    store.fail = False
    assert router.resume(card.pending_id, selection="ok").outcome is Outcome.EXECUTE


# --------------------------------------------------------------------------------------------------------------------
# the one-line records the new paths write
# --------------------------------------------------------------------------------------------------------------------


def test_the_store_failure_warning_is_one_line_naming_no_call(caplog: pytest.LogCaptureFixture) -> None:
    class Down:
        def put(self, trace: Trace) -> str | None:
            raise OSError(f"cannot write {API_KEY}")

    router, _ = _router(NOTE, script={"post_note.authorized": 0.97}, trace_store=Down())
    with caplog.at_level(logging.DEBUG, logger="jevtools"), pytest.raises(TraceStoreError) as raised:
        router.check(REQUEST, {"name": "post_note", "arguments": {"text": "the deploy is done"}}, verify=False)
    [warning] = [r for r in caplog.records if "trace store" in r.getMessage()]
    message = warning.getMessage()
    assert "\n" not in message and warning.exc_info is None
    assert raised.value.decision_id in message and "OSError" in message
    for leaked in (API_KEY, "the deploy is done", "post_note(", "Decision(", "Trace("):
        assert leaked not in message and leaked not in str(raised.value) and leaked not in repr(raised.value)


def test_a_stored_decisions_str_and_repr_stay_one_line(tmp_path: Path) -> None:
    store = _store(tmp_path)
    router, _ = scenario_router(scripts.R2, trace_store=store)
    d = router.decide(scenario_messages(scripts.R2_REQUEST, history=True))
    for text in (str(d), repr(d)):
        assert "\n" not in text and d.decision_id in text and len(text) < 400
    assert repr(store).startswith("DirectoryTraceStore(") and "\n" not in repr(store)


def test_a_decision_rebuilt_from_its_stored_trace_explains_the_bottleneck_from_the_trace(tmp_path: Path) -> None:
    """A decision rebuilt from a dump has no record view (``_hidden_known``); its records take the bottleneck from the
    trace, and the trace read back from the store carries the same marker."""
    from jevtools.decision import Decision

    store = _store(tmp_path)
    router, _ = _router(NOTE, script={"post_note.authorized": 0.97}, trace_store=store)
    d = router.check(REQUEST, {"name": "post_note", "arguments": {"text": "deploy done", PASSWORD: 1}})
    rebuilt = Decision.model_validate(d.model_dump())
    [back] = store.get(d.trace_id)
    assert back.outcome["bottleneck"] == SECRET_MARKER
    scrub = DecisionLog("off").scrubber(Redactor.of(router.catalog, None))
    record = decision_record(rebuilt, stored={}, store=True, scrub=scrub)
    assert record["bottleneck"] == {"slot": SECRET_MARKER, "shape": "undeclared"}
    for text in (str(rebuilt), repr(rebuilt), rebuilt.explain()):
        assert PASSWORD not in text
    # the record documents too (DECISIONS "§3.10 / §14 a decision without its record view"): the bottleneck and the
    # call from the trace; without it the call's keys (the proposer's, a profile secret among them) are not shown
    from jevtools.decision import ARGUMENTS_NOT_SHOWN
    from jevtools.explain import NOT_SHOWN

    for doc in (rebuilt.to_doc(redacted=True), rebuilt.to_doc()):
        assert PASSWORD not in canonical_str(doc)
        assert doc["bottleneck"] == {"slot": SECRET_MARKER, "shape": "undeclared"}
        assert doc["call"] == {"name": "post_note", "arguments": back.call["arguments"]}
    bare = rebuilt.model_copy(update={"trace": None}).to_doc(redacted=True)
    assert bare["bottleneck"] == {"slot": NOT_SHOWN, "shape": "undeclared"}
    assert bare["call"] == {"name": "post_note", "arguments": {}, ARGUMENTS_NOT_SHOWN: 2}
    assert PASSWORD not in canonical_str(bare)


def test_router_with_a_store_keeps_the_typed_check_errors(tmp_path: Path) -> None:
    """A call of no catalog tool is refused before anything is stored: ``InvalidCallError`` names neither the name nor
    the arguments, and the store stays empty."""
    store = _store(tmp_path)
    router = Router([NOTE], backend=ScriptedBackend({"post_note.authorized": 0.97}), trace_store=store)
    with pytest.raises(jt.InvalidCallError) as raised:
        router.check(REQUEST, {"name": f"post_{API_KEY}", "arguments": {"text": API_KEY}})
    assert API_KEY not in str(raised.value)
    assert not (tmp_path / "traces").exists() or _stored_bytes(tmp_path) == ""
