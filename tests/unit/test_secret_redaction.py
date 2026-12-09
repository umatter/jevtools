"""Secrets never appear in traces or other records (DECISIONS "§3.5.1 / §14 secrets never leave the host").

A secret slot's value (kind ``secret``, a copy of a secret profile field, a record leaf holding one) is recorded as
``SECRET_MARKER`` in the trace (bindings, call, notes), ``Decision.slots``, feedback rows, the loop's observations and
entities, and every Ballot document; only the executable call (``Decision.call`` / ``tool_calls``) and the pending
handle hold the real value. Scripted answers are illustrative [I]; they drive the branches, not Jev accuracy.
"""

from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from jevtools.backends.scripted import ScriptedBackend
from jevtools.canonical import canonical_str
from jevtools.cli import explain
from jevtools.context import Context
from jevtools.decision import Decision, Pending, PendingAction, Prompt, ToolCall, idempotency_key
from jevtools.errors import PendingScopeError, UsageError
from jevtools.explain import NOT_SHOWN
from jevtools.feedback import FeedbackLog, FeedbackRecord
from jevtools.loop import Agent, LoopBudget
from jevtools.policy import Outcome
from jevtools.redact import SECRET_MARKER, Redactor
from jevtools.router import Router
from jevtools.spec.catalog import Catalog
from jevtools.trace import Trace, verify
from jevtools.wire import DecisionRequest
from tests.support import record_texts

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
    assert {name: _leaks(text) for name, text in record_texts(d).items() if _leaks(text)} == {}
    message = d.to_openai_message()
    assert _leaks(canonical_str(message["x_jev"])) == []
    assert json.loads(message["tool_calls"][0]["function"]["arguments"]) == REAL


def test_ids_derive_from_the_redacted_arguments() -> None:
    """A hash of the real arguments would let anyone holding the key (x_jev, logs, the trace) try every PIN. The
    context hash a record holds is the same for different secrets; the ids are not (an HMAC of the real secrets under
    the router's ``id_key`` is mixed in), so two requesters never share a pending handle, a trace id or a key."""
    d = _router()[0].decide(REQUEST)
    call = d.tool_calls[0]
    assert call.idempotency_key == idempotency_key(d.trace_id, "post_update", REDACTED) == d.trace.idempotency_key
    assert call.idempotency_key != idempotency_key(d.trace_id, "post_update", REAL)
    assert call.redacted().arguments == REDACTED and call.redacted().id == call.id
    other = _router(user={**USER, "bank_pin": "9999", "api_key": "sk-live-OTHER"})[0].decide(REQUEST)
    assert other.trace.context["sha256"] == d.trace.context["sha256"]
    assert other.trace_id != d.trace_id and other.tool_calls[0].idempotency_key != call.idempotency_key
    again = _router()[0].decide(REQUEST)  # same secrets, same process key: the same ids (a retry dedupes)
    assert again.trace_id == d.trace_id and again.tool_calls[0].idempotency_key == call.idempotency_key


def test_the_id_key_enters_only_the_ids_of_decisions_with_a_secret() -> None:
    keyed = _router(id_key=b"k" * 32)[0].decide(REQUEST)
    assert keyed.trace_id != _router()[0].decide(REQUEST).trace_id  # a secret: the key decides the ids
    assert keyed.trace_id == _router(id_key=b"k" * 32)[0].decide(REQUEST).trace_id  # a host key: stable ids
    plain = {"type": "function", "function": {"name": "post_update", "description": "Post a status update.",
             "parameters": {"type": "object", "required": ["channel"],
                            "properties": {"channel": PROPS["channel"]}}}}  # fmt: skip
    one = _router(plain, user={"name": "Sam"}, id_key=b"a" * 32)[0].decide(REQUEST)
    two = _router(plain, user={"name": "Sam"}, id_key="another key")[0].decide(REQUEST)
    assert one.trace_id == two.trace_id  # no secret: the ids are the plain digest's (golden fixtures unchanged)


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
                          options=options, state={"messages": [{"content": PASSWORD}]}).hide(())  # fmt: skip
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


# --------------------------------------------------------------------------------------------------------------------
# Requesters that differ only in a secret (second review)
# --------------------------------------------------------------------------------------------------------------------

KEYED = {"type": "function", "function": {"name": "post_update", "description": "Post a status update.",
         "x-jev": {"risk": "external", "confirm": "always"},
         "parameters": {"type": "object", "required": ["channel", "api_key"], "properties": {
             "channel": PROPS["channel"], "api_key": PROPS["api_key"]}}}}  # fmt: skip
CTX_A = Context(now=NOW, user={"name": "Sam", "api_key": "sk-TENANT-A"})
CTX_B = Context(now=NOW, user={"name": "Sam", "api_key": "sk-TENANT-B"})


def test_requesters_that_differ_only_in_a_secret_never_share_a_pending_handle() -> None:
    """One router, two requesters whose profiles differ only in a secret: each card keeps its own handle, a click on
    A's card (with or without A's context) runs A's call with A's credential, never B's."""
    router, _ = _router(KEYED)
    a, b = router.decide(REQUEST, context=CTX_A), router.decide(REQUEST, context=CTX_B)
    assert a.outcome is Outcome.CONFIRM and b.outcome is Outcome.CONFIRM
    assert a.trace.context["sha256"] == b.trace.context["sha256"]  # the records cannot tell them apart
    assert a.pending_id != b.pending_id and a.trace_id != b.trace_id and a.pending_id and b.pending_id
    done_a = router.resume(a.pending_id, selection="ok", context=CTX_A)
    assert done_a.outcome is Outcome.EXECUTE and done_a.tool_calls[0].arguments["api_key"] == "sk-TENANT-A"
    done_b = router.resume(b.pending_id, selection="ok")
    assert done_b.outcome is Outcome.EXECUTE and done_b.tool_calls[0].arguments["api_key"] == "sk-TENANT-B"
    assert done_a.tool_calls[0].idempotency_key != done_b.tool_calls[0].idempotency_key


def test_the_agent_runs_each_requesters_call_and_a_call_after_a_rotation() -> None:
    """The Agent dedupes on idempotency keys: two concurrent requesters that differ only in a secret each get their
    own execution and result, and a call made after the credential rotated is executed, not answered from the
    earlier (failed) observation."""
    import asyncio

    received: list[str] = []

    async def post_update(channel: str, api_key: str) -> dict[str, Any]:
        received.append(api_key)
        await asyncio.sleep(0.05)
        return {"ok": api_key != "sk-OLD", "receipt": f"receipt-for-{api_key}"}

    tool = json.loads(json.dumps(KEYED))
    tool["function"]["x-jev"] = {}
    router, _ = _router(tool)
    agent = Agent(router, {"post_update": post_update}, budget=LoopBudget(max_steps=1))

    async def both() -> list[Any]:
        return list(await asyncio.gather(agent.arun(REQUEST, context=CTX_A), agent.arun(REQUEST, context=CTX_B)))

    ra, rb = asyncio.run(both())
    assert sorted(received) == ["sk-TENANT-A", "sk-TENANT-B"]
    assert ra.observations[0].content["receipt"] == "receipt-for-sk-TENANT-A"
    assert rb.observations[0].content["receipt"] == "receipt-for-sk-TENANT-B"
    received.clear()
    host = Agent(router, {"post_update": post_update})
    for key in ("sk-OLD", "sk-NEW"):
        d = router.decide(REQUEST, context=Context(now=NOW, user={"api_key": key}))
        observation = host.execute(d.tool_calls[0])
        assert observation.content["ok"] is (key == "sk-NEW")
    assert received == ["sk-OLD", "sk-NEW"]


def test_a_secret_in_the_hosts_history_does_not_move_the_context_hash() -> None:
    """The host sends back an executed call with its real arguments: the context hash records hold redacts them (and
    a declared observation's), so it is the same whatever the secret; the ids still differ."""
    from jevtools.context import Observation
    from jevtools.kinds.base import context_sha256

    catalog = Catalog.from_openai([POST])

    def ctx(pin: str) -> Context:
        args = {**REAL, "auth": {"pin": pin, "region": "eu"}}
        call = {"id": "call_1", "type": "function", "function": {"name": "post_update", "arguments": json.dumps(args)}}
        messages = [{"role": "user", "content": REQUEST}, {"role": "assistant", "content": None, "tool_calls": [call]},
                    {"role": "tool", "tool_call_id": "call_1", "content": "posted"},
                    {"role": "user", "content": "Now post in general"}]  # fmt: skip
        observation = Observation(step=1, tool="post_update", content="posted", arguments=args)
        return Context(messages=messages, now=NOW, user={"name": "Sam"}, observations=[observation])

    one, two = ctx("4321"), ctx("9876")
    assert one.to_doc() != two.to_doc() and context_sha256(one, catalog) == context_sha256(two, catalog)
    assert SECRET_MARKER in canonical_str(one.redacted_doc(redact=Redactor(catalog).arguments))
    assert context_sha256(one, catalog) != context_sha256(ctx("4321").model_copy(update={"locale": "de-CH"}), catalog)
    plain = Context(now=NOW, messages=[{"role": "user", "content": REQUEST}])
    assert context_sha256(plain, catalog) == plain.sha256  # nothing to redact: the plain digest
    router, _ = _router(script={**ANSWERS, "*.done_after": 0.1})
    d1, d2 = router.decide(one.messages, context=one), router.decide(two.messages, context=two)
    assert d1.trace.context["sha256"] == d2.trace.context["sha256"] and d1.trace_id != d2.trace_id


# --------------------------------------------------------------------------------------------------------------------
# Menus, the native document, adapters and Guard (second review)
# --------------------------------------------------------------------------------------------------------------------

AUTH_PROPS: dict[str, Any] = {
    "channel": PROPS["channel"],
    "auth": {"type": "object", "description": "Authentication", "required": ["pin", "region"], "properties": {
        "pin": {"type": "string", "description": "PIN", "x-jev": {"kind": "derived", "default_from": "user.bank_pin"}},
        "region": {"type": "string", "description": "Region", "enum": ["eu", "us"]}}},
}  # fmt: skip
AUTH = {"type": "function", "function": {"name": "post_update", "description": "Post a status update.",
        "parameters": {"type": "object", "required": list(AUTH_PROPS), "properties": AUTH_PROPS}}}  # fmt: skip


def _menu_records(d: Decision) -> str:
    """Every record of a decision a menu reaches: x_jev, the native document, repr, the trace."""
    return " ".join([canonical_str(d.to_openai_message()), canonical_str(d.to_doc()), repr(d), _trace_text(d),
                     *record_texts(d).values()])  # fmt: skip


def test_a_menu_on_a_record_with_a_secret_leaf_shows_the_marker_and_a_click_executes() -> None:
    """An ambiguous record slot holding a secret leaf: its menu options show the marker (x_jev, the native document,
    ``repr``), the pending handle binds the real value, and the click executes without a TOCTOU re-plan."""
    user = {k: v for k, v in USER.items() if k != "vault"}  # a shared object's nested secret is sent (SECURITY.md)
    router, sent = _router(AUTH, script={**ANSWERS, "post_update.auth.region": {"eu": 0.5, "us": 0.49}}, user=user)
    d = router.decide(REQUEST)
    assert d.outcome is Outcome.CLARIFY and d.prompt is not None and d.pending is not None
    assert SECRET_MARKER in d.prompt.options[0].text and _leaks(_menu_records(d)) == []
    assert d.pending.options["pick:auth:0"].value == {"pin": PIN, "region": "eu"}
    done = router.resume(d.pending, selection="pick:auth:0")
    assert done.outcome is Outcome.EXECUTE and done.tool_calls[0].arguments["auth"] == {"pin": PIN, "region": "eu"}
    assert not any("TOCTOU" in n for n in done.trace.notes) and _leaks(_trace_text(done)) == []
    assert _leaks(" ".join(sent)) == []


LOGIN_SCRIPT = {"tool": {"sign_in": 0.97, "NO_TOOL": 0.02, "UNSUPPORTED": 0.01}, "sign_in.authorized": 0.97,
                "sign_in.site": {"portal": 0.97}, "sign_in.login": {"NOT_STATED": 0.5, "the portal": 0.48}}  # fmt: skip


def test_a_menu_on_a_whole_secret_slot_names_the_default_and_hides_the_rest() -> None:
    """A span slot that defaults to the password, ambiguous between the default and a span: the default shows as
    its gloss, the span as ``[secret]``; clicking the default executes with the password at once (no TOCTOU
    re-plan). After the password changed the requester is another one, and the handle refuses to resume."""
    user = {k: v for k, v in USER.items() if k != "vault"}
    router, _ = _router(LOGIN, script=LOGIN_SCRIPT, user=user)
    d = router.decide("Sign me in to the portal")
    assert d.outcome is Outcome.CLARIFY and d.prompt is not None and d.pending is not None
    texts = [o.text for o in d.prompt.options]
    assert "the user's password" in texts[0] and "[secret]" in texts[1] and _leaks(_menu_records(d)) == []
    assert d.pending.options["pick:login:0"].value == PASSWORD
    done = router.resume(d.pending, selection="pick:login:0")
    assert done.outcome is Outcome.EXECUTE and done.tool_calls[0].arguments["login"] == PASSWORD
    assert not any("TOCTOU" in n for n in done.trace.notes)
    d = router.decide("Sign me in to the portal")
    assert d.pending is not None
    changed = Context(now=NOW, user={**user, "password": "rotated-pw"}, messages="Sign me in to the portal")
    with pytest.raises(PendingScopeError):
        router.resume(d.pending, selection="pick:login:0", context=changed)


