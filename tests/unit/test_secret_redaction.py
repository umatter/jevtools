"""Secrets never appear in traces or other records (DECISIONS "§3.5.1 / §14 secrets never leave the host").

A secret slot's value (kind ``secret``, a copy of a secret profile field, a record leaf holding one) is recorded as
``SECRET_MARKER`` in the trace (bindings, call, notes), ``Decision.slots``, feedback rows, the loop's observations and
entities, and every Ballot document; only the executable call (``Decision.call`` / ``tool_calls``) and the pending
handle hold the real value. Scripted answers are illustrative [I]; they drive the branches, not Jev accuracy.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from jevtools.backends.scripted import ScriptedBackend
from jevtools.canonical import canonical_str
from jevtools.cli import explain
from jevtools.context import Context
from jevtools.decision import Decision, Pending, PendingAction, ToolCall, idempotency_key
from jevtools.feedback import FeedbackLog, FeedbackRecord
from jevtools.loop import Agent, LoopBudget
from jevtools.policy import Outcome
from jevtools.redact import SECRET_MARKER, Redactor
from jevtools.router import Router
from jevtools.spec.catalog import Catalog
from jevtools.trace import Trace, verify
from jevtools.wire import DecisionRequest

NOW = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)
API_KEY = "sk-live-SUPERSECRET-123"
PIN = "4321"
VAULT = "vault-token-77xq"
PASSWORD = "hunter2pw"
SECRETS = (API_KEY, PIN, VAULT, PASSWORD)
REQUEST = "Post in ops that the deploy is done"

PROPS: dict[str, Any] = {
    "channel": {"type": "string", "enum": ["general", "ops"], "description": "Channel"},
    "api_key": {"type": "string", "description": "API key", "x-jev": {"default_from": "user.api_key"}},
    "token": {"type": "string", "description": "Vault token", "x-jev": {"kind": "secret", "default_from":
                                                                         "user.vault.token"}},
    "auth": {"type": "object", "description": "Authentication", "required": ["pin", "region"], "properties": {
        "pin": {"type": "string", "description": "PIN", "x-jev": {"kind": "derived", "default_from": "user.bank_pin"}},
        "region": {"type": "string", "description": "Region", "x-jev": {"kind": "derived"}, "default": "eu"}}},
}  # fmt: skip
POST = {"type": "function", "function": {"name": "post_update", "description": "Post a status update.",
        "parameters": {"type": "object", "required": list(PROPS), "properties": PROPS}}}  # fmt: skip
ANSWERS = {"tool": {"post_update": 0.97, "NO_TOOL": 0.02, "UNSUPPORTED": 0.01}, "post_update.authorized": 0.97,
           "post_update.channel": {"ops": 0.97}, "*.done_after": 0.97}  # fmt: skip
USER = {"name": "Sam", "api_key": API_KEY, "bank_pin": PIN, "vault": {"token": VAULT}, "password": PASSWORD}


def _tool(**xjev: Any) -> dict[str, Any]:
    tool = json.loads(json.dumps(POST))
    tool["function"]["x-jev"] = xjev
    return tool


def _router(tool: dict[str, Any] | None = None, *, script: Any = None, user: dict[str, Any] | None = None,
            **kw: Any) -> tuple[Router, list[str]]:  # fmt: skip
    sent: list[str] = []
    answers = script if script is not None else ANSWERS

    def record(req: DecisionRequest) -> Any:
        sent.append(canonical_str(req.to_wire()))
        return answers(req) if callable(answers) else answers

    ctx = Context(now=NOW, user=dict(USER if user is None else user))
    return Router([tool or POST], backend=ScriptedBackend(record), context=ctx, **kw), sent


def _leaks(text: str) -> list[str]:
    return [s for s in SECRETS if s in text]


def _trace_text(d: Decision) -> str:
    return canonical_str(d.trace.to_doc())


REDACTED = {"channel": "ops", "api_key": SECRET_MARKER, "token": SECRET_MARKER,
            "auth": {"pin": SECRET_MARKER, "region": "eu"}}  # fmt: skip
REAL = {"channel": "ops", "api_key": API_KEY, "token": VAULT, "auth": {"pin": PIN, "region": "eu"}}


# --------------------------------------------------------------------------------------------------------------------
# The trace, Decision.slots, repr/str, x_jev, ids
# --------------------------------------------------------------------------------------------------------------------


def test_the_trace_holds_the_marker_and_the_executable_call_the_value() -> None:
    router, sent = _router()
    d = router.decide(REQUEST)
    assert d.outcome is Outcome.EXECUTE
    assert d.tool_calls[0].arguments == REAL and d.call is not None and d.call.arguments == REAL
    assert d.trace.call == {"name": "post_update", "arguments": REDACTED}
    assert {n: b["value"] for n, b in d.trace.bindings.items()} == REDACTED
    assert _leaks(_trace_text(d)) == [] and _leaks(" ".join(sent)) == []
    assert _leaks(explain(d.trace)) == []


def test_decision_slots_repr_and_str_hold_the_marker() -> None:
    d = _router()[0].decide(REQUEST)
    assert {n: r.value for n, r in d.slots.items()} == REDACTED
    doc = d.to_doc()
    assert _leaks(canonical_str(doc["slots"])) == []
    assert doc["tool_calls"][0]["arguments"] == REAL  # the native document's executable call
    assert d.call is not None and _leaks(str(d.call)) == [] and _leaks(repr(d.call)) == []
    assert _leaks(repr(d)) == [] and _leaks(repr(d.tool_calls)) == []
    message = d.to_openai_message()
    assert _leaks(canonical_str(message["x_jev"])) == []
    assert json.loads(message["tool_calls"][0]["function"]["arguments"]) == REAL


def test_ids_derive_from_the_redacted_arguments() -> None:
    """A hash of the real arguments would let anyone holding the key (x_jev, logs, the trace) try every PIN."""
    d = _router()[0].decide(REQUEST)
    call = d.tool_calls[0]
    assert call.idempotency_key == idempotency_key(d.trace_id, "post_update", REDACTED) == d.trace.idempotency_key
    assert call.idempotency_key != idempotency_key(d.trace_id, "post_update", REAL)
    assert call.redacted().arguments == REDACTED and call.redacted().id == call.id
    other = _router(user={**USER, "bank_pin": "9999", "api_key": "sk-live-OTHER"})[0].decide(REQUEST)
    assert other.trace.context["sha256"] == d.trace.context["sha256"] and other.trace_id == d.trace_id


def test_tool_call_build_without_secret_paths_is_unchanged() -> None:
    call = ToolCall.build("f", {"a": 1}, trace_id="tr_x")
    assert call.redacted() is call and call.redacted_arguments == {"a": 1}
    assert call.idempotency_key == idempotency_key("tr_x", "f", {"a": 1})


def test_a_pending_handles_repr_holds_the_marker_but_the_handle_the_value() -> None:
    """A clarify on a secret slot offers its default as a pick option; the handle resumes with the real value, while
    ``repr`` (of the handle, and so of the decision) shows the marker and only the keys of the private state. Found by
    ``tests/property/test_secrets.py`` under ``explore``."""
    call = ToolCall.build("login", {"user": "sam", "login": PASSWORD}, trace_id="tr_x", secret_paths=[("login",)])
    options = {"pick:login:0": PendingAction(action="bind", slot="login", value=PASSWORD, label="NOT_STATED"),
               "pick:user:0": PendingAction(action="bind", slot="user", value="sam", label="sam")}  # fmt: skip
    pending = Pending.new(pending_id="p", decision_id="d", ballot_sha256="b", created_at=NOW, call=call,
                          options=options, state={"messages": [{"content": PASSWORD}]})  # fmt: skip
    assert pending.options["pick:login:0"].value == PASSWORD and pending.call is not None
    assert pending.call.arguments["login"] == PASSWORD
    text = repr(pending)
    assert _leaks(text) == [] and SECRET_MARKER in text and "'sam'" in text and "messages" in text


def test_the_context_hash_is_over_the_redacted_profile() -> None:
    base = Context(now=NOW, user={"name": "Sam", "pin": "1111"})
    other = Context(now=NOW, user={"name": "Sam", "pin": "2222"})
    assert base.sha256 == other.sha256
    one, two = Context(now=NOW, user={"vault": 1}), Context(now=NOW, user={"vault": 2})
    assert one.digest({"vault"}) == two.digest({"vault"}) and one.sha256 != two.sha256
    plain = Context(now=NOW, user={"name": "Sam"})
    from jevtools.canonical import sha256_of

    assert plain.sha256 == sha256_of(plain.to_doc())  # no secret field: the plain document's digest


# --------------------------------------------------------------------------------------------------------------------
# verify: by provenance, with and without the context; forgeries fail
# --------------------------------------------------------------------------------------------------------------------


def test_an_honest_trace_with_secrets_verifies_with_and_without_the_context() -> None:
    router, _ = _router()
    d = router.decide(REQUEST)
    with_ctx = verify(d.trace, catalog=router.catalog, context=router.context_for(REQUEST), policy=router.policy)
    assert with_ctx.ok, with_ctx.failures
    without = verify(d.trace, catalog=router.catalog, policy=router.policy)
    assert without.ok, without.failures
    assert {c.name: c.ok for c in without.checks}["redecode"] is True
    assert {c.name: c.ok for c in without.checks}["secrets"] is True


def _forged(trace: Trace, binding: str, value: Any) -> dict[str, Any]:
    doc = trace.to_doc()
    doc["bindings"][binding]["value"] = value
    doc["call"]["arguments"][binding] = value
    doc["idempotency_key"] = idempotency_key(doc["trace_id"], doc["call"]["name"], doc["call"]["arguments"])
    return doc


@pytest.mark.parametrize("with_context", [True, False])
@pytest.mark.parametrize(("binding", "value"), [("api_key", API_KEY), ("api_key", "sk-live-other"),
                                                 ("auth", {"pin": PIN, "region": "eu"}),
                                                 ("channel", SECRET_MARKER),
                                                 ("auth", {"pin": SECRET_MARKER, "region": SECRET_MARKER}),
                                                 ])  # fmt: skip
def test_a_forged_secret_binding_fails(binding: str, value: Any, with_context: bool) -> None:
    """A trace that records a secret's value, or claims a slot that is not secret is one, fails ``secrets`` (and the
    re-decode, which redacts what it recomputes)."""
    router, _ = _router()
    d = router.decide(REQUEST)
    ctx = router.context_for(REQUEST) if with_context else None
    report = verify(_forged(d.trace, binding, value), catalog=router.catalog, context=ctx, policy=router.policy)
    failed = {c.name for c in report.failures}
    assert "secrets" in failed and "redecode" in failed, report.checks


# --------------------------------------------------------------------------------------------------------------------
# Ballots, prompts and defaults that copy a secret profile field
# --------------------------------------------------------------------------------------------------------------------

LOGIN = {"type": "function", "function": {"name": "sign_in", "description": "Sign in to the portal.",
         "x-jev": {"risk": "external"}, "parameters": {"type": "object", "required": ["login", "site"],
         "properties": {"site": {"type": "string", "enum": ["portal", "admin"], "description": "Site"},
                        "login": {"type": "string", "description": "The login secret",
                                  "x-jev": {"kind": "span", "default_from": "user.password"}}}}}}  # fmt: skip


def test_a_default_from_a_secret_field_is_the_marker_in_every_stored_ballot() -> None:
    """A slot of any kind that defaults to a secret profile field is asked (``NOT_STATED`` decodes to the default):
    the stored Ballot, whose hash is in the trace, holds the marker, so neither the Ballot nor its hash reveals it."""
    script = {"tool": {"sign_in": 0.97, "NO_TOOL": 0.02, "UNSUPPORTED": 0.01}, "sign_in.authorized": 0.97,
              "sign_in.site": {"portal": 0.97}, "sign_in.login": {"NOT_STATED": 0.97}}  # fmt: skip
    router, sent = _router(LOGIN, script=script, user={k: v for k, v in USER.items() if k != "vault"})
    d = router.decide("Sign me in to the portal")
    assert d.outcome is Outcome.EXECUTE and d.tool_calls[0].arguments["login"] == PASSWORD
    assert d.trace.bindings["login"]["value"] == SECRET_MARKER
    assert _leaks(_trace_text(d)) == [] and _leaks(" ".join(sent)) == []
    sentinel = d.trace.rounds[0].ballot["questions"][-1]["sentinels"]["NOT_STATED"]  # type: ignore[index]
    assert sentinel["value"] == SECRET_MARKER and sentinel["secret"] is True
    for context in (router.context_for("Sign me in to the portal"), None):
        report = verify(d.trace, catalog=router.catalog, context=context, policy=router.policy)
        assert report.ok, report.failures


def test_a_derived_copy_of_a_secret_is_never_shown_on_a_card() -> None:
    router, sent = _router(_tool(risk="external", confirm="always"))
    d = router.decide(REQUEST)
    assert d.outcome is Outcome.CONFIRM and d.prompt is not None
    assert _leaks(d.prompt.text) == [] and _leaks(canonical_str(d.to_openai_message())) == []
    assert _leaks(_trace_text(d)) == [] and _leaks(" ".join(sent)) == []
    assert d.pending is not None and d.pending.call is not None and d.pending.call.arguments == REAL  # resumes it
    assert _leaks(repr(d.pending)) == []
    done = router.resume(d.pending.pending_id, selection="ok")
    assert done.outcome is Outcome.EXECUTE and done.tool_calls[0].arguments == REAL
    assert _leaks(_trace_text(done)) == []
    report = verify(done.trace, catalog=router.catalog, card=d.trace, policy=router.policy)
    assert report.ok, report.failures


def test_check_notes_never_quote_a_proposed_secret() -> None:
    router, _ = _router(_tool(risk="external"))
    d = router.check(REQUEST, {"name": "post_update", "arguments": {**REAL, "api_key": "sk-live-proposed-0000"}})
    assert "sk-live-proposed-0000" not in _trace_text(d) and _leaks(_trace_text(d)) == []


def test_the_filler_never_sees_a_secret_copy() -> None:
    redactor = Redactor(Catalog.from_openai([POST]))
    assert redactor.paths("post_update") == (("api_key",), ("token",), ("auth", "pin"))
    assert redactor.holds("post_update", "auth") and not redactor.whole("post_update", "auth")
    assert not redactor.holds("post_update", "channel")


# --------------------------------------------------------------------------------------------------------------------
# Feedback rows, the loop's observations and entities
# --------------------------------------------------------------------------------------------------------------------


def test_feedback_rows_hold_the_marker(tmp_path: Path) -> None:
    d = _router()[0].decide(REQUEST)
    record = FeedbackRecord.of(d, "accepted")
    assert record is not None and record.arguments == REDACTED
    log = FeedbackLog(tmp_path / "f.jsonl", keep_arguments=True)
    log.add(d, "accepted")
    assert _leaks((tmp_path / "f.jsonl").read_text()) == []


def test_the_loop_records_no_secret_and_never_sends_one() -> None:
    """An executed call's arguments become the observation's (``progress`` lines in the next state) and pinned
    entities: both hold the marker, so the next round sends Jev no secret."""
    router, sent = _router(script={**ANSWERS, "*.done_after": 0.1})
    runs: list[dict[str, Any]] = []
    agent = Agent(router, {"post_update": lambda **kw: runs.append(kw) or {"ok": True}},
                  budget=LoopBudget(max_steps=2))  # fmt: skip
    result = agent.run(REQUEST)
    assert runs and runs[0] == REAL  # the executor got the real values
    assert len(sent) >= 2 and _leaks(" ".join(sent)) == []
    assert all(_leaks(canonical_str(o.arguments)) == [] for o in result.observations)
    assert _leaks(canonical_str(result.entities.to_json())) == []
    assert all(_leaks(_trace_text(d)) == [] for d in result.decisions)


def test_progress_lines_from_the_hosts_history_are_redacted() -> None:
    """A host (the proxy's client) sends back the executed call with its real arguments: the progress line Jev reads
    shows the marker."""
    call = {"id": "call_1", "type": "function", "function": {"name": "post_update", "arguments": json.dumps(REAL)}}
    messages = [{"role": "user", "content": REQUEST}, {"role": "assistant", "content": None, "tool_calls": [call]},
                {"role": "tool", "tool_call_id": "call_1", "content": "{\"posted\": true}"}]  # fmt: skip
    router, sent = _router()
    router.decide(messages, mode="loop")
    assert sent and _leaks(" ".join(sent)) == []