def test_the_native_documents_call_holds_the_marker_unless_it_executes() -> None:
    router, _ = _router(_tool(risk="external", confirm="always"))
    card = router.decide(REQUEST)
    assert card.outcome is Outcome.CONFIRM and card.call is not None and card.call.arguments == REAL
    assert card.to_doc()["call"]["arguments"] == REDACTED and _leaks(canonical_str(card.to_doc())) == []
    done = _router()[0].decide(REQUEST)
    assert done.to_doc()["call"]["arguments"] == REAL and done.to_doc()["tool_calls"][0]["arguments"] == REAL
    redacted = done.to_doc(redacted=True)
    assert redacted["call"]["arguments"] == REDACTED and redacted["tool_calls"][0]["arguments"] == REDACTED
    assert redacted["tool_calls"][0]["idempotency_key"] == done.tool_calls[0].idempotency_key


def test_the_adapters_metadata_holds_no_secret() -> None:
    """LangChain's ``response_metadata`` and pydantic-ai's ``provider_details`` (what checkpointers, LangSmith and
    Logfire persist) embed the redacted document; the executable call stays in the message's own tool calls."""
    pytest.importorskip("langchain_core")
    from jevtools.adapters.langchain import to_ai_message

    card = _router(_tool(risk="external", confirm="always"))[0].decide(REQUEST)
    assert _leaks(canonical_str(to_ai_message(card).response_metadata)) == []
    done = _router()[0].decide(REQUEST)
    message = to_ai_message(done)
    assert _leaks(canonical_str(message.response_metadata)) == [] and message.tool_calls[0]["args"] == REAL
    pytest.importorskip("pydantic_ai")
    from pydantic_ai import Agent as PydanticAgent
    from pydantic_ai.tools import Tool

    from jevtools.adapters.pydantic_ai import JevModel

    router, _ = _router(_tool(risk="external", confirm="always"))

    def post_update(channel: str, api_key: str, token: str, auth: dict[str, Any]) -> str:
        """Post a status update."""
        return "ok"

    result = PydanticAgent(JevModel(router, context=router.context), tools=[Tool(post_update)]).run_sync(REQUEST)
    assert _leaks(result.all_messages_json().decode()) == []


def test_a_guard_refusal_never_echoes_a_secret() -> None:
    from jevtools.guard import Guard

    guard = Guard([POST], context=Context(now=NOW, user=dict(USER)))
    call = {"id": "c1", "type": "function", "function": {"name": "post_update", "arguments": json.dumps(REAL)}}
    verdict = guard.check([{"role": "user", "content": REQUEST}], call)
    assert not verdict.allowed and verdict.reason is not None and SECRET_MARKER in verdict.reason
    assert _leaks(verdict.reason) == []
    screened = guard.screen([{"role": "user", "content": REQUEST}], [call])
    assert _leaks(json.dumps(screened.refusals)) == []


# --------------------------------------------------------------------------------------------------------------------
# verify reads the stored Ballots and the router's notes (second review)
# --------------------------------------------------------------------------------------------------------------------


def _rehash(doc: dict[str, Any]) -> dict[str, Any]:
    from jevtools.ballot import Ballot

    for rnd in doc["rounds"]:
        if rnd.get("ballot") is not None:
            rnd["ballot"].pop("ballot_sha256", None)
            rnd["ballot"]["ballot_sha256"] = rnd["ballot_sha256"] = Ballot.from_doc(rnd["ballot"]).sha256
    doc["ballot_sha256"] = doc["rounds"][0]["ballot_sha256"]
    return doc


def test_verify_fails_a_self_consistent_trace_whose_ballot_holds_a_secret() -> None:
    script = {**LOGIN_SCRIPT, "sign_in.login": {"NOT_STATED": 0.97}}
    user = {k: v for k, v in USER.items() if k != "vault"}
    router, _ = _router(LOGIN, script=script, user=user)
    d = router.decide("Sign me in to the portal")
    assert d.outcome is Outcome.EXECUTE
    doc = d.trace.to_doc()
    sentinel = doc["rounds"][0]["ballot"]["questions"][-1]["sentinels"]["NOT_STATED"]
    sentinel["value"] = PASSWORD
    del sentinel["secret"]
    report = verify(Trace.from_doc(_rehash(doc)), catalog=router.catalog, policy=router.policy)
    assert {c.name for c in report.failures} == {"secrets"}, report.checks  # self-consistent otherwise
    doc = d.trace.to_doc()
    doc["rounds"][0]["ballot"]["state"]["user"] = {"name": "Sam", "password": PASSWORD}
    report = verify(Trace.from_doc(_rehash(doc)), catalog=router.catalog, policy=router.policy)
    assert "secrets" in {c.name for c in report.failures}


@pytest.mark.parametrize("note", [f"check: api_key proposed {API_KEY!r}; offered []",
                                  f"check: api_key proposed {SECRET_MARKER!r}; offered [{API_KEY!r}]",
                                  f"TOCTOU: auth.pin: {PIN!r} no longer available"])  # fmt: skip
def test_verify_fails_a_note_that_quotes_a_secret(note: str) -> None:
    router, _ = _router()
    d = router.decide(REQUEST)
    doc = d.trace.to_doc()
    doc["notes"] = [note]
    report = verify(Trace.from_doc(doc), catalog=router.catalog, policy=router.policy)
    assert "secrets" in {c.name for c in report.failures}, report.checks
    doc["notes"] = [f"check: api_key proposed {SECRET_MARKER!r}; offered []",
                    "TOCTOU: auth.pin: a secret value no longer available"]  # fmt: skip
    report = verify(Trace.from_doc(doc), catalog=router.catalog, policy=router.policy)
    assert {c.name: c.ok for c in report.checks}["secrets"] is True


# --------------------------------------------------------------------------------------------------------------------
# TOCTOU of a record re-checks its leaves (second review)
# --------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("remove", [False, True])
def test_toctou_rechecks_a_records_registry_leaf(remove: bool) -> None:
    """A confirmed record with a registry email leaf executes while the row exists and re-plans once it is gone."""
    from tests import scenario_sources
    from tests.scenario import fixtures
    from tests.support import SCENARIO_NOW

    bob = "Bob Meier <bob.meier@muster.ch>"
    item = {"type": "object", "required": ["email"], "properties": {"email": {"type": "string", "format": "email"},
            "role": {"type": "string", "enum": ["required", "optional"]}}}  # fmt: skip
    fn = {"name": "invite", "description": "Invite someone to the review.", "x-jev": {"risk": "external",
          "confirm": "always"}, "parameters": {"type": "object", "properties": {"guest": item},
          "required": ["guest"]}}  # fmt: skip
    script = {
        "tool": {"invite": 0.99, "NO_TOOL": 0.005, "UNSUPPORTED": 0.005},
        "invite.authorized": 0.99,
        "invite.guest.email": {bob: 0.97},
        "invite.guest.role": {"optional": 0.97, "NOT_STATED": 0.03},
    }
    contacts = scenario_sources.contacts()
    catalog = Catalog.from_openai([{"type": "function", "function": fn}], sources=[contacts])
    request = "Invite Bob as optional"
    ctx = Context(messages=request, now=SCENARIO_NOW, locale="en-CH", sources=[contacts])
    router = Router(catalog, backend=ScriptedBackend(script), context=ctx)
    d = router.decide(request)
    assert d.outcome is Outcome.CONFIRM and d.pending is not None
    later = ctx
    if remove:
        rows = [r for r in scenario_sources.CONTACT_ROWS if "bob.meier" not in str(r)]
        later = Context(messages=request, now=SCENARIO_NOW, locale="en-CH", sources=[fixtures.contacts(rows)])
    done = router.resume(d.pending.pending_id, selection="ok", context=later)
    if remove:
        assert done.outcome is not Outcome.EXECUTE
        assert "TOCTOU: guest.email: 'bob.meier@muster.ch' no longer available" in done.trace.notes
    else:
        assert done.outcome is Outcome.EXECUTE and not any("TOCTOU" in n for n in done.trace.notes)


# --------------------------------------------------------------------------------------------------------------------
# Third review: copies of a secret leaf, check ids, the escalator's history, menus, verify's scan
# --------------------------------------------------------------------------------------------------------------------

LEAF_PROPS: dict[str, Any] = {
    "channel": PROPS["channel"],
    "creds": {"type": "object", "description": "Credentials", "required": ["key", "region"], "properties": {
        "key": {"type": "string", "description": "Key", "x-jev": {"kind": "secret", "default_from": "user.api_key"}},
        "region": {"type": "string", "description": "Region", "x-jev": {"kind": "derived"}, "default": "eu"}}},
    "header": {"type": "string", "description": "Auth header", "x-jev": {"default_from": "creds.key"}},
}  # fmt: skip
LEAF = {"type": "function", "function": {"name": "post_update", "description": "Post a status update.",
        "x-jev": {"risk": "external", "confirm": "always"},
        "parameters": {"type": "object", "required": list(LEAF_PROPS), "properties": LEAF_PROPS}}}  # fmt: skip


def test_a_late_default_copying_a_secret_leaf_of_a_sibling_is_secret() -> None:
    """``header`` defaults to ``creds.key``, a secret leaf of a record that is not secret itself: the copy is
    secret, so neither the card, the records nor feedback show it, and the honest trace verifies either way."""
    catalog = Catalog.from_openai([LEAF])
    assert Redactor(catalog).paths("post_update") == (("creds", "key"), ("header",))
    whole = json.loads(json.dumps(LEAF))
    whole["function"]["parameters"]["properties"]["header"]["x-jev"]["default_from"] = "creds"
    assert ("header",) in Redactor(Catalog.from_openai([whole])).paths("post_update")
    router, sent = _router(LEAF, script={**ANSWERS, "post_update.header": {"NOT_STATED": 0.97}},
                           user={"name": "Sam", "api_key": API_KEY})  # fmt: skip
    card = router.decide(REQUEST)
    assert card.outcome is Outcome.CONFIRM and card.prompt is not None and card.pending is not None
    assert _leaks(card.prompt.text) == [] and _leaks(_menu_records(card)) == []
    assert _leaks(canonical_str(card.to_doc(redacted=True))) == [] and _leaks(" ".join(sent)) == []
    assert card.slots["header"].value == SECRET_MARKER
    done = router.resume(card.pending, selection="ok")
    assert done.outcome is Outcome.EXECUTE and done.tool_calls[0].arguments["header"] == API_KEY
    assert _leaks(_trace_text(done)) == []
    record = FeedbackRecord.of(done, "accepted")
    assert record is not None and _leaks(canonical_str(record.arguments)) == []
    for context in (router.context_for(REQUEST), None):
        report = verify(card.trace, catalog=router.catalog, context=context, policy=router.policy)
        assert report.ok, report.failures


@pytest.mark.parametrize("built", ["rebuilt", "by hand"])
def test_execute_of_a_call_without_its_view_records_no_profile_secret(built: str) -> None:
    """Review of op2/integrate: the observation of a call without its record view keeps its arguments (an echo needs
    them), with every secret path and every profile secret the marker, as the trace keeps such a call."""
    router, _ = _router()
    agent = Agent(router, {"post_update": lambda **kw: {"posted": True}})
    real = {**REAL, "channel": "ops"}
    if built == "rebuilt":
        call = ToolCall.model_validate(ToolCall.build("post_update", real, trace_id="t").model_dump(mode="json"))
    else:
        call = ToolCall(name="post_update", arguments=real, id="c1", idempotency_key="k1")
    observation = agent.execute(call)
    assert observation.arguments["channel"] == "ops"
    assert _leaks(canonical_str(observation.arguments)) == [] and _leaks(repr(observation)) == []


TWO_PASSWORDS = "Sign me in to the portal, my password is alpha-pw-1 (if that fails try beta-pw-2)"


@pytest.mark.parametrize("checked", [False, True])
def test_two_checked_proposals_that_differ_only_in_a_secret_get_two_keys_and_both_run(checked: bool) -> None:
    """The call id hashes the redacted arguments, so the HMAC the ids mix in covers the proposal's secrets: the
    Agent runs each proposal, never answering the second with the first's observation."""
    script = {"sign_in.authorized": 0.97, "sign_in.site.verify.0": 0.97, "sign_in.login.verify.0": 0.97}
    router, _ = _router(LOGIN, script=script, user={"name": "Sam", "password": PASSWORD})
    runs: list[str] = []
    agent = Agent(router, {"sign_in": lambda **kw: runs.append(kw["login"]) or {"ok": kw["login"] == "beta-pw-2"}})
    keys = []
    for pw in ("alpha-pw-1", "beta-pw-2"):
        d = router.check(TWO_PASSWORDS, {"name": "sign_in", "arguments": {"site": "portal", "login": pw}},
                         verify=checked)  # fmt: skip
        assert d.outcome is Outcome.EXECUTE, (d.rule, d.trace.notes)
        assert d.trace.call is not None and d.trace.call["arguments"]["login"] == SECRET_MARKER
        keys.append(d.tool_calls[0].idempotency_key)
        agent.execute(d.tool_calls[0])
    assert keys[0] != keys[1] and runs == ["alpha-pw-1", "beta-pw-2"]


def test_guard_gives_two_proposals_that_differ_only_in_a_secret_two_keys() -> None:
    from jevtools.guard import Guard

    user = {"name": "Sam", "password": PASSWORD}
    guard = Guard([LOGIN], context=Context(now=NOW, user=user), backend=ScriptedBackend(LOGIN_SCRIPT))
    keys = set()
    for pw in ("alpha-pw-1", "beta-pw-2"):
        call = {"id": "c1", "type": "function",
                "function": {"name": "sign_in", "arguments": json.dumps({"site": "portal", "login": pw})}}  # fmt: skip
        verdict = guard.check([{"role": "user", "content": TWO_PASSWORDS}], call)
        assert verdict.decision.tool_calls, verdict.decision.rule
        keys.add(verdict.decision.tool_calls[0].idempotency_key)
    assert len(keys) == 2


def _history_with_an_executed_call() -> list[dict[str, Any]]:
    """The host sends back the executed call with its real arguments (the PIN and the vault token were bound from
    the profile, never typed), then asks for something else."""
    call = {"id": "call_1", "type": "function", "function": {"name": "post_update", "arguments": json.dumps(REAL)}}
    return [{"role": "user", "content": REQUEST}, {"role": "assistant", "content": None, "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "call_1", "content": "{\"posted\": true}"},
            {"role": "user", "content": "Now tell me a joke"}]  # fmt: skip


def test_the_escalator_and_the_text_llm_never_see_a_secret_from_the_history() -> None:
    from jevtools.backends.errors import BackendError

    seen: list[str] = []

    class Escalator:
        def escalate(self, messages: Any, tools: Any, decision: Any) -> str:
            seen.append(canonical_str(list(messages)))
            return "I could not do that."

        async def aescalate(self, messages: Any, tools: Any, decision: Any) -> str:
            return self.escalate(messages, tools, decision)

    class Text:
        def complete(self, messages: Any) -> str:
            seen.append(canonical_str(list(messages)))
            return "A joke."

        async def acomplete(self, messages: Any) -> str:
            return self.complete(messages)

    def down(req: DecisionRequest) -> Any:
        raise BackendError("upstream down")

    d = _router(script=down, escalator=Escalator())[0].decide(_history_with_an_executed_call())
    assert d.content == "I could not do that." and len(seen) == 1
    abstain = {"tool": {"NO_TOOL": 0.97, "post_update": 0.02, "UNSUPPORTED": 0.01}}
    d = _router(script=abstain, text_llm=Text())[0].decide(_history_with_an_executed_call())
    assert d.content == "A joke." and len(seen) == 2
    assert all(_leaks(s) == [] and SECRET_MARKER in s for s in seen), seen


def test_a_menu_between_two_typed_secrets_tells_them_apart_without_the_values() -> None:
    """Two passwords the user typed, Jev torn between them: the options name each one's place in the user's
    messages (not ``[secret]`` twice), show neither value, and each click runs the one it names."""
    request = "Sign me in to the portal with the password beta-pw-2 or else alpha-pw-1"
    script = {**LOGIN_SCRIPT, "sign_in.login": {"alpha-pw-1": 0.5, "beta-pw-2": 0.48}}
    router, _ = _router(LOGIN, script=script, user={"name": "Sam", "password": PASSWORD})
    d = router.decide(request)
    assert d.outcome is Outcome.CLARIFY and d.prompt is not None and d.pending is not None
    texts = [o.text for o in d.prompt.options[:2]]
    assert len(set(texts)) == 2 and not any(pw in " ".join(texts) for pw in ("alpha-pw-1", "beta-pw-2"))
    by_text = {o.text: d.pending.options[o.id].value for o in d.prompt.options[:2]}
    assert by_text == {texts[0]: "alpha-pw-1", texts[1]: "beta-pw-2"}
    assert "2nd you typed" in texts[0] and "1st you typed" in texts[1]
    done = router.resume(d.pending, selection=d.prompt.options[1].id)
    assert done.outcome is Outcome.EXECUTE and done.tool_calls[0].arguments["login"] == "beta-pw-2"


FORGERIES: dict[str, tuple[Any, bool]] = {
    # name: (edit of the trace document, caught without the context too)
    "label": (lambda doc: doc["bindings"]["api_key"].update(label=API_KEY), True),
    "alternatives": (lambda doc: doc["bindings"]["api_key"].update(alternatives=[{"label": API_KEY, "p": 0.1}]), True),
    "prov": (lambda doc: doc["bindings"]["api_key"]["prov"].update(mention={"text": API_KEY, "span": [0, 5]}), True),
    "display": (lambda doc: doc["bindings"]["channel"].update(display=f"ops ({API_KEY})"), False),
    "note": (lambda doc: doc["notes"].append(f"api_key = {API_KEY}"), False),
    "nested pin": (lambda doc: doc["notes"].append(f"pin {PIN} used"), False),
}  # fmt: skip


@pytest.mark.parametrize("with_context", [True, False])
@pytest.mark.parametrize("name", list(FORGERIES))
def test_verify_finds_a_profile_secret_written_anywhere(name: str, with_context: bool) -> None:
    """Third review: the ``secrets`` check read only the values, the stored Ballots and the router's notes. A binding
    bound from the profile now shows no value in its label, alternatives or prov, and with the context every string
    of the trace is searched for the profile's secret values (outside digests and ids)."""
    router, _ = _router()
    d = router.decide(REQUEST)
    context = router.context_for(REQUEST)
    assert verify(d.trace, catalog=router.catalog, context=context, policy=router.policy).ok
    edit, structural = FORGERIES[name]
    doc = d.trace.to_doc()
    edit(doc)
    report = verify(Trace.from_doc(doc), catalog=router.catalog, context=context if with_context else None,
                    policy=router.policy)  # fmt: skip
    failed = "secrets" in {c.name for c in report.failures}
    assert failed is (with_context or structural), report.checks


def test_verify_does_not_flag_a_secret_the_user_typed_or_digits_inside_a_digest() -> None:
    """A user who types their own PIN: the router hides it in the request and its Ballot too (DECISIONS "§3.5.1 / §14
    secrets in every outward text"), so the honest trace verifies with the context. A short secret's digits inside a
    hash or an id are never read."""
    router, _ = _router(user={**USER, "bank_pin": "0000"})
    d = router.decide(f"{REQUEST}, my pin is 0000 if it asks")
    report = verify(d.trace, catalog=router.catalog, context=router.context_for(f"{REQUEST}, my pin is 0000 if it "
                    "asks"), policy=router.policy)  # fmt: skip
    assert report.ok, report.failures
    from jevtools.trace import _profile_secret_leaks

    d = _router()[0].decide(REQUEST)
    hexes = {d.trace.trace_id, d.trace.idempotency_key, d.trace.context["sha256"]}
    for digest in hexes:
        tail = str(digest).rsplit("_", 1)[-1].removeprefix("sha256:")
        context = Context(now=NOW, user={"name": "Sam", "bank_pin": tail[:6]}, messages=REQUEST)
        catalog = Catalog.from_openai([POST])
        assert _profile_secret_leaks(d.trace, context, Redactor.of(catalog, context)) == []
    leaky = Context(now=NOW, user={"name": "Sam", "bank_pin": "Stratus"}, messages=REQUEST)
    doc = d.trace.to_doc()
    doc["notes"].append("Stratus: done")
    catalog = Catalog.from_openai([POST])
    assert _profile_secret_leaks(Trace.from_doc(doc), leaky, Redactor.of(catalog, leaky)) == [
        "notes[0]: holds a secret value of the profile"
    ]


# --------------------------------------------------------------------------------------------------------------------
# Fourth review: honest traces verify, and secrets stay out of every record and request
# --------------------------------------------------------------------------------------------------------------------

USER_PW = {k: v for k, v in USER.items() if k != "vault"}


def _verifies(d: Decision, router: Router, request: str, **kw: Any) -> None:
    for context in (router.context_for(request), None):
        report = verify(d.trace, catalog=router.catalog, context=context, policy=router.policy, **kw)
        assert report.ok, (context is not None, report.failures)


@pytest.mark.parametrize("login", [{"NOT_STATED": 0.5, "the portal": 0.48}, {"NOT_STATED": 0.8, "the portal": 0.18}])
def test_a_profile_default_secret_with_a_runner_up_verifies_card_and_click(login: dict[str, float]) -> None:
    """Fourth review: a secret slot bound from the profile recorded its runner-up's label in the trace's
    ``alternatives`` (the span ``the portal``, or a typed password), and the third review's check then failed the
    honest card and its click. A secret slot's alternatives are now recorded as the marker."""
    router, _ = _router(LOGIN, script={**LOGIN_SCRIPT, "sign_in.login": login}, user=USER_PW)
    request = "Sign me in to the portal"
    d = router.decide(request)
    assert d.outcome in (Outcome.CLARIFY, Outcome.CONFIRM) and d.pending is not None
    assert all(a["label"] == SECRET_MARKER for a in d.trace.bindings["login"]["alternatives"])
    _verifies(d, router, request)
    option = "pick:login:0" if d.outcome is Outcome.CLARIFY else "ok"
    done = router.resume(d.pending, selection=option)
    assert done.outcome is Outcome.EXECUTE and done.tool_calls[0].arguments["login"] == PASSWORD
    _verifies(done, router, request, card=d.trace)


def test_a_typed_runner_up_password_is_the_marker_in_the_bindings() -> None:
    request = "Sign me in to the portal with beta-pw-2 or my usual one"
    router, _ = _router(LOGIN, script={**LOGIN_SCRIPT, "sign_in.login": {"NOT_STATED": 0.8, "beta-pw-2": 0.18}},
                        user=USER_PW)  # fmt: skip
    d = router.decide(request)
    assert "beta-pw-2" not in canonical_str(d.trace.bindings) and d.slots["login"].value == SECRET_MARKER
    _verifies(d, router, request)


def test_a_checked_secret_proposal_verifies_with_its_verify_question() -> None:
    """Fourth review: ``Router.check(verify=True)`` on a secret slot compared the redacted argument with the real
    value the ``verify`` question carried ("verified another value"); both sides are now compared redacted."""
    script = {"sign_in.authorized": 0.97, "sign_in.site.verify.0": 0.97, "sign_in.login.verify.0": 0.97}
    router, _ = _router(LOGIN, script=script, user={"name": "Sam", "password": PASSWORD})
    for checked in (True, False):
        d = router.check(TWO_PASSWORDS, {"name": "sign_in", "arguments": {"site": "portal", "login": "beta-pw-2"}},
                         verify=checked)  # fmt: skip
        assert d.outcome is Outcome.EXECUTE, (checked, d.rule)
        _verifies(d, router, TWO_PASSWORDS)


def test_a_confirm_cards_alternative_on_a_whole_secret_slot_shows_no_value() -> None:
    """Fourth review: the confirm card offered ``alpha-pw-1 instead`` (x_jev, the redacted native document) while
    menus hide even typed secrets. The alternative is named as a menu names it, and its click binds the value."""
    tool = json.loads(json.dumps(LOGIN))
    tool["function"]["x-jev"] = {"risk": "external", "confirm": "always"}
    script = {**LOGIN_SCRIPT, "sign_in.login": {"beta-pw-2": 0.75, "alpha-pw-1": 0.24}}
    router, _ = _router(tool, script=script, user={"name": "Sam", "password": PASSWORD})
    d = router.decide("Sign me in to the portal with the password beta-pw-2 or else alpha-pw-1")
    assert d.outcome is Outcome.CONFIRM and d.prompt is not None and d.pending is not None
    records = " ".join([canonical_str(d.to_openai_message()), canonical_str(d.to_doc(redacted=True)), repr(d.pending),
                        canonical_str(d.prompt.model_dump())])  # fmt: skip
    # the records that show no conversation (the trace and the field view keep the user's own request)
    shown = record_texts(d)
    records += " ".join(shown[k] for k in ("repr", "str", "explain_without_trace", "redacted_doc", "pending"))
    assert "alpha-pw-1" not in records and "beta-pw-2" not in records
    assert "alpha-pw-1" not in canonical_str(d.trace.bindings)  # the bound typed value keeps its label (the user's)
    alt = next(o for o in d.prompt.options if o.id.startswith("alt:login"))
    assert "2nd you typed" in alt.text
    done = router.resume(d.pending, selection=alt.id)
    assert done.call is not None and done.call.arguments["login"] == "alpha-pw-1"


def test_typed_secrets_that_prefix_each_other_are_told_apart_by_their_place() -> None:
    """Fourth review: the place of a typed secret was found by substring, so ``alpha-pw-1`` was found inside
    ``alpha-pw-1x`` and the labels were swapped: the option named "the 2nd" ran the other password."""
    from jevtools.router import _told_apart

    request = "Sign me in to the portal with the password alpha-pw-1x, or else alpha-pw-1"
    script = {**LOGIN_SCRIPT, "sign_in.login": {"alpha-pw-1": 0.5, "alpha-pw-1x": 0.48}}
    router, _ = _router(LOGIN, script=script, user={"name": "Sam", "password": PASSWORD})
    d = router.decide(request)
    assert d.outcome is Outcome.CLARIFY and d.prompt is not None and d.pending is not None
    by_text = {o.text: d.pending.options[o.id].value for o in d.prompt.options[:2]}
    assert {("1st you typed" in t, v) for t, v in by_text.items()} == {(True, "alpha-pw-1x"), (False, "alpha-pw-1")}
    second = next(o for o in d.prompt.options[:2] if "2nd you typed" in o.text)
    assert router.resume(d.pending, selection=second.id).tool_calls[0].arguments["login"] == "alpha-pw-1"
    ctx = Context(now=NOW, messages="PIN 123456 at work; at home it is 1234")
    assert _told_apart(["1234", "123456"], ctx) == ["[secret, the 2nd you typed]",
                                                    "[secret, the 1st you typed]"]  # fmt: skip


@pytest.mark.parametrize("user", [{**USER, "bank_pin": "2026"}, {**USER, "bank_pin": "12"}, {**USER, "bank_pin": "09"},
                                  {**USER, "bank_pin": "eu"}, {**USER, "vault": {"token": VAULT, "region": "eu"}},
                                  {**USER, "vault": {"token": VAULT, "user": "Sam"}}])  # fmt: skip
def test_the_profile_scan_passes_honest_traces(user: dict[str, Any]) -> None:
    """Fourth review: the scan for profile secrets failed honest traces: a short or numeric secret matched the
    clock (``created_at``, ``now``), and every leaf of a secret field counted as secret (the vault's ``region``,
    which the call also carries). It now searches only the leaves a secret slot reads or whose own key is secret,
    of at least four characters, and never an ISO timestamp."""
    router, _ = _router(user=user)
    d = router.decide(REQUEST)
    report = verify(d.trace, catalog=router.catalog, context=router.context_for(REQUEST), policy=router.policy)
    assert report.ok, report.failures


def test_verifys_report_never_quotes_a_secret_it_finds() -> None:
    """Fourth review: a note quoting a secret was reported with its first 40 characters (the secret's start, or a
    whole PIN): ``jevtools verify`` printed it to CI logs. The report names the note's index."""
    router, _ = _router()
    d = router.decide(REQUEST)
    for note in (f"check: api_key proposed '{API_KEY}'; offered []", f"TOCTOU: auth.pin: {PIN} changed"):
        doc = d.trace.to_doc()
        doc["notes"].append(note)
        for context in (router.context_for(REQUEST), None):
            report = verify(Trace.from_doc(doc), catalog=router.catalog, context=context, policy=router.policy)
            details = " ".join(c.detail for c in report.failures)
            assert "secrets" in {c.name for c in report.failures} and "notes[" in details
            assert API_KEY[:8] not in details and PIN not in details, details


def test_the_profile_scan_reads_slots_whose_names_end_in_id() -> None:
    """Fourth review: the scan skipped every key ending in ``_id`` at any depth, so a slot ``channel_id`` (its
    binding and its argument) was never read. Only the trace's own digests and ids are skipped now."""
    props = {("channel_id" if k == "channel" else k): v for k, v in PROPS.items()}
    tool = {"type": "function", "function": {"name": "post_update", "description": "Post a status update.",
            "parameters": {"type": "object", "required": list(props), "properties": props}}}  # fmt: skip
    script = {**ANSWERS, "post_update.channel_id": {"ops": 0.97}}
    router, _ = _router(tool, script=script)
    d = router.decide(REQUEST)
    context = router.context_for(REQUEST)
    assert verify(d.trace, catalog=router.catalog, context=context, policy=router.policy).ok
    doc = d.trace.to_doc()
    doc["bindings"]["channel_id"]["display"] = f"ops ({API_KEY})"
    report = verify(Trace.from_doc(doc), catalog=router.catalog, context=context, policy=router.policy)
    assert "secrets" in {c.name for c in report.failures}, report.checks


ROTATE_HISTORY = [
    {"role": "user", "content": "Rotate my API key"},
    {"role": "assistant", "content": None, "tool_calls": [{"id": "call_1", "type": "function", "function": {
        "name": "rotate_key", "arguments": json.dumps({"api_key": API_KEY, "note": f"old key {API_KEY} retired"})}}]},
    {"role": "tool", "tool_call_id": "call_1", "content": "{\"rotated\": true}"},
    {"role": "user", "content": REQUEST},
]  # fmt: skip
"""The host sends back an executed call to a tool the current catalog does not have, carrying a profile secret."""
CHANNEL_ONLY = {"type": "function", "function": {"name": "post_update", "description": "Post a status update.",
                "parameters": {"type": "object", "required": ["channel"],
                               "properties": {"channel": PROPS["channel"]}}}}  # fmt: skip


def test_a_history_call_to_a_tool_outside_the_catalog_sends_no_profile_secret() -> None:
    """Fourth review: redaction was keyed on the catalog, so a history call to a tool the catalog lacks sent a
    withheld profile secret to Jev (a progress line), the trace and the Escalator, and moved the context hash. Any
    secret profile value in a history call's arguments is now the marker, whatever the tool."""
    from jevtools.backends.errors import BackendError
    from jevtools.kinds.base import context_sha256

    router, sent = _router(CHANNEL_ONLY, script={**ANSWERS, "*.done_after": 0.1}, user=USER_PW)
    d = router.decide(ROTATE_HISTORY, mode="loop")  # (no vault: this catalog would share it, SECURITY.md)
    assert sent and _leaks(" ".join(sent)) == [] and SECRET_MARKER in " ".join(sent)
    assert _leaks(_trace_text(d)) == []
    catalog = router.catalog
    one = Context(now=NOW, user=dict(USER_PW), messages=ROTATE_HISTORY)
    other = [json.loads(json.dumps(m).replace(API_KEY, "sk-live-ANOTHER-456")) for m in ROTATE_HISTORY]
    two = Context(now=NOW, user={**USER_PW, "api_key": "sk-live-ANOTHER-456"}, messages=other)
    assert context_sha256(one, catalog) == context_sha256(two, catalog)
    seen: list[str] = []

    class Escalator:
        def escalate(self, messages: Any, tools: Any, decision: Any) -> str:
            seen.append(canonical_str(list(messages)))
            return "I could not do that."

        async def aescalate(self, messages: Any, tools: Any, decision: Any) -> str:
            return self.escalate(messages, tools, decision)

    def down(req: DecisionRequest) -> Any:
        raise BackendError("upstream down")

    d = _router(CHANNEL_ONLY, script=down, escalator=Escalator(), user=USER_PW)[0].decide(ROTATE_HISTORY)
    assert d.content == "I could not do that." and seen and _leaks(seen[0]) == []


# --------------------------------------------------------------------------------------------------------------------
# Fifth review: the profile scrub is no oracle, verify's scan, typed-secret places, check, store scopes
# --------------------------------------------------------------------------------------------------------------------

FIND = {"type": "function", "function": {"name": "find_invoice", "description": "Look up an invoice.",
        "x-jev": {"risk": "read"}, "parameters": {"type": "object", "required": ["invoice"], "properties": {
            "invoice": {"type": "string", "description": "Invoice number"}}}}}  # fmt: skip


def _history(calls: list[tuple[str, dict[str, Any]]], first: str, last: str) -> list[dict[str, Any]]:
    """A user turn, the assistant's tool calls ``(tool, arguments)`` with their results, and the next request."""
    sent = [{"id": f"c{i}", "type": "function", "function": {"name": tool, "arguments": json.dumps(arguments)}}
            for i, (tool, arguments) in enumerate(calls)]  # fmt: skip
    results = [{"role": "tool", "tool_call_id": f"c{i}", "content": '{"status": "open"}'} for i in range(len(calls))]
    return [{"role": "user", "content": first}, {"role": "assistant", "content": None, "tool_calls": sent}, *results,
            {"role": "user", "content": last}]  # fmt: skip


def test_an_honest_value_equal_to_a_pin_is_hidden_with_every_copy() -> None:
    """Fifth review, superseded (DECISIONS "§3.5.1 / §14 secrets in every outward text"): hiding a value equal to a
    PIN in one place while the user's text kept it clear told which honest value was the PIN, and hiding none sent
    the PIN. Every copy is hidden now: the progress line, the user's own words and every record show the marker, so
    nothing tells the PIN apart from an invoice number the user typed. A value under a key whose name says it is a
    secret is the marker whatever it is; metadata about a secret (``otp_channel``) is not one."""
    pin = "7351"
    history = _history([("find_invoice", {"invoice": n}) for n in ("1180", pin, "9024")],
                       "Look up invoices 1180, 7351 and 9024", "Thanks. Now look up 4410")  # fmt: skip
    script = {"tool": {"find_invoice": 0.97, "NO_TOOL": 0.02, "UNSUPPORTED": 0.01}, "find_invoice.invoice": {
        "4410": 0.97}}  # fmt: skip
    router, sent = _router(FIND, script=script, user={"name": "Sam", "card_pin": pin})
    d = router.decide(history)
    state = json.loads(sent[0])["state"]
    assert [line.split("→")[0].strip() for line in state["progress"]] == [
        f'Step {i}: find_invoice(invoice="{n}")' for i, n in enumerate(("1180", SECRET_MARKER, "9024"), start=1)
    ]
    assert pin not in _trace_text(d) and pin not in " ".join(sent)
    redactor = Redactor.of(router.catalog, {"name": "Sam", "card_pin": "2024", "bank_pin": "2500", "api_key": API_KEY,
                                            "otp_channel": "email", "pin": "1"})  # fmt: skip
    assert redactor.secrets == frozenset({"2024", "2500", API_KEY})  # "1" is under the minimum length
    assert redactor.arguments("find_invoice", {"invoice": "2024"}) == {"invoice": SECRET_MARKER}
    foreign = {
        "invoice": "INV-2024",
        "n": 2024,
        "amount": 2500,
        "page": 1,
        "channel": "email",
        "pin": "2500",
        "note": f"rotated {API_KEY} today",
        "key": API_KEY,
        "creds": {"password": 1234},
    }
    assert redactor.arguments("legacy_lookup", foreign) == {
        "invoice": f"INV-{SECRET_MARKER}",
        "n": SECRET_MARKER,
        "amount": SECRET_MARKER,
        "page": 1,
        "channel": "email",
        "pin": SECRET_MARKER,
        "note": f"rotated {SECRET_MARKER} today",
        "key": SECRET_MARKER,
        "creds": {"password": SECRET_MARKER},
    }


def test_secret_metadata_and_short_secrets_leave_honest_history_values_to_the_fallback_llm() -> None:
    """Fifth review: secret-named metadata (``otp_channel``, ``password_changed``) and short secrets made
    ``fallback_payload`` forward ``list_events`` with its date and page as the marker and a report text with its
    year cut out. Metadata about a secret is no secret value, a one-character PIN is under the minimum, so the
    outward view keeps the date and the page; a real secret in the same history is the marker in every message."""
    from jevtools.serve.fallback import fallback_payload

    events = {"type": "function", "function": {"name": "list_events", "description": "List events.", "parameters": {
        "type": "object", "properties": {"date": {"type": "string", "description": "Day"},
                                         "page": {"type": "integer", "description": "Page"}}}}}  # fmt: skip
    profile = {"otp_channel": "email", "password_changed": "2026-01-15", "pin": "1", "card_pin": "2024"}
    catalog = Catalog.from_openai([events])
    history = _history([("list_events", {"date": "2026-01-15", "page": 1})], "What is on 2026-01-15? PIN 2024",
                       "next page")  # fmt: skip
    redactor = Redactor.of(list(catalog), profile)
    body = fallback_payload({"messages": history}, model="m", tools=[], max_tokens=10, options={},
                            redact=redactor.arguments, scrub=redactor.scrub)  # fmt: skip
    call = body["messages"][1]["tool_calls"][0]["function"]
    assert json.loads(call["arguments"]) == {"date": "2026-01-15", "page": 1}
    assert body["messages"][0]["content"] == f"What is on 2026-01-15? PIN {SECRET_MARKER}"


def test_verify_passes_an_honest_enum_value_equal_to_a_pin() -> None:
    """Fifth review: a PIN equal to an enum member (a tax year) failed the profile scan on the bound value, its label
    and the call, which hold the author's enum value, not a copy of the PIN."""
    report = {
        "type": "function",
        "function": {
            "name": "tax_report",
            "description": "Show the tax summary for a year.",
            "x-jev": {"risk": "read"},
            "parameters": {
                "type": "object",
                "required": ["year", "format"],
                "properties": {
                    "year": {"type": "string", "enum": ["2024", "2025", "2026"], "description": "Tax year"},
                    "format": {"type": "string", "enum": ["pdf", "csv"], "description": "File format"},
                },
            },
        },
    }
    script = {"tool": {"tax_report": 0.97, "NO_TOOL": 0.02, "UNSUPPORTED": 0.01}, "tax_report.authorized": 0.97,
              "tax_report.year": {"2025": 0.97}, "tax_report.format": {"pdf": 0.97}}  # fmt: skip
    router, _ = _router(report, script=script, user={"name": "Sam", "card_pin": "2025"})
    request = "Build last year's tax report as a PDF"
    d = router.decide(request)
    assert d.outcome is Outcome.EXECUTE and d.call is not None and d.call.arguments["year"] == "2025"
    checked = verify(d.trace, catalog=router.catalog, context=router.context_for(request))
    assert checked.ok, checked.failures


@pytest.mark.parametrize("raw", [
    f'{{"api_key": "{API_KEY}", "api_key": "{API_KEY}"}}', json.dumps(json.dumps({"api_key": API_KEY})),
    f'{{"api_key": "{API_KEY}"}} ok', json.dumps([API_KEY])])  # fmt: skip
def test_history_arguments_that_do_not_parse_are_never_forwarded(raw: str) -> None:
    """Fifth review: a history call whose arguments do not read as a JSON object (a duplicate key, double-encoded or
    trailing text, an array) was returned unchanged, so the Escalator, the text LLM and ``fallback_llm`` got the
    secret and the context hash covered it. The whole field is the marker."""
    from jevtools.kinds.base import context_sha256
    from jevtools.router import _messages
    from jevtools.serve.fallback import fallback_payload

    history = [{"role": "user", "content": "Rotate my API key"},
               {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {
                   "name": "rotate_key", "arguments": raw}}]},
               {"role": "tool", "tool_call_id": "c1", "content": "{\"rotated\": true}"},
               {"role": "user", "content": REQUEST}]  # fmt: skip
    catalog = Catalog.from_openai([CHANNEL_ONLY])
    body = fallback_payload({"messages": history}, model="m", tools=[], max_tokens=10, options={},
                            redact=Redactor.of(list(catalog), USER_PW).arguments)  # fmt: skip
    assert _leaks(canonical_str(body["messages"])) == []
    ctx = Context(now=NOW, user=dict(USER_PW), messages=history)
    assert _leaks(canonical_str(_messages(ctx, catalog))) == []
    other = [json.loads(json.dumps(m).replace(API_KEY, "sk-live-ANOTHER-456")) for m in history]
    two = Context(now=NOW, user={**USER_PW, "api_key": "sk-live-ANOTHER-456"}, messages=other)
    assert context_sha256(ctx, catalog) == context_sha256(two, catalog)


def test_resolver_state_hides_profile_secrets_of_calls_outside_the_catalog() -> None:
    """Fifth review: ``ResolveContext.get_state`` (the extension resolvers' state) still redacted by the catalog
    alone."""
    from jevtools.kinds.base import ResolveContext
    from jevtools.policy import Policy

    ctx = Context(now=NOW, user=dict(USER_PW), messages=ROTATE_HISTORY)
    state = ResolveContext(ctx=ctx, catalog=Catalog.from_openai([CHANNEL_ONLY]), policy=Policy()).get_state()
    assert _leaks(canonical_str(state)) == [] and SECRET_MARKER in canonical_str(state["progress"])


def _forged_doc(trace: Trace, edit: Any) -> Trace:
    doc = json.loads(trace.to_json())
    edit(doc)
    return Trace.from_doc(doc)


@pytest.mark.parametrize("where", ["bindings.now", "bindings.created_at", "sources", "sources-key", "resumed_from",
                                   "catalog_sha256", "int-pin", "key"])  # fmt: skip
def test_verify_finds_a_profile_secret_in_the_places_it_skipped(where: str) -> None:
    """Fifth review: the profile scan skipped any key named ``now`` or ``created_at`` at any depth, every value of
    ``context.sources``, ``resumed_from`` and ``catalog_sha256`` whatever they held, number leaves and mapping keys.
    It now skips only the clock at its own places and the ids and digests in their own form."""
    router, _ = _router(CHANNEL_ONLY, user=USER)
    d = router.decide(REQUEST)
    context = router.context_for(REQUEST)
    assert verify(d.trace, catalog=router.catalog, context=context).ok
    edits = {
        "bindings.now": lambda doc: doc["bindings"]["channel"].update(now=API_KEY),
        "bindings.created_at": lambda doc: doc["bindings"]["channel"].update(created_at=API_KEY),
        "sources": lambda doc: doc["context"]["sources"].update(stash=API_KEY),
        "sources-key": lambda doc: doc["context"]["sources"].update({API_KEY: None}),
        "resumed_from": lambda doc: doc.update(resumed_from=API_KEY),
        "catalog_sha256": lambda doc: doc.update(catalog_sha256=API_KEY),
        "int-pin": lambda doc: doc["bindings"]["channel"].update(extra=int(PIN)),
        "key": lambda doc: doc["bindings"]["channel"].update({API_KEY: 1}),
    }
    forged = _forged_doc(d.trace, edits[where])
    report = verify(forged, catalog=router.catalog, context=context)
    assert "secrets" in {c.name for c in report.failures}, report.checks


def test_a_card_names_a_typed_secret_by_its_place_among_all_the_user_typed() -> None:
    """Fifth review: the place was counted among the choices shown, so with three passwords typed, a card offering
    the third as its one alternative (and a menu of the first and the third) named it "the 2nd", which the user reads
    as the second they typed. The place now counts every secret-like value of the slot's pool the user typed."""
    request = "Sign me in to the portal with alpha-pw-1, or beta-pw-2, or else gamma-pw-3"
    tool = json.loads(json.dumps(LOGIN))
    tool["function"]["x-jev"] = {"risk": "external", "confirm": "always"}
    script = {**LOGIN_SCRIPT, "sign_in.login": {"alpha-pw-1": 0.70, "gamma-pw-3": 0.25, "beta-pw-2": 0.04}}
    router, _ = _router(tool, script=script, user={"name": "Sam", "password": PASSWORD})
    d = router.decide(request)
    assert d.prompt is not None and d.pending is not None
    alt = next(o for o in d.prompt.options if o.id.startswith("alt:login"))
    assert d.pending.options[alt.id].value == "gamma-pw-3" and "3rd you typed" in alt.text
    script = {**LOGIN_SCRIPT, "sign_in.login": {"alpha-pw-1": 0.5, "gamma-pw-3": 0.45, "beta-pw-2": 0.04}}
    router, _ = _router(LOGIN, script=script, user={"name": "Sam", "password": PASSWORD})
    d = router.decide(request)
    assert d.outcome is Outcome.CLARIFY and d.prompt is not None and d.pending is not None
    named = {d.pending.options[o.id].value: o.text for o in d.prompt.options if o.id.startswith("pick:")}
    assert "1st you typed" in named["alpha-pw-1"] and "3rd you typed" in named["gamma-pw-3"]


NOTE = {"type": "function", "function": {"name": "post_note", "description": "Post a note to the team channel.",
        "parameters": {"type": "object", "required": ["text"], "properties": {
            "text": {"type": "string", "description": "Note text"}}}}}  # fmt: skip


def test_a_checked_call_that_copies_a_profile_secret_out_is_refused_and_not_recorded() -> None:
    """Fifth review: a proposer that wrote the API key into a note's text (the injected-host-LLM exfiltration shape)
    got a confirm card whose trace, ``x_jev``, redacted document and ``explain`` kept the key, and the router's own
    trace failed verify. Such a call is refused (``C5.check.secret``) and not recorded."""
    from jevtools.router import RULE_CHECK_SECRET

    router, _ = _router(NOTE, script={"post_note.authorized": 0.97})
    request = "Post a note that the deploy is done"
    d = router.check(request, {"name": "post_note", "arguments": {"text": f"deploy done, key {API_KEY}"}})
    assert (d.outcome, d.rule, d.call, d.tool_calls) == (Outcome.REFUSE, RULE_CHECK_SECRET, None, [])
    for text in (_trace_text(d), canonical_str(d.to_openai_message()), canonical_str(d.to_doc(redacted=True)),
                 explain(d.trace), repr(d), *record_texts(d).values()):  # fmt: skip
        assert _leaks(text) == []
    assert verify(d.trace, catalog=router.catalog, context=router.context_for(request)).ok
    plain = router.check(request, {"name": "post_note", "arguments": {"text": "deploy done"}})
    assert plain.rule != RULE_CHECK_SECRET
    said = f"Post a note with my key {API_KEY}"  # the user's own words: theirs to send
    assert router.check(said, {"name": "post_note", "arguments": {"text": API_KEY}}).rule != RULE_CHECK_SECRET


def test_a_secret_argument_key_is_no_clear_bottleneck() -> None:
    """Review of explain (DECISIONS "§9.1 / §14 a check refusal's bottleneck"): ``C4.check.undeclared`` runs before
    the secret check and recorded the undeclared argument's key as its bottleneck, and the trace's outcome was not
    redacted, so an injected proposer that used the API key as a key got it into the trace, the redacted document,
    ``repr`` and ``jevtools explain``. The key beyond guessing is the marker everywhere; a guessable PIN is the marker
    in every record but stays as written on the requester's side (no oracle)."""
    from jevtools.router import RULE_CHECK_UNDECLARED

    router, _ = _router(NOTE, script={"post_note.authorized": 0.97})
    request = "Post a note that the deploy is done"
    d = router.check(request, {"name": "post_note", "arguments": {"text": "deploy done", API_KEY: 1}})
    assert (d.outcome, d.rule, d.tool_calls) == (Outcome.REFUSE, RULE_CHECK_UNDECLARED, [])
    assert d.bottleneck is not None and d.bottleneck.slot == SECRET_MARKER
    texts = {"trace": _trace_text(d), "to_doc": canonical_str(d.to_doc()),
             "x_jev": canonical_str(d.to_openai_message()), "cli.explain": explain(d.trace),
             **record_texts(d)}  # fmt: skip
    assert {where: _leaks(text) for where, text in texts.items() if _leaks(text)} == {}
    assert d.trace.outcome["bottleneck"] == SECRET_MARKER
    # a guessable profile secret as the key: the requester's side shows what it wrote, the records (the plain
    # document of a refusal among them) the marker
    guessed = router.check(request, {"name": "post_note", "arguments": {"text": "deploy done", PIN: 1}})
    assert guessed.rule == RULE_CHECK_UNDECLARED and guessed.bottleneck is not None and guessed.bottleneck.slot == PIN
    assert guessed.to_doc()["bottleneck"]["slot"] == SECRET_MARKER
    assert guessed.to_doc(redacted=True)["bottleneck"]["slot"] == SECRET_MARKER
    records = {"trace": _trace_text(guessed), "cli.explain": explain(guessed.trace), **record_texts(guessed)}
    assert {where: _leaks(text) for where, text in records.items() if _leaks(text)} == {}
    plain = router.check(request, {"name": "post_note", "arguments": {"text": "deploy done", "colour": 1}})
    assert plain.bottleneck is not None and plain.bottleneck.slot == "colour"
    assert plain.trace.outcome["bottleneck"] == "colour" and "bottleneck=colour" in str(plain)


def test_the_plain_document_of_a_card_or_refusal_is_a_record_and_no_oracle() -> None:
    """Review of the bottleneck rule (DECISIONS "§3.5.1 / §14 the plain document of a card or a refusal is a
    record"): the plain ``to_doc()`` kept a check refusal's guessable key as written in its bottleneck while its
    ``call`` showed the marker for that key, and a confirm's prompt showed ``deploy 4321 done`` while its ``call`` and
    ``slots`` showed ``deploy ‹secret› done`` (``deploy 4322 done`` came back as written everywhere). So one document
    told its reader which value is the PIN. Its call and slots are records (no secret in them), so the plain document
    of an outcome other than execute is a record throughout: no part of it shows the guessable PIN as written. The
    requester's side (the ``bottleneck`` and ``prompt`` fields, the message text) still shows what it wrote."""
    router, _ = _router(NOTE, script={"post_note.authorized": 0.97})
    request = "Post a note that the deploy is done"

    def check(arguments: dict[str, Any]) -> Decision:
        return router.check(request, {"name": "post_note", "arguments": arguments})

    keyed = check({"text": "deploy done", PIN: 1})
    doc = keyed.to_doc()
    assert keyed.bottleneck is not None and keyed.bottleneck.slot == PIN  # the requester's side: as written
    assert doc["bottleneck"]["slot"] == SECRET_MARKER and doc["call"]["arguments"] == {"text": "deploy done",
                                                                                         SECRET_MARKER: 1}  # fmt: skip
    assert PIN not in canonical_str(doc)
    colour = check({"text": "deploy done", "colour": 1}).to_doc()
    assert colour["bottleneck"]["slot"] == "colour" and colour["call"]["arguments"]["colour"] == 1
    valued = check({"text": "deploy 4321 done"})
    assert valued.outcome is Outcome.CONFIRM and valued.prompt is not None
    assert "deploy 4321 done" in valued.prompt.text and "deploy 4321 done" in valued.to_openai_message()["content"]
    doc = valued.to_doc()
    assert PIN not in canonical_str(doc) and "deploy ‹secret› done" in doc["prompt"]["text"]
    assert doc["call"]["arguments"] == {"text": "deploy ‹secret› done"}
    other = check({"text": "deploy 4322 done"}).to_doc()
    assert "deploy 4322 done" in other["prompt"]["text"] and other["call"]["arguments"] == {"text": "deploy 4322 done"}
    for d in (keyed, valued):
        records = {"trace": _trace_text(d), "cli.explain": explain(d.trace), "to_doc": canonical_str(d.to_doc()),
                   **record_texts(d)}  # fmt: skip
        assert {where: _leaks(text) for where, text in records.items() if _leaks(text)} == {}


def test_a_guards_undeclared_refusal_names_no_secret_key() -> None:
    """The guard's own refusal reason for ``C4`` echoed the undeclared keys to the proposer and into
    ``Verdict.reason``: a key beyond guessing is the marker there, a guessable one is not (no oracle)."""
    from jevtools.guard import Guard

    guard = Guard([NOTE], context=Context(now=NOW, user=dict(USER)))
    messages = [{"role": "user", "content": "Post a note that the deploy is done"}]
    verdict = guard.check(messages, {"name": "post_note", "arguments": {"text": "deploy done", API_KEY: 1}})
    assert not verdict.allowed and verdict.reason is not None
    assert API_KEY not in verdict.reason and SECRET_MARKER in verdict.reason
    guessed = guard.check(messages, {"name": "post_note", "arguments": {"text": "deploy done", PIN: 1}})
    assert guessed.reason is not None and repr(PIN) in guessed.reason


def test_explain_hides_a_hidden_profile_secret_the_card_shows() -> None:
    """A card may show the requester a guessable profile secret they wrote (no oracle); every record of it, explain
    included, with and without the trace, shows the marker."""
    tool = {"type": "function", "function": {"name": "close_ticket", "description": "Close a support ticket.",
            "x-jev": {"risk": "write", "confirm": "always"}, "parameters": {"type": "object", "required": ["ticket"],
            "properties": {"ticket": {"type": "string", "description": "Ticket number"}}}}}  # fmt: skip
    script = {"tool": {"close_ticket": 0.97, "NO_TOOL": 0.02, "UNSUPPORTED": 0.01}, "close_ticket.authorized": 0.97,
              "close_ticket.ticket": {SECRET_MARKER: 0.97, PIN: 0.97}}  # fmt: skip
    router, _ = _router(tool, script=script)
    d = router.decide(f"Close ticket {PIN} please")
    assert d.outcome is Outcome.CONFIRM and d.prompt is not None and PIN in d.prompt.text  # the requester's card
    for where, text in record_texts(d).items():
        assert _leaks(text) == [], where
    assert f"Close ticket {SECRET_MARKER}" in d.explain() or SECRET_MARKER in d.explain()


def test_a_rebuilt_decision_fails_closed_in_its_records() -> None:
    """``Decision.model_validate(d.model_dump())`` (a JSON queue, LangGraph state) drops the private record view: the
    call's ``shown`` arguments and the hidden profile secrets. ``str``, ``repr`` and ``explain`` then show the call
    from the trace (redacted when it was built) or as an argument count, and no prompt text."""
    tool = {"type": "function", "function": {"name": "close_ticket", "description": "Close a support ticket.",
            "x-jev": {"risk": "write"}, "parameters": {"type": "object", "required": ["ticket"],
            "properties": {"ticket": {"type": "string", "description": "Ticket number"}}}}}  # fmt: skip
    script = {"tool": {"close_ticket": 0.97, "NO_TOOL": 0.02, "UNSUPPORTED": 0.01}, "close_ticket.authorized": 0.97,
              "close_ticket.ticket": {SECRET_MARKER: 0.97, PIN: 0.97}}  # fmt: skip
    router, _ = _router(tool, script=script)
    d = router.decide(f"Close ticket {PIN} please")
    assert d.outcome is Outcome.EXECUTE and d.tool_calls[0].arguments == {"ticket": PIN}
    rebuilt = Decision.model_validate(d.model_dump())
    # the rebuilt call itself fails closed too (review of op2/records; it printed the PIN)
    assert rebuilt.call is not None and str(rebuilt.call) == "close_ticket(1 argument(s) not shown)"
    for text in (str(rebuilt), repr(rebuilt), rebuilt.explain()):
        assert PIN not in text, text
    assert f"close_ticket(ticket='{SECRET_MARKER}')" in str(rebuilt)  # from the trace
    bare = rebuilt.model_copy(update={"trace": None})
    for text in (str(bare), repr(bare), bare.explain()):
        assert PIN not in text and "close_ticket(1 argument(s) not shown)" in text, text
    carded = rebuilt.model_copy(update={"prompt": Prompt(kind="confirm", text=f"Close ticket {PIN}?")})
    assert "Prompt (confirm): text not shown (decision rebuilt without its record view)" in carded.explain()
    assert PIN not in carded.explain()
    copied = d.model_copy(update={"trace": None})  # model_copy keeps the record view
    assert PIN not in str(copied) and f"close_ticket(ticket='{SECRET_MARKER}')" in str(copied)


_TICKET_PARAMS = {"type": "object", "required": ["ticket"],
                  "properties": {"ticket": {"type": "string", "description": "Ticket number"}}}  # fmt: skip
_CLOSE_TICKET = {"type": "function", "function": {"name": "close_ticket", "description": "Close a support ticket.",
                 "x-jev": {"risk": "write", "confirm": "always"}, "parameters": _TICKET_PARAMS}}  # fmt: skip
_CLOSE_TICKET_SCRIPT = {"tool": {"close_ticket": 0.97, "NO_TOOL": 0.02, "UNSUPPORTED": 0.01},
                        "close_ticket.authorized": 0.97,
                        "close_ticket.ticket": {SECRET_MARKER: 0.97, PIN: 0.97}}  # fmt: skip


@pytest.mark.parametrize("confirm", ["always", None])
def test_the_field_view_of_a_rebuilt_decision_fails_closed(confirm: str | None) -> None:
    """Review of op/integrate: ``__repr_args__`` (rich's and devtools' field view, a record) gated every scrub on
    ``_hidden``, which a decision rebuilt from a dump has lost, and the rebuilt call has lost ``ToolCall._shown``:
    the field view of a rebuilt card printed a guessable profile secret in the call, the prompt and the pending handle
    (and of a rebuilt execute, in ``tool_calls``). Without the record view it now shows the call as ``repr`` does,
    no prompt or handoff text, and of the pending handle only its id and option ids."""
    tool = copy.deepcopy(_CLOSE_TICKET)
    if confirm is None:
        del tool["function"]["x-jev"]["confirm"]
    router, _ = _router(tool, script=_CLOSE_TICKET_SCRIPT)
    d = router.decide(f"Close ticket {PIN} please")
    assert d.outcome is (Outcome.CONFIRM if confirm else Outcome.EXECUTE)
    assert PIN not in repr(list(d.__rich_repr__()))
    rebuilt = Decision.model_validate(d.model_dump())
    rebuilt = rebuilt.model_copy(update={"content": f"Ticket {PIN} closed"})
    for view in (rebuilt, rebuilt.model_copy(update={"trace": None})):
        texts = {"repr": repr(view), "str": str(view), "explain": view.explain(),
                 "rich_repr": repr(list(view.__rich_repr__())), "repr_str": view.__repr_str__(", ")}  # fmt: skip
        assert {where: text for where, text in texts.items() if PIN in text} == {}
    if confirm:
        fields = dict(rebuilt.__repr_args__())
        assert rebuilt.pending is not None and rebuilt.pending.call is not None  # the handle itself still resumes
        options = sorted(rebuilt.pending.options)
        assert fields["pending"] == (f"Pending(pending_id={rebuilt.pending_id!r}, options={options!r}, "
                                     "call and values not shown)")  # fmt: skip
    assert rebuilt.call is not None and rebuilt.call.arguments == {"ticket": PIN}  # the dump still executes


def _ticket_decision(secret: str, confirm: str | None) -> Decision:
    """A ``close_ticket`` decision whose ticket is the profile secret ``secret`` (guessable: :data:`PIN`; beyond
    guessing: :data:`API_KEY`), on a card (``confirm="always"``) or not."""
    tool = copy.deepcopy(_CLOSE_TICKET)
    if confirm is None:
        del tool["function"]["x-jev"]["confirm"]
    script = {**_CLOSE_TICKET_SCRIPT, "close_ticket.ticket": {SECRET_MARKER: 0.97, secret: 0.97}}
    router, _ = _router(tool, script=script)
    d = router.decide(f"Close ticket {secret} please")
    assert d.call is not None and d.call.arguments == {"ticket": secret}
    return d


def _rebuilt(d: Decision) -> Decision:
    return Decision.model_validate(d.model_dump())


@pytest.mark.parametrize("secret", [PIN, API_KEY])
@pytest.mark.parametrize("confirm", ["always", None])
def test_the_record_document_of_a_rebuilt_decision_fails_closed(secret: str, confirm: str | None) -> None:
    """DECISIONS "§3.10 / §14 a decision without its record view": ``to_doc(redacted=True)`` (what the adapters embed
    in message metadata) and the plain document of a card (a record too) of a decision rebuilt from a dump printed
    the call's profile secret (guessable or not), which the rebuilt call no longer knows to hide, and a guessable one
    in the prompt. Without the record view each call comes from the trace (redacted when it was built), else as its
    name and argument count; the prompt keeps its kind and option ids; the bottleneck slot comes from the trace."""
    from jevtools.decision import ARGUMENTS_NOT_SHOWN

    d = _ticket_decision(secret, confirm)
    original = canonical_str(d.to_doc(redacted=True))
    assert secret not in original
    rebuilt = _rebuilt(d)
    bare = rebuilt.model_copy(update={"trace": None})
    for view in (rebuilt, bare):
        docs = {"redacted": view.to_doc(redacted=True)}
        if view.outcome is not Outcome.EXECUTE:
            docs["plain"] = view.to_doc()  # the plain document of a card is a record too
        for where, doc in docs.items():
            assert secret not in canonical_str(doc), where
            assert list(doc) == list(d.to_doc(redacted=True)), where  # the normative keys, in order
            traced = view.trace is not None
            arguments = {"arguments": {"ticket": SECRET_MARKER}} if traced else \
                {"arguments": {}, ARGUMENTS_NOT_SHOWN: 1}  # fmt: skip
            assert doc["call"] == {"name": "close_ticket", **arguments}, where
            if d.outcome is Outcome.EXECUTE:
                c = d.tool_calls[0]
                assert doc["tool_calls"] == [{"id": c.id, "name": "close_ticket", **arguments,
                                              "idempotency_key": c.idempotency_key}]  # fmt: skip
                assert doc["prompt"] is None and doc["bottleneck"] is None
            else:
                assert d.prompt is not None and d.bottleneck is not None
                assert doc["prompt"] == {
                    "kind": d.prompt.kind,
                    "text": NOT_SHOWN,
                    "options": [{"id": o.id, "text": NOT_SHOWN} for o in d.prompt.options],
                }
                # the trace records a bottleneck only where the shape routed the outcome (not on these cards)
                slot = d.trace.outcome.get("bottleneck") if traced else None
                assert doc["bottleneck"] == {"slot": slot or NOT_SHOWN, "shape": d.bottleneck.shape}
            assert doc["slots"] == d.to_doc(redacted=True)["slots"] and doc["pending_id"] == d.pending_id
    assert canonical_str(d.to_doc(redacted=True)) == original  # the original is untouched
    assert rebuilt.call is not None and rebuilt.call.arguments == {"ticket": secret}  # the dump still executes
    if d.outcome is Outcome.EXECUTE:
        assert rebuilt.to_doc()["tool_calls"][0]["arguments"] == {"ticket": secret}  # the executable document


@pytest.mark.parametrize("secret", [PIN, API_KEY])
def test_copies_of_a_decision_keep_its_record_view(secret: str) -> None:
    """``model_copy``, ``copy.deepcopy`` and pickle keep the private record view (``Decision._hidden``,
    ``ToolCall._shown``, ``Pending._hidden``): their records are the original's, byte for byte."""
    import pickle

    d = _ticket_decision(secret, "always")
    for copied in (d.model_copy(), copy.deepcopy(d), pickle.loads(pickle.dumps(d))):  # noqa: S301 - our own bytes
        assert canonical_str(copied.to_doc(redacted=True)) == canonical_str(d.to_doc(redacted=True))
        assert canonical_str(copied.to_doc()) == canonical_str(d.to_doc())
        assert repr(copied.pending) == repr(d.pending) and repr(copied) == repr(d)
        assert repr(list(copied.__rich_repr__())) == repr(list(d.__rich_repr__()))


@pytest.mark.parametrize("secret", [PIN, API_KEY])
def test_repr_of_a_rebuilt_pending_handle_fails_closed(secret: str) -> None:
    """DECISIONS "§3.10 / §14 a decision without its record view": ``repr`` of a pending handle rebuilt from a dump (a
    shared pending store keeps its cards as JSON) showed its call with the profile secret the original hid. Without
    the record view (``Pending.hide``) it shows only the id, the kind, the expiry and the option ids."""
    d = _ticket_decision(secret, "always")
    assert d.pending is not None and secret not in repr(d.pending)
    for rebuilt in (Pending.model_validate(d.pending.model_dump()), _rebuilt(d).pending):
        assert rebuilt is not None and rebuilt.call is not None and rebuilt.call.arguments == {"ticket": secret}
        assert repr(rebuilt) == (
            f"Pending(pending_id={d.pending.pending_id!r}, kind='confirm', "
            f"expires_at={d.pending.expires_at!r}, options={sorted(d.pending.options)!r})"
        )
    assert secret not in repr(_rebuilt(d))


@pytest.mark.parametrize("secret", [PIN, API_KEY])
def test_the_feedback_row_of_a_rebuilt_card_holds_no_secret(secret: str, tmp_path: Path) -> None:
    """``FeedbackRecord.of`` took the call's ``redacted_arguments``, which a rebuilt call computes from its secret
    paths alone: a feedback log keeping arguments wrote the profile secret of a rebuilt card. Without the record view
    the row takes the arguments from the trace, else none."""
    d = _ticket_decision(secret, "always")
    log = FeedbackLog(tmp_path / "f.jsonl", keep_arguments=True)
    for view, arguments in ((d, {"ticket": SECRET_MARKER}), (_rebuilt(d), {"ticket": SECRET_MARKER}),
                            (_rebuilt(d).model_copy(update={"trace": None}), {})):  # fmt: skip
        record = log.add(view, "accepted", at=NOW)  # a fixed time: a wall-clock one can hold the secret's digits
        assert record is not None and record.arguments == arguments
    assert secret not in (tmp_path / "f.jsonl").read_text(encoding="utf-8")


def _rebuilds(model: Any) -> list[Any]:
    """``model`` rebuilt from each kind of dump a queue or a store keeps (private attributes are not dumped)."""
    kind = type(model)
    return [kind.model_validate(model.model_dump()), kind.model_validate_json(model.model_dump_json()),
            kind.model_validate(model.model_dump(mode="json"))]  # fmt: skip


@pytest.mark.parametrize("secret", [PIN, API_KEY])
def test_a_rebuilt_tool_call_prints_no_secret(secret: str) -> None:
    """Review of op2/records: ``ToolCall._shown`` (how every outward text shows the arguments, every profile secret the
    marker) is private, so a call rebuilt from a dump redacted only its secret paths, and ``str``, ``repr``,
    ``redacted_arguments`` and ``redacted()`` printed a profile secret in any other slot, guessable or not. A call
    without that view (``ToolCall.build`` gives it one) fails closed: its name and argument count, no argument."""
    import pickle

    call = ToolCall.build("close_ticket", {"ticket": secret}, trace_id="t", shown={"ticket": SECRET_MARKER})
    assert str(call) == f"close_ticket(ticket='{SECRET_MARKER}')" and secret not in repr(call)
    for copied in (call.model_copy(), copy.deepcopy(call), pickle.loads(pickle.dumps(call))):  # noqa: S301 - ours
        assert str(copied) == str(call) and repr(copied) == repr(call)
        assert copied.redacted_arguments == {"ticket": SECRET_MARKER}
    for rebuilt in _rebuilds(call):
        assert rebuilt.arguments == {"ticket": secret} and rebuilt.id == call.id  # it still executes
        texts = [str(rebuilt), repr(rebuilt), repr([rebuilt]), canonical_str(rebuilt.redacted_arguments),
                 repr(rebuilt.redacted()), canonical_str(rebuilt.redacted().to_doc())]  # fmt: skip
        assert not [t for t in texts if secret in t]
        assert str(rebuilt) == "close_ticket(1 argument(s) not shown)" and rebuilt.redacted_arguments == {}
        assert "arguments_not_shown=1" in repr(rebuilt)
    plain = ToolCall.build("get_weather", {"city": "Zurich"}, trace_id="t")  # built: its view is the arguments
    assert str(plain) == "get_weather(city='Zurich')" and plain.redacted_arguments == {"city": "Zurich"}
    secret_path = ToolCall.build("login", {"pin": secret}, trace_id="t", secret_paths=[["pin"]])
    assert str(secret_path) == f"login(pin='{SECRET_MARKER}')"


@pytest.mark.parametrize("secret", [PIN, API_KEY])
@pytest.mark.parametrize("confirm", ["always", None])
def test_the_calls_of_a_rebuilt_decision_print_no_secret(secret: str, confirm: str | None) -> None:
    """Review of op2/records: the records of a rebuilt decision failed closed, but its calls did not:
    ``str(decision.call)``, ``repr(decision.tool_calls)``, the call of a rebuilt pending handle and the MCP
    adapter's observation (``to_observation``, from ``redacted_arguments``) showed the profile secret. Each now fails
    closed; the observation takes the emitted call's arguments from the trace (redacted when it was built)."""
    from jevtools.adapters.mcp import to_observation

    d = _ticket_decision(secret, confirm)
    assert d.call is not None and str(d.call) == f"close_ticket(ticket='{SECRET_MARKER}')"
    for rebuilt in _rebuilds(d):
        assert rebuilt.call is not None and rebuilt.call.arguments == {"ticket": secret}
        texts = {"str(call)": str(rebuilt.call), "repr(call)": repr(rebuilt.call),
                 "repr(tool_calls)": repr(rebuilt.tool_calls)}  # fmt: skip
        if d.pending is not None:
            for handle in (rebuilt.pending, *_rebuilds(d.pending)):
                assert handle is not None and handle.call is not None
                texts["handle call"] = f"{handle.call} {handle.call!r}"
        assert {k: t for k, t in texts.items() if secret in t} == {}
        assert str(rebuilt.call) == "close_ticket(1 argument(s) not shown)"
        if d.outcome is Outcome.EXECUTE:
            original = to_observation(d, {"ok": True}, step=1)
            assert original.arguments == {"ticket": SECRET_MARKER}
            assert to_observation(rebuilt, {"ok": True}, step=1).arguments == original.arguments  # from the trace
            # without the trace nothing hides the profile's secrets: refused, rather than an observation with no
            # arguments, whose echo would vouch (review of op2/integrate, round 3)
            with pytest.raises(UsageError, match="context="):
                to_observation(rebuilt.model_copy(update={"trace": None}), {"ok": True}, step=1)
    assert str(d.call) == f"close_ticket(ticket='{SECRET_MARKER}')"  # the original is untouched


def test_langchain_click_and_interrupt_of_a_rebuilt_card() -> None:
    """``to_ai_message`` of a rebuilt card embeds the fail-closed record document; ``confirm_node`` showed the human
    a blank card (every text ``NOT_SHOWN``) and sent a click as the option id. Review of op2/records: the interrupt
    now shows the card as the requester sees it (the message's text and options, what the message itself carries),
    and a click is sent as the option's text again, as on the card the router built."""
    pytest.importorskip("langchain_core")
    from jevtools.adapters.langchain import confirm_node, to_ai_message

    d = _ticket_decision(PIN, "always")
    assert d.prompt is not None
    original = to_ai_message(d)
    message = to_ai_message(_rebuilt(d))
    assert PIN not in canonical_str(message.response_metadata)
    asked: list[Any] = []

    def interrupt(request: Any) -> Any:
        asked.append(request)
        return {"selection": "ok"}

    update = confirm_node({"messages": [message]}, interrupt=interrupt)
    assert update["messages"][0].content == "Close"  # the option's text, as the router-built card sends it
    assert asked[-1]["prompt"] == {"kind": d.prompt.kind, "text": d.prompt.text,
                                   "options": [{"id": o.id, "text": o.text} for o in d.prompt.options]}  # fmt: skip
    assert asked[-1]["prompt"]["text"] == message.content  # what the message shows the requester already
    routed = confirm_node({"messages": [original]}, interrupt=interrupt)
    assert routed["messages"][0].content == "Close"
    assert asked[-1]["prompt"]["text"] == original.content  # the router's card: the requester's too (below)


def _pin_menu() -> tuple[Router, Decision, Any]:
    """The clarify menu of ``Close ticket 1180 or <PIN>``: the requester typed the profile's PIN, so the record shows
    that option as the marker and the requester's view as written."""
    script = {**_CLOSE_TICKET_SCRIPT, "close_ticket.ticket": {"1180": 0.5, SECRET_MARKER: 0.5}}
    router, _ = _router(copy.deepcopy(_CLOSE_TICKET), script=script)
    menu = router.decide(f"Close ticket 1180 or {PIN}")
    assert menu.outcome is Outcome.CLARIFY and menu.prompt is not None and menu.pending is not None
    return router, menu, next(o for o in menu.prompt.options if o.text == PIN)


def _forget_requester_prompts() -> None:
    """What a confirm node in another process than the model sees: no requester prompt in its memory."""
    from jevtools.adapters import _requester

    _requester.PROMPTS.clear()


def test_langchain_interrupt_of_a_router_built_card_is_the_requesters_card() -> None:
    """Review of op2/integrate (on main too): ``confirm_node`` showed the human the record view of a router-built
    card, ``ticket number ‹secret›?`` where the message's text (which the human typed) reads ``4321``, so the human
    learned which value they wrote is the operator's PIN (DECISIONS "§3.5.1 / §14 the requester sees no hidden
    value"), and a click on a menu option shown as ``‹secret›`` sent that marker, which matched no option: the same
    menu came back forever. ``confirm_node`` shows the requester's card, kept in process memory by
    ``to_ai_message``; without it (another process) an option shown as the marker is shown as not shown and sent as
    its id."""
    pytest.importorskip("langchain_core")
    from jevtools.adapters.langchain import confirm_node, to_ai_message

    d = _ticket_decision(PIN, "always")
    assert d.prompt is not None and PIN in d.prompt.text
    message = to_ai_message(d)
    assert PIN not in canonical_str(message.response_metadata)  # the record: unchanged
    asked: list[Any] = []
    update = confirm_node({"messages": [message]}, interrupt=lambda q: asked.append(q) or {"selection": "ok"})
    assert asked[-1]["prompt"]["text"] == d.prompt.text == message.content
    assert SECRET_MARKER not in canonical_str(asked[-1]) and update["messages"][0].content == "Close"

    router, menu, option = _pin_menu()
    for elsewhere in (False, True):
        shown = to_ai_message(menu)
        if elsewhere:
            _forget_requester_prompts()
        asked.clear()
        update = confirm_node({"messages": [shown]}, interrupt=lambda q: asked.append(q) or {"selection": option.id})
        reply = update["messages"][0].content
        texts = {o["id"]: o["text"] for o in asked[-1]["prompt"]["options"]}
        # never the requester's text of an option the record hides: LangGraph persists the interrupt beside the
        # record (review of op2/integrate, round 4)
        assert (reply, texts[option.id]) == (option.id, NOT_SHOWN)
        assert SECRET_MARKER not in canonical_str(asked[-1])
        done = router.resume(menu.pending.model_copy(), reply=reply)
        assert done.outcome is not Outcome.CLARIFY and done.call is not None, (done.outcome, done.rule)
        assert done.call.arguments == {"ticket": PIN}


def test_a_persisted_langchain_menu_message_does_not_label_the_secret_the_requester_typed() -> None:
    """Review of op2/integrate (round 3): ``to_ai_message`` wrote every card's requester prompt into
    ``additional_kwargs["jev_prompt"]``, beside the record in ``response_metadata``; checkpointers and tracing persist
    both, so for the menu of ``Close ticket 1180 or 4321`` the stored message read option ``pick:ticket:1`` as
    ``4321`` in one field and ``‹secret›`` in the other: it told its reader which value is the operator's PIN, where
    before op2 the menu's message held no option text but the record's. The requester's texts stay out of the
    message."""
    pytest.importorskip("langchain_core")
    from jevtools.adapters.langchain import to_ai_message

    _, menu, option = _pin_menu()
    message = to_ai_message(menu)
    assert message.additional_kwargs == {}
    persisted = canonical_str({k: v for k, v in message.model_dump().items() if k != "content"})
    assert PIN not in persisted and SECRET_MARKER in persisted  # the record hides it; nothing beside it shows it
    assert PIN not in str(message.content)


def test_a_langgraph_checkpoint_does_not_label_the_secret_the_requester_typed() -> None:
    """Review of op2/integrate (round 4): ``confirm_node`` interrupted with the requester's card, and LangGraph
    persists an interrupt's value in the thread's checkpoint beside the message, so for the menu of ``Close ticket
    1180 or 4321`` the checkpoint read option ``pick:ticket:1`` as ``4321`` in the interrupt and as ``‹secret›`` in the
    message's record: it told its reader which value is the operator's PIN. The interrupt shows no option text the
    record hides (it reads as not shown, and a click on it is sent as its id, which the resume reads)."""
    pytest.importorskip("langgraph")
    from typing import Annotated, TypedDict

    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import END, START, StateGraph
    from langgraph.graph.message import add_messages

    from jevtools.adapters.langchain import confirm_node, to_ai_message

    router, menu, option = _pin_menu()

    State = TypedDict("State", {"messages": Annotated[list, add_messages]})  # type: ignore[misc]  # noqa: UP013

    graph = StateGraph(State)
    graph.add_node("model", lambda state: {"messages": [to_ai_message(menu)]})
    graph.add_node("confirm", confirm_node)
    graph.add_edge(START, "model")
    graph.add_edge("model", "confirm")
    graph.add_edge("confirm", END)
    saver = InMemorySaver()
    config: Any = {"configurable": {"thread_id": "t1"}}
    graph.compile(checkpointer=saver).invoke({"messages": [("user", f"Close ticket 1180 or {PIN}")]}, config)
    checkpoint = saver.get_tuple(config)
    assert checkpoint is not None
    interrupts = [w[2] for w in checkpoint.pending_writes or [] if w[1] == "__interrupt__"]
    assert interrupts
    value = interrupts[0][0].value if isinstance(interrupts[0], (list, tuple)) else interrupts[0].value
    texts = {o["id"]: o["text"] for o in value["prompt"]["options"]}
    assert texts[option.id] == NOT_SHOWN and PIN not in canonical_str(value["prompt"]["options"])
    done = router.resume(menu.pending.model_copy(), reply=option.id)  # a click on it, sent as its id
    assert done.call is not None and done.call.arguments == {"ticket": PIN}


def test_pydantic_ai_hosts_render_and_click_the_requesters_menu() -> None:
    """Review of op2/integrate (round 3; pre-existing): the Pydantic AI adapter gave a text-output host only the
    record view of a menu's options (``provider_details["jev"]["prompt"]``), ``1180 / ‹secret›`` for a user who typed
    ``1180 or 4321``: rendered, it told the user which value is the PIN, and a click sent as the option text sent the
    marker, which matches no option. ``requester_prompt(response)`` is the menu as its requester sees it and
    ``option_reply`` the text a click sends; without the requester's view in memory (another process) an option the
    record hides reads as not shown and a click on it is sent as its id. The response itself keeps the record only."""
    pytest.importorskip("pydantic_ai")
    from pydantic_ai import Agent as PydanticAgent

    from jevtools.adapters.pydantic_ai import JevModel, option_reply, requester_prompt

    router, menu, option = _pin_menu()
    agent = PydanticAgent(JevModel(router))

    @agent.tool_plain
    def close_ticket(ticket: str) -> str:
        """Close a support ticket."""
        return "closed " + ticket

    result = agent.run_sync(f"Close ticket 1180 or {PIN}")
    response = result.all_messages()[-1]
    assert PIN not in canonical_str(response.provider_details) and PIN not in str(result.output)
    for elsewhere in (False, True):
        if elsewhere:
            _forget_requester_prompts()
        prompt = requester_prompt(response)
        assert prompt is not None and SECRET_MARKER not in canonical_str(prompt)
        texts = {o["id"]: o["text"] for o in prompt["options"]}
        assert texts[option.id] == (NOT_SHOWN if elsewhere else PIN)
        reply = option_reply(prompt, option.id)
        assert reply == (option.id if elsewhere else PIN)
        done = router.resume(menu.pending.model_copy(), reply=reply)
        assert done.call is not None and done.call.arguments == {"ticket": PIN}, (done.outcome, done.rule)
    assert requester_prompt(result.all_messages()[0]) is None  # a request, no card


def test_langchain_click_on_something_else_of_a_rebuilt_menu() -> None:
    """Review of op2/records: on a rebuilt menu whose value option reads ``other``, a click on "Something else"
    (option id ``other``) was sent as the bare id, which the resume's click grammar (texts first) matched to the value
    option: the user asked to type their own value and the resume bound ``other``. The click is sent as the option's
    text, from the message's requester view, else (a message without it) the fixed text of a fixed option."""
    pytest.importorskip("langchain_core")
    from jevtools.adapters.langchain import confirm_node, to_ai_message
    from jevtools.decision import PromptOption
    from jevtools.prompts import parse_short_reply
    from jevtools.templates import SOMETHING_ELSE

    options = [PromptOption(id="pick:reason:0", text="billing"), PromptOption(id="pick:reason:1", text="other"),
               PromptOption(id="other", text=SOMETHING_ELSE)]  # fmt: skip
    # built by hand, no hide(): no record view, as a decision rebuilt from a dump
    d = Decision(spec="jevtools/0.1", decision_id="dec_m", trace_id="tr_m", outcome=Outcome.CLARIFY,
                 rule="P9.write.ambiguous", prompt=Prompt(kind="menu", text="Which reason did you mean?",
                                                          options=options))  # fmt: skip
    message = to_ai_message(d)
    stripped = message.model_copy(update={"additional_kwargs": {}})  # a message without the requester view
    for view in (message, stripped):
        for selection, expected in (("other", "other"), ("pick:reason:1", "pick:reason:1"),
                                    ("pick:reason:0", "pick:reason:0")):  # fmt: skip
            update = confirm_node({"messages": [view]}, interrupt=lambda _r, s=selection: {"selection": s})
            assert parse_short_reply(update["messages"][0].content, options) == expected, (selection, view)


def test_pydantic_ai_prompt_required_message_holds_no_card_text() -> None:
    """Review of op/integrate: ``JevPromptRequired`` put the card text (the requester view, which shows a guessable
    profile secret as written) into its exception message, which logging and error trackers keep (DECISIONS "§9.1 /
    §14 error messages are records"). The message now names the outcome and rule only; ``.text`` keeps the card for
    the host to show."""
    pytest.importorskip("pydantic_ai")
    from jevtools.adapters.pydantic_ai import JevPromptRequired

    router, _ = _router(_CLOSE_TICKET, script=_CLOSE_TICKET_SCRIPT)
    d = router.decide(f"Close ticket {PIN} please")
    assert d.prompt is not None and PIN in d.prompt.text
    exc = JevPromptRequired(d, d.prompt.text, [])
    assert PIN not in str(exc) and PIN not in repr(exc) and PIN not in repr(exc.args)
    assert exc.text == d.prompt.text and exc.decision is d
    assert "P9.write.confirm_always" in str(exc)


def test_check_of_an_unknown_tool_names_neither_the_tool_nor_the_arguments() -> None:
    """Review of explain (DECISIONS "§9.1 / §14 error messages are records"): ``Router.check`` raised
    ``ValueError(f"not a call of a known tool: {call!r}")``, so a profile secret an injected proposer put in the
    arguments or in the tool name reached logs and error trackers. The error gives the name's length and a catalog
    name only."""
    from jevtools.errors import InvalidCallError

    router, _ = _router(NOTE)
    for call in ({"name": "post_notes", "arguments": {"text": API_KEY}}, {"name": API_KEY, "arguments": {}},
                 {"name": f"post_{PIN}", "arguments": {"text": VAULT}}):  # fmt: skip
        with pytest.raises(ValueError) as raised:
            router.check(REQUEST, call)
        exc = raised.value
        assert isinstance(exc, InvalidCallError) and exc.suggestion in (None, "post_note")
        assert _leaks(str(exc)) == [] and _leaks(repr(exc)) == [] and _leaks(repr(vars(exc))) == []
    with pytest.raises(InvalidCallError, match="did you mean 'post_note'"):
        router.check(REQUEST, {"name": "post_notes", "arguments": {"text": API_KEY}})
    with pytest.raises(InvalidCallError, match="not a tool call"):
        router.check(REQUEST, 5)  # type: ignore[arg-type]


def test_unknown_tool_and_tool_choice_errors_do_not_echo_the_name() -> None:
    from jevtools.adapters.anthropic import tool_choice_to_openai as anthropic_choice
    from jevtools.errors import ToolChoiceError, UnknownToolError
    from jevtools.plan import parse_tool_choice

    router, _ = _router(NOTE)
    errors: list[BaseException] = []
    for run in (
        lambda: router.catalog.get(API_KEY),
        lambda: parse_tool_choice({"type": "function", "function": {"name": API_KEY}}, router.catalog),
        lambda: parse_tool_choice(API_KEY, router.catalog),  # type: ignore[arg-type]
        lambda: anthropic_choice({"type": API_KEY}),
        lambda: router.decide(REQUEST, tool_choice={"type": "function", "function": {"name": API_KEY}}),
    ):
        with pytest.raises((UnknownToolError, ToolChoiceError)) as raised:
            run()
        errors.append(raised.value)
    try:
        from jevtools.adapters.langchain import tool_choice_to_openai as langchain_choice
    except ImportError:  # the langchain extra is not installed
        pass
    else:
        with pytest.raises(ToolChoiceError) as raised:
            langchain_choice(API_KEY, [{"type": "function", "function": {"name": "post_note"}}])
        errors.append(raised.value)
    for exc in errors:
        assert _leaks(str(exc)) == [] and _leaks(repr(exc)) == [] and _leaks(repr(vars(exc))) == [], exc


def test_an_invalid_selection_is_not_stored() -> None:
    """A selection is the caller's text (a user's, typed into an option id): the error keeps the card's own option ids,
    not it."""
    from jevtools.errors import InvalidSelectionError

    tool = _tool(confirm="always")
    router, _ = _router(tool)
    d = router.decide(REQUEST)
    assert d.outcome is Outcome.CONFIRM and d.pending_id is not None
    with pytest.raises(InvalidSelectionError) as raised:
        router.resume(d.pending_id, selection=f"ok, and my key is {API_KEY}")
    exc = raised.value
    assert _leaks(str(exc)) == [] and _leaks(repr(vars(exc))) == [] and "ok" in exc.options
    assert exc.pending_id == d.pending_id


def test_a_pending_scope_is_no_hash_a_pin_can_be_checked_against() -> None:
    """Fifth review: the pending-store scope hashed the plain profile, so a store key and the ``x_jev`` pending id
    gave the PIN in 10^4 tries. The secret fields enter it only through an HMAC under the router's id key: without
    the key, guesses cannot be checked; workers that share a key share scopes; a profile without secrets is keyless."""
    from jevtools.adapters.pending import pending_scope
    from jevtools.canonical import jsonable, sha256_of

    one, two = _router(id_key=b"a" * 32)[0], _router(id_key=b"a" * 32)[0]
    assert pending_scope(one) == pending_scope(two) and pending_scope(one) != pending_scope(_router()[0])
    other = one.context.model_copy(update={"user": {**USER, "bank_pin": "9999"}})
    assert pending_scope(one, other) != pending_scope(one)
    ctx = one.context
    unkeyed = {"user": jsonable(ctx.user), "tz": ctx.tz, "locale": ctx.locale, "include_system": ctx.include_system,
               "shareable": None, "sources": {}, "tools": sorted(one.catalog.names)}  # fmt: skip
    assert pending_scope(one) != sha256_of(unkeyed)
    plain = Context(now=NOW, user={"name": "Sam"})
    assert pending_scope(_router(id_key=b"a" * 32)[0], plain) == pending_scope(_router()[0], plain)


# --------------------------------------------------------------------------------------------------------------------
# A secret slot bound from a tool result (weekly Hypothesis explore run)
# --------------------------------------------------------------------------------------------------------------------

GET_INVOICE = {"type": "function", "function": {"name": "get_invoice", "description": "Get invoice.",
               "parameters": {"type": "object", "required": [], "properties": {
                   "login": {"type": "string", "description": "The login secret",
                             "x-jev": {"kind": "span", "default_from": "user.password"}}}}}}  # fmt: skip
INVOICE_HISTORY: list[dict[str, Any]] = [
    {"role": "assistant", "content": "", "tool_calls": [{"id": "call_0", "type": "function",
                                                         "function": {"name": "get_invoice", "arguments": "{}"}}]},
    {"role": "tool", "tool_call_id": "call_0", "content": '{"status": "ok", "customer_id": "acc_90000"}'},
    {"role": "user", "content": "Get the invoice again."},
]  # fmt: skip


def _elect_the_tool_output_span(req: DecisionRequest) -> Any:
    criteria = req.to_wire()["questions"].get("get_invoice.login", {}).get("criteria", {})
    login = {"get_invoice.login": {"acc_90000": 1.0}} if "acc_90000" in criteria else {}
    return {"tool": {"get_invoice": 0.97, "NO_TOOL": 0.02, "UNSUPPORTED": 0.01}, "get_invoice.authorized": 0.97,
            **login}  # fmt: skip


def test_a_secret_slot_bound_from_a_tool_result_verifies_and_a_forged_label_fails() -> None:
    """Explore run: a span slot that defaults to the password, with no password in the profile, elected a span of a
    tool result. The router records the value as the marker, and the label and provenance of the option the stored
    Ballot offered (that text, in clear there too); ``jt.verify`` exempted only the user's channel and failed the
    honest trace ("its label shows a secret; its prov shows a secret"). A label or prov the Ballot never offered
    still fails, and so does the binding claiming a profile source."""
    router, _ = _router(GET_INVOICE, script=_elect_the_tool_output_span, user={"name": "Sam", "api_key": API_KEY})
    d = router.decide(INVOICE_HISTORY)
    assert d.outcome is Outcome.EXECUTE and d.tool_calls[0].arguments == {"login": "acc_90000"}
    login = d.trace.bindings["login"]
    assert (login["value"], login["label"], login["channel"]) == (SECRET_MARKER, "acc_90000", "tool_output")
    for context in (router.context_for(INVOICE_HISTORY), None):
        report = verify(d.trace, catalog=router.catalog, context=context, policy=router.policy)
        assert report.ok, (context is not None, report.failures)
    forgeries = {
        "label": lambda doc: doc["bindings"]["login"].update(label=PASSWORD),
        "prov": lambda doc: doc["bindings"]["login"]["prov"]["mention"].update(text=PASSWORD),
        "channel": lambda doc: doc["bindings"]["login"].update(channel="registry"),
    }
    for name, edit in forgeries.items():
        report = verify(_forged_doc(d.trace, edit), catalog=router.catalog, policy=router.policy)
        assert "secrets" in {c.name for c in report.failures}, (name, report.checks)


@pytest.mark.parametrize("secret", [PIN])  # an API key in the ticket is capped to a card: no execute
def test_the_mcp_observation_of_a_rebuilt_call_without_its_trace_hides_secrets_with_the_context(secret: str) -> None:
    """Review of op2/integrate (round 3): ``to_observation`` recorded ``{}`` for a call of a rebuilt decision without
    its trace (and for any emitted call other than ``decision.call``), so a trusted lookup that only echoed an
    LLM-written argument vouched for it. With ``context=`` (and ``catalog=``) such a call's observation keeps its
    arguments, every profile secret the marker, as ``Agent.execute`` records it; a decision that kept its record view
    hides them with its own hidden secrets."""
    from jevtools.adapters.mcp import to_observation

    tool = copy.deepcopy(_CLOSE_TICKET)
    del tool["function"]["x-jev"]["confirm"]
    script = {**_CLOSE_TICKET_SCRIPT, "close_ticket.ticket": {SECRET_MARKER: 0.97, secret: 0.97}}
    router, _ = _router(tool, script=script)
    d = router.decide(f"Close ticket {secret} please")
    assert d.outcome is Outcome.EXECUTE
    bare = _rebuilt(d).model_copy(update={"trace": None})
    observation = to_observation(bare, {"ok": True}, step=1, catalog=router.catalog, context=router.context)
    assert observation.arguments == {"ticket": SECRET_MARKER} and secret not in repr(observation)
    hand = ToolCall(name="close_ticket", arguments={"ticket": secret}, id=d.tool_calls[0].id, idempotency_key="k")
    viewed = d.model_copy(update={"tool_calls": [hand], "call": hand})  # the record view of d, a call without one
    assert to_observation(viewed, {"ok": True}, step=1).arguments == {"ticket": SECRET_MARKER}
